"""Private, durable configuration conversation. Adapted from Sadoc (see sadoc-LICENSE)."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from difflib import SequenceMatcher
from http import HTTPStatus
from threading import Lock, Thread

from .config_editor import CHAT_HISTORY_PAIRS, MAX_MESSAGE_CHARS, EditorError

CHAT_PAGE_SIZE = 10
MERGE_MESSAGE = "Merge my edits into the latest configuration."
CHAT_SCHEMA = """
CREATE TABLE IF NOT EXISTS editor_chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, message TEXT NOT NULL,
    draft TEXT, result TEXT, error TEXT, revision TEXT
);
CREATE INDEX IF NOT EXISTS idx_editor_chat_scope ON editor_chat(scope,id);
CREATE TABLE IF NOT EXISTS editor_revisions (
    scope TEXT NOT NULL, revision TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY(scope,revision)
);
CREATE TABLE IF NOT EXISTS editor_chat_state (
    scope TEXT PRIMARY KEY, folded_through INTEGER NOT NULL DEFAULT 0
);
"""


def _changed_lines(draft, proposal):
    # Textarea line numbers include the empty line after a trailing newline.
    before = re.split(r"\r\n|\r|\n", draft)
    after = re.split(r"\r\n|\r|\n", proposal)
    matcher = SequenceMatcher(None, before, after)
    changes = []
    for tag, i, j, start, end in matcher.get_opcodes():
        if tag == "replace" and matcher.bpopular:
            # Diff the gap between anchors again. Number occurrences within this gap so
            # repeated lines can match without comparing every blank with every other blank.
            gap = SequenceMatcher(None, _occurrences(before[i:j]), _occurrences(after[start:end]))
            changes.extend(
                [start + lo, start + hi] for op, _, _, lo, hi in gap.get_opcodes() if op != "equal"
            )
        elif tag != "equal":
            changes.append([start, end])
    return changes


def _occurrences(lines):
    seen = Counter()
    result = []
    for line in lines:
        seen[line] += 1
        result.append((line, seen[line]))
    return result


class EditorChat:
    def __init__(self, path, scope):
        self.scope = scope
        self.path = path
        self.ready = False
        self.lock = Lock()

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            with self.lock:
                if not self.ready:
                    conn.executescript(CHAT_SCHEMA)
                    if "revision" not in {row["name"] for row in conn.execute("PRAGMA table_info(editor_chat)")}:
                        conn.execute("ALTER TABLE editor_chat ADD COLUMN revision TEXT")
                    with conn:
                        conn.execute(
                            "UPDATE editor_chat SET error='Arondir restarted before the agent finished.' "
                            "WHERE result IS NULL AND error IS NULL"
                        )
                    self.ready = True
            with conn:
                yield conn

    def remember(self, saved):
        # Git fetches are shallow. Keep a bounded set of trusted merge bases across restarts.
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO editor_revisions(scope,revision,text) VALUES(?,?,?)",
                (self.scope, saved["revision"], saved["text"]),
            )
            conn.execute(
                "DELETE FROM editor_revisions WHERE rowid IN (SELECT rowid FROM editor_revisions "
                "WHERE scope=? ORDER BY rowid DESC LIMIT -1 OFFSET 64)", (self.scope,),
            )

    def mark_saved(self):
        """Fold turns completed before a successful save without deleting history."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO editor_chat_state(scope, folded_through) "
                "VALUES(?, coalesce((SELECT MAX(id) FROM editor_chat WHERE scope=? "
                "AND (result IS NOT NULL OR error IS NOT NULL)), 0)) "
                "ON CONFLICT(scope) DO UPDATE SET folded_through = excluded.folded_through",
                (self.scope, self.scope),
            )

    def read(self, known="", before=0):
        scope = self.scope
        with self._connect() as conn:
            conn.execute("BEGIN")
            last = conn.execute(
                "SELECT id, result IS NOT NULL OR error IS NOT NULL AS finished FROM editor_chat "
                "WHERE scope=? ORDER BY id DESC LIMIT 1",
                (scope,),
            ).fetchone()
            state = conn.execute(
                "SELECT folded_through FROM editor_chat_state WHERE scope=?",
                (scope,),
            ).fetchone()
            folded_through = state["folded_through"] if state else 0
            version = f"{last['id']}.{last['finished']}.{folded_through}" if last else "empty"
            if not before and version == known:
                return {"unchanged": True}
            end = last["id"] if last else 0
            if before:
                end = min(end, max(0, before - 1))
            rows = conn.execute(
                "SELECT id,message,draft,result,error,revision FROM editor_chat WHERE scope=? AND id<=? "
                "ORDER BY id DESC LIMIT ?",
                (scope, end, CHAT_PAGE_SIZE + 1),
            ).fetchall()
        turns = []
        for row in reversed(rows[:CHAT_PAGE_SIZE]):
            result = json.loads(row["result"]) if row["result"] else None
            turn = {**row, "result": result}
            if result and isinstance(result.get("text"), str):
                turn["changes"] = _changed_lines(result.get("latest", row["draft"]), result["text"])
            turns.append(turn)
        return {"version": version, "latest": last["id"] if last else 0,
                "has_earlier": len(rows) > CHAT_PAGE_SIZE, "folded_through": folded_through, "turns": turns}

    def submit(self, editor, body, *, merge_target=None):
        scope = self.scope
        after = body.get("after", 0)
        if type(after) is not int or not 0 <= after < 2**63:
            raise EditorError(400, "Invalid conversation cursor.")
        revision = body.get("revision")
        if revision is not None and (not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{64}", revision)):
            raise EditorError(400, "Invalid configuration revision.")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM editor_chat WHERE scope=? AND result IS NULL AND error IS NULL",
                (scope,),
            ).fetchone():
                raise EditorError(HTTPStatus.CONFLICT, "The agent is already responding.")
            if merge_target is not None:
                # A merge depends only on these three versions, never on another tab's chat.
                base = conn.execute(
                    "SELECT text FROM editor_revisions WHERE scope=? AND revision=?", (scope, revision)
                ).fetchone()
                if base is None:
                    raise EditorError(409, "The original version is unavailable. Copy your draft before reloading.")
                message = MERGE_MESSAGE
                complete = editor.prepare_merge(base["text"], body["text"], merge_target)
            else:
                latest = conn.execute(
                    "SELECT coalesce(MAX(id), 0) FROM editor_chat WHERE scope=?", (scope,)
                ).fetchone()
                if after != latest[0]:
                    raise EditorError(
                        HTTPStatus.CONFLICT, "The conversation changed. Review the latest messages."
                    )
                if body.get("clear") is True:
                    conn.execute("DELETE FROM editor_chat WHERE scope=?", (scope,))
                    conn.execute("DELETE FROM editor_chat_state WHERE scope=?", (scope,))
                    return {"turns": [], "latest": 0, "has_earlier": False, "folded_through": 0}
                message = body.get("message")
                messages = self._messages(conn) + [{"role": "user", "content": message}]
                complete = editor.prepare_chat({**body, "messages": messages})
            turn = conn.execute(
                "INSERT INTO editor_chat(scope,message,draft,revision) VALUES(?,?,?,?)",
                (scope, message, body.get("text"), revision),
            ).lastrowid
        Thread(target=self._finish, args=(turn, complete), daemon=True).start()
        return self.read() | {"submitted": turn}

    def _messages(self, conn):
        rows = conn.execute(
            "SELECT message, result, error FROM editor_chat WHERE scope=? AND (result IS NOT NULL OR error IS NOT NULL) "
            "ORDER BY id DESC LIMIT ?", (self.scope, CHAT_HISTORY_PAIRS),
        ).fetchall()
        messages = []
        for row in reversed(rows):
            messages.append({"role": "user", "content": row["message"]})
            if row["result"] is not None:
                messages.append({"role": "assistant", "content": json.loads(row["result"])["reply"]})
            else:
                reason = row["error"] or "The agent could not finish this request."
                messages.append({"role": "assistant", "content": f"[Previous attempt failed: {reason}]"[:MAX_MESSAGE_CHARS]})
        return messages

    def _finish(self, turn, complete):
        result = error = None
        try:
            result = json.dumps(complete())
        except EditorError as exc:
            error = str(exc)
        except Exception:
            error = "The agent could not finish this request."
        with self._connect() as conn:
            conn.execute(
                "UPDATE editor_chat SET result=?, error=? WHERE id=? AND error IS NULL",
                (result, error, turn),
            )
