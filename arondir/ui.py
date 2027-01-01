"""Shared UI design system, palette tokens, SVG assets, and HTML shell for Arondir."""

from __future__ import annotations

import base64
import hashlib
import html
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

_DIR = Path(__file__).resolve().parent

PALETTE: dict[str, str] = {
    "bg": "#f6f8f5",
    "paper": "#ffffff",
    "surface_subtle": "#f8faf8",
    "ink": "#173a30",
    "quiet": "#587067",
    "rule": "#dce5de",
    "rule_strong": "#d4dfd6",
    "pine": "#196249",
    "pine_hover": "#104c38",
    "pine_border": "#175941",
    "mint": "#eff8f2",
    "mint_soft": "#edf4ef",
    "header_bg": "#113a31",
    "header_ink": "#fff9e9",
    "header_nav": "#c9dcd4",
    "accent_gold": "#e9bb71",
    "focus": "#c08026",
    "ok_bg": "#eaf5ee",
    "ok_fg": "#245d45",
    "info_bg": "#e8f1ff",
    "info_fg": "#295e9a",
    "warn_bg": "#fff3da",
    "warn_fg": "#85520b",
    "danger_bg": "#fbe8e0",
    "danger_fg": "#983b26",
    "muted_bg": "#e4ede6",
    "muted_fg": "#446458",
}

STYLE: str = (_DIR / "ui.css").read_text(encoding="utf-8")
_REFRESH_JS = (_DIR / "refresh.js").read_text(encoding="utf-8")
_REFRESH_SCRIPT = f'<script type="module">{_REFRESH_JS}</script>'
_REFRESH_SUFFIX = (_REFRESH_SCRIPT + "</html>").encode()
_SCRIPT_HASH = base64.b64encode(hashlib.sha256(_REFRESH_JS.encode()).digest()).decode("ascii")
REFRESH_CSP = f"script-src 'sha256-{_SCRIPT_HASH}'; connect-src 'self'"


def page_csp(base: str, document: bytes) -> str:
    if document.endswith(_REFRESH_SUFFIX):
        return f"{base}; {REFRESH_CSP}"
    return base


def primary_links(*, chat=False, config=False, mcp=False):
    links = [("Tasks", "/")]
    if chat:
        links.append(("Chat", "/chat"))
    if config or mcp:
        links.append(("Settings", "/config" if config else "/mcp/sessions"))
    return links

LANDSCAPES: dict[str, str] = {
    name: (_DIR / f"landscape-{name}.svg").read_text(encoding="utf-8").strip()
    for name in ("activity", "queue", "chat", "reviews", "autoresearch", "mcp", "config")
}

_ICONS: dict[str, str] = {
    "branch": "M6 3v12m0 0a3 3 0 1 0 0 6 3 3 0 1 0 0-6m12-6a3 3 0 1 0 0-6 3 3 0 1 0 0 6m0 0q0 9-9 9",
    "book": "M12 6Q8 3 2 5v14q6-2 10 1 4-3 10-1V5q-6-2-10 1v14",
    "send": "m3 10 18-7-7 18-3-8-8-3Zm8 3L21 3",
    "chat": "M5 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-6 4V6a2 2 0 0 1 2-2m3 6h8m-8 4h5",
    "copy": "M8 8h13v13H8zM16 5V3H3v13h2",
    "file": "M6 3h8l5 5v13H5V3h1m8 0v6h5M9 13h6m-6 4h4",
    "pull": "M6 8v8m-3-11a3 3 0 1 0 6 0 3 3 0 0 0-6 0m0 14a3 3 0 1 0 6 0 3 3 0 0 0-6 0M18 16V9a4 4 0 0 0-4-4h-1m3-3-3 3 3 3m-1 11a3 3 0 1 0 6 0 3 3 0 0 0-6 0",
    "external": "M6 18 18 6M7 6h11v11",
    "arrow": "M4 12h16m-7-7 7 7-7 7",
    "back": "M20 12H4m7-7-7 7 7 7",
    "up": "m6 15 6-6 6 6",
    "down": "m6 9 6 6 6-6",
    "resume": "M7 4v16l13-8Z",
    "chevron-right": "m9 6 6 6-6 6",
    "plus": "M12 5v14M5 12h14",
    "settings": "M3 6h3m6 0h9M3 18h9m6 0h3M6 6a3 3 0 1 0 6 0 3 3 0 1 0-6 0m6 12a3 3 0 1 0 6 0 3 3 0 1 0-6 0",
    "close": "m6 6 12 12M18 6 6 18",
    "filter": "M3 6h18M6 12h12m-9 6h6",
    "refresh": "M20 5v5h-5m5 0a8 8 0 1 0-1 7",
    "pause": "M8 5v14M16 5v14",
    "terminal": "M3 4h18v16H3zM6 9l3 3-3 3m6 0h5",
    "calendar": "M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2M7 3v4m10-4v4M3 10h18",
    "hash": "M10 3 6 21M18 3l-4 18M4 9h17M3 15h17",
    "delayed": "M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0m9-5v5l3 2",
    "reviewing": "M3 11a8 8 0 1 0 16 0 8 8 0 0 0-16 0m14 6 5 5M8 11l2 2 4-4",
    "watching": "M2 12Q12 -3 22 12 12 27 2 12Zm7 0a3 3 0 1 0 6 0 3 3 0 1 0-6 0",
    "blocked": "M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 7v6m0 3v.2",
    "ignored": "M4 4l16 16M2 12a10 10 0 0 0 14 6M8 6q8-3 14 6l-2 3",
    "shield": "M12 2 4 5v6q0 7 8 11 8-4 8-11V5Zm-4 10 3 3 5-6",
    "repo": "M5 19V5q0-2 2-2h12v18H7a2 2 0 1 1 0-4h12M9 7h6",
    "activity": "M3 12h4l3-7 4 14 3-7h4",
    "flask": "M9 3h6m-5 0v5.5L5.2 17A2.5 2.5 0 0 0 7.4 20.5h9.2a2.5 2.5 0 0 0 2.2-3.5L14 8.5V3",
    "key": "M14.5 9.5a4.5 4.5 0 1 0-3.2 4.3L14 16.5h2.5V19H19v2h2v-2.5l-5.7-5.7a4.5 4.5 0 0 0-.8-3.3Z",
    "link": "M10 13a5 5 0 0 0 7.5.5l2.5-2.5a5 5 0 0 0-7-7L11.5 5.5M14 11a5 5 0 0 0-7.5-.5L4 13a5 5 0 0 0 7 7l1.5-1.5",
    "check": "M5 13l4 4L19 7",
    "lock": "M7 11V7a5 5 0 0 1 10 0v4M5 11h14v9H5z",
}

_HUMAN_TOKENS = {
    "pr": "PR",
    "prs": "PRs",
    "ci": "CI",
    "mcp": "MCP",
    "oauth": "OAuth",
    "id": "ID",
    "api": "API",
    "url": "URL",
}


def escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def icon(name: str, *, cls: str = "ui-icon") -> str:
    path = _ICONS[name]
    return (
        f'<svg class="{escape(cls)}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f'<path d="{path}"/></svg>'
    )


def humanize_label(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    words = text.replace(".", " ").replace("_", " ").replace("-", " ").split()
    formatted = []
    for pos, word in enumerate(words):
        lower = word.lower()
        if lower in _HUMAN_TOKENS:
            formatted.append(_HUMAN_TOKENS[lower])
        elif pos == 0:
            formatted.append(lower.capitalize())
        else:
            formatted.append(lower)
    return " ".join(formatted)


def format_duration_ms(duration_ms) -> str:
    if duration_ms is None or isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
        return "-"
    if not math.isfinite(duration_ms) or duration_ms < 0:
        return "-"
    if duration_ms < 1000:
        return f"{int(round(duration_ms))}ms"
    secs = duration_ms / 1000.0
    if secs < 60:
        return f"{secs:.1f}s"
    mins = int(secs // 60)
    rem = int(secs % 60)
    return f"{mins}m {rem}s"


def format_time(
    raw: object, *, now: datetime | None = None, empty: str = "", clock: bool = False, milliseconds: bool = False,
) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return escape(empty) if empty else ""
    text = raw.strip()
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return f"<time>{escape(text)}</time>"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    ref = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    delta = (ref - dt).total_seconds()
    title = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    if clock:
        label = dt.time().isoformat(timespec="milliseconds") + "Z" if milliseconds else dt.strftime("%H:%M:%S UTC")
    elif -60 <= delta < 60:
        label = "just now"
    elif 60 <= delta < 3600:
        label = f"{int(delta // 60)}m ago"
    elif 3600 <= delta < 86400:
        label = f"{int(delta // 3600)}h ago"
    elif 86400 <= delta < 7 * 86400:
        label = f"{int(delta // 86400)}d ago"
    else:
        label = dt.strftime("%d %b %H:%M UTC")
    return f'<time datetime="{escape(text)}" title="{escape(title)}">{escape(label)}</time>'


def count_badge(number: int) -> str:
    return f'<span class="ui-count">{int(number)}</span>'


def _inline_markdown(text: str) -> str:
    """Render a small, safe inline Markdown subset; everything else is escaped."""
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "`":
            run = 1
            while i + run < len(text) and text[i + run] == "`":
                run += 1
            close = text.find("`" * run, i + run)
            if close != -1:
                out.append(f"<code>{escape(text[i + run:close])}</code>")
                i = close + run
                continue
            out.append("`" * run)
            i += run
            continue
        if char == "[":
            close = text.find("](", i + 1)
            if close != -1:
                end = text.find(")", close + 2)
                url = text[close + 2:end].strip() if end != -1 else ""
                if end != -1 and (url.startswith(("https://", "http://", "mailto:")) and " " not in url):
                    label = _inline_markdown(text[i + 1:close])
                    out.append(f'<a href="{escape(url)}" rel="noopener noreferrer">{label}</a>')
                    i = end + 1
                    continue
            out.append("[")
            i += 1
            continue
        marker = None
        if text.startswith("**", i) or text.startswith("__", i):
            marker = ("<strong>", "</strong>", 2)
        elif text.startswith("~~", i):
            marker = ("<del>", "</del>", 2)
        elif char in "*_":
            # Avoid italicising snake_case names such as `min_confidence`.
            if char == "_" and i and (text[i - 1].isalnum() or text[i - 1] == "_"):
                marker = None
            else:
                marker = ("<em>", "</em>", 1)
        if marker:
            open_tag, close_tag, width = marker
            end = text.find(text[i:i + width], i + width)
            if end != -1 and end > i + width:
                if width == 1 and char == "_" and end + 1 < len(text) and text[end + 1].isalnum():
                    end = -1
                else:
                    out.append(open_tag + _inline_markdown(text[i + width:end]) + close_tag)
                    i = end + width
                    continue
            out.append(text[i:i + width])
            i += width
            continue
        out.append(escape(char))
        i += 1
    return "".join(out)


_TOML_WS = re.compile(r"[ \t]+")
_TOML_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_TOML_BOOL = re.compile(r"(?:true|false)(?![A-Za-z0-9_-])")
_TOML_NUM_OR_DATE = re.compile(
    r"(?:"
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?"
    r"|\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
    r"|[+-]?(?:0x[0-9a-fA-F_]+|0o[0-7_]+|0b[01_]+|\d[\d_]*(?:\.[\d_]+)?(?:[eE][+-]?\d[\d_]*)?|inf|nan)"
    r")(?![A-Za-z0-9_.-])"
)
_TOML_PLAIN = re.compile(r'[^\s#"\'=\[\]{},]+')


def _scan_toml_multiline_end(line: str, start: int, delim: str) -> int | None:
    n = len(line)
    if delim == '"""':
        j = start
        while j < n:
            if line[j] == "\\":
                j += 2
            elif line.startswith('"""', j):
                end = j + 3
                while end < n and line[end] == '"' and end < j + 5:
                    end += 1
                return end
            else:
                j += 1
        return None
    idx = line.find("'''", start)
    if idx == -1:
        return None
    end = idx + 3
    while end < n and line[end] == "'" and end < idx + 5:
        end += 1
    return end


def _scan_toml_single_string(line: str, start: int) -> int:
    quote = line[start]
    j = start + 1
    n = len(line)
    while j < n:
        if quote == '"' and line[j] == "\\":
            j += 2
        elif line[j] == quote:
            return j + 1
        else:
            j += 1
    return n


@lru_cache(maxsize=64)
def highlight_toml_lines(text: str) -> tuple[str, ...]:
    """Highlight TOML source into HTML-safe per-line fragments preserving multiline state."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    highlighted: list[str] = []
    multiline: str | None = None
    containers: list[str] = []

    for line in lines:
        out: list[str] = []
        n = len(line)
        i = 0

        def emit(cls: str | None, chunk: str) -> None:
            if not chunk:
                return
            escaped = escape(chunk)
            out.append(f'<span class="{cls}">{escaped}</span>' if cls else escaped)

        if multiline is not None:
            end = _scan_toml_multiline_end(line, 0, multiline)
            if end is None:
                emit("toml-str", line)
                highlighted.append("".join(out))
                continue
            emit("toml-str", line[:end])
            i = end
            multiline = None

        expect_key = not containers
        if i == 0 and not containers:
            ws = _TOML_WS.match(line, i)
            if ws:
                emit(None, ws.group(0))
                i = ws.end()
            if i < n and line[i] == "[":
                double = line.startswith("[[", i)
                j = i + (2 if double else 1)
                while j < n:
                    if line[j] in ('"', "'"):
                        j = _scan_toml_single_string(line, j)
                    elif line[j] == "#":
                        break
                    elif double and line.startswith("]]", j):
                        j += 2
                        break
                    elif not double and line[j] == "]":
                        j += 1
                        break
                    else:
                        j += 1
                emit("toml-section", line[i:j])
                i = j
                expect_key = False

        while i < n:
            ch = line[i]
            if ch in " \t":
                ws = _TOML_WS.match(line, i)
                emit(None, ws.group(0))
                i = ws.end()
            elif ch == "#":
                emit("toml-comment", line[i:])
                break
            elif not expect_key and line.startswith(('"""', "'''"), i):
                delim = line[i:i + 3]
                end = _scan_toml_multiline_end(line, i + 3, delim)
                if end is None:
                    emit("toml-str", line[i:])
                    multiline = delim
                    break
                emit("toml-str", line[i:end])
                i = end
            elif ch in ('"', "'"):
                end = _scan_toml_single_string(line, i)
                emit("toml-key" if expect_key else "toml-str", line[i:end])
                i = end
            elif ch == "=":
                emit(None, "=")
                i += 1
                expect_key = False
            elif ch in "[{":
                emit(None, ch)
                containers.append(ch)
                expect_key = ch == "{"
                i += 1
            elif ch in "]}":
                emit(None, ch)
                if containers:
                    containers.pop()
                expect_key = False
                i += 1
            elif ch == ",":
                emit(None, ",")
                expect_key = bool(containers and containers[-1] == "{")
                i += 1
            elif expect_key:
                key = _TOML_BARE_KEY.match(line, i)
                if key:
                    emit("toml-key", key.group(0))
                    i = key.end()
                else:
                    emit(None, ch)
                    i += 1
            else:
                boundary = i == 0 or not (line[i - 1].isalnum() or line[i - 1] in "_-")
                atom = _TOML_BOOL.match(line, i) if boundary else None
                if atom:
                    emit("toml-atom", atom.group(0))
                    i = atom.end()
                    continue
                num = _TOML_NUM_OR_DATE.match(line, i) if boundary else None
                if num:
                    emit("toml-num", num.group(0))
                    i = num.end()
                    continue
                plain = _TOML_PLAIN.match(line, i)
                if plain:
                    emit(None, plain.group(0))
                    i = plain.end()
                else:
                    emit(None, ch)
                    i += 1

        highlighted.append("".join(out))

    return tuple(highlighted)


def highlight_toml(text: str) -> str:
    """Highlight TOML source into HTML-safe markup."""
    return "\n".join(highlight_toml_lines(text))


def render_markdown(text: str) -> str:
    """Render headings, lists, quotes, fenced code and paragraphs from agent replies.

    Raw HTML is never passed through: all text goes through ``escape`` except for
    the block and inline tags generated here. Nested lists are flattened.
    """
    lines = str(text or "").replace("\r\n", "\n").split("\n")
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            lang = stripped[3:].strip().lower()
            body: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(fence):
                body.append(lines[i])
                i += 1
            i += 1  # Closing fence (or EOF for an unclosed block).
            raw_code = "\n".join(body)
            if lang == "toml":
                blocks.append(f'<pre class="markdown-code"><code class="language-toml">{highlight_toml(raw_code)}</code></pre>')
            else:
                blocks.append(f'<pre class="markdown-code"><code>{escape(raw_code)}</code></pre>')
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{_inline_markdown(heading.group(2))}</h{level}>")
            i += 1
            continue
        if stripped.startswith(">"):
            quoted: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quoted.append(lines[i].strip().lstrip(">").strip())
                i += 1
            blocks.append("<blockquote>" + "<br>".join(_inline_markdown(line) for line in quoted) + "</blockquote>")
            continue
        if re.match(r"^[-*+]\s+", stripped) or re.match(r"^\d+[.)]\s+", stripped):
            ordered = bool(re.match(r"^\d+[.)]\s+", stripped))
            tag = "ol" if ordered else "ul"
            items: list[str] = []
            while i < len(lines):
                item = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$", lines[i])
                if not item:
                    break
                items.append(f"<li>{_inline_markdown(item.group(1))}</li>")
                i += 1
            blocks.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue
        paragraph: list[str] = []
        while i < len(lines) and lines[i].strip():
            if paragraph and (
                lines[i].strip().startswith(("```", "~~~", ">"))
                or re.match(r"^(#{1,6})\s+", lines[i].strip())
                or re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", lines[i])
            ):
                break
            paragraph.append(lines[i].strip())
            i += 1
        blocks.append("<p>" + "<br>".join(_inline_markdown(line) for line in paragraph) + "</p>")
    return "".join(blocks)


def status_pill(label: str, variant: str = "", *, icon_name: str | None = None) -> str:
    cls = f"pill {variant}".strip()
    glyph = icon(icon_name) if icon_name else ""
    return f'<span class="{escape(cls)}">{glyph}{escape(label)}</span>'


def page_heading(
    title: str,
    *,
    landscape: str | None = None,
    meta_html: str = "",
    back: tuple[str, str] | None = None,
    actions_html: str = "",
    title_action: str = "",
) -> str:
    art = LANDSCAPES[landscape] if landscape else ""
    heading_cls = "ui-heading" if art else "ui-heading ui-heading-plain"
    back_html = (
        f'<a class="ui-back" href="{escape(back[0])}">{icon("back")}{escape(back[1])}</a>'
        if back
        else ""
    )
    meta = f'<div class="ui-meta-strip">{meta_html}</div>' if meta_html else ""
    actions = f'<div class="ui-heading-actions">{actions_html}</div>' if actions_html else ""
    heading = f"<h1>{escape(title)}</h1>"
    if title_action:
        heading = f'<div class="ui-heading-line">{heading}{title_action}</div>'
    return f'<div class="{heading_cls}">{art}{back_html}{heading}{meta}{actions}</div>'


def _tabs(label, links, active, *, pending=0, tools=""):
    items = []
    for name, href in links:
        selected = ' aria-current="page"' if href == active else ""
        badge = count_badge(pending) if href == "/reviews" and pending else ""
        items.append(f'<a href="{escape(href)}"{selected}>{escape(name)}{badge}</a>')
    return (
        f'<div class="ui-toolbar"><nav aria-label="{escape(label)}" class="ui-tabs">'
        f'{"".join(items)}</nav>{tools}</div>'
    )


def settings_heading(active, *, both, meta_html="", error=False):
    config = active == "/config"
    links = [("Configuration", "/config"), ("MCP Sessions", "/mcp/sessions")]
    title = "Settings" if both else ("Configuration" if config else "MCP Sessions")
    landscape = "config" if config else "mcp"
    heading = page_heading(title, landscape=None if error else landscape, meta_html=meta_html)
    return heading + (_tabs("Settings", links, active) if both else "")


@dataclass(frozen=True)
class TaskChoice:
    label: str
    glyph: str
    description: str
    href: str


@dataclass(frozen=True)
class TaskNavigation:
    pending: int | None = None  # None when the reviews route is unavailable.
    research: bool = False
    choices: Sequence[TaskChoice] = ()

    def _picker(self):
        if not self.choices:
            return ""
        rows = "".join(
            f'<a class="ui-row ui-list-row ui-row-nav" href="{escape(choice.href)}">'
            f'<span class="ui-mark">{icon(choice.glyph)}</span>'
            f'<span class="ui-info"><span class="ui-title">{escape(choice.label)}</span>'
            f'<span class="ui-meta">{escape(choice.description)}</span></span>'
            f'{icon("chevron-right", cls="ui-icon ui-row-chevron")}</a>'
            for choice in self.choices
        )
        return (
            f'<button type="button" class="btn-sm" popovertarget="task-picker">{icon("plus")}New task</button>'
            '<div id="task-picker" popover role="dialog" aria-labelledby="picker-title">'
            '<h2 id="picker-title">New task<button type="button" class="ui-btn-text" aria-label="Close" '
            f'popovertarget="task-picker" popovertargetaction="hide">{icon("close")}</button></h2>'
            f'<div class="ui-card">{rows}</div></div>'
        )

    def heading(self, active, *, meta_html, tools=""):
        links = [("Overview", "/")]
        if self.pending is not None:
            links.append(("Reviews", "/reviews"))
        if self.research:
            links.append(("Autoresearch", "/autoresearch"))
        links.append(("Monitoring", "/monitoring"))
        landscape = {"/": "queue", "/monitoring": "activity", "/reviews": "reviews", "/autoresearch": "autoresearch"}
        heading = page_heading("Tasks", landscape=landscape[active], meta_html=meta_html, title_action=self._picker())
        return heading + _tabs("Tasks", links, active, pending=self.pending, tools=tools)


def section_heading(title: str, *, count: int | None = None, action_html: str = "") -> str:
    badge = f" {count_badge(count)}" if count is not None else ""
    return f"<h2>{escape(title)}{badge}{action_html}</h2>"


def refresh_link(
    href: str, label: str = "Refresh", *, glyph: str = "refresh", title: str = "", reload_draft: bool = False,
) -> str:
    hint = f' title="{escape(title)}"' if title else ""
    extra = " data-reload-draft" if reload_draft else ""
    return f'<a data-refresh class="ui-refresh" href="{escape(href)}"{extra}{hint}>{icon(glyph)}{escape(label)}</a>'


def render_page(
    title: str,
    body_html: str,
    *,
    nav_links: Sequence[tuple[str, str]] | None = None,
    active_href: str | None = None,
    refresh_seconds: int = 0,
    fragment: bool = False,
    show_logout: bool = False,
    logout_csrf: str = "",
    main_class: str = "",
) -> str:
    main_attr = f' class="{escape(main_class)}"' if main_class else ""
    if refresh_seconds:
        main_attr += f' data-refresh-seconds="{int(refresh_seconds)}"'
    main = f"<main{main_attr}>{body_html}</main>"
    if fragment:
        return main

    nav_html = ""
    if nav_links:
        items = []
        for label, href in nav_links:
            active = ' class="active" aria-current="page"' if active_href == href else ""
            glyph = icon("settings") if label == "Settings" else ""
            items.append(f'<a href="{escape(href)}"{active}>{glyph}{escape(label)}</a>')
        nav_html = f'<nav class="nav" aria-label="Primary">{"".join(items)}</nav>'

    csrf_input = (
        f'<input type="hidden" name="logout_csrf" value="{escape(logout_csrf)}">'
        if logout_csrf
        else ""
    )
    tools_html = (
        '<div class="header-tools">'
        f'<form method="post" action="/logout">{csrf_input}'
        '<button class="nav-logout" type="submit">Log out</button></form>'
        '</div>'
        if show_logout
        else ""
    )

    interactive = refresh_seconds or any(tag in body_html for tag in (
        "<a data-refresh ", "<button data-refresh ", "<button data-copy-prompt ",
    ))
    script = _REFRESH_SCRIPT if interactive else ""
    brand_href = "/" if nav_links else None
    brand_inner = '<img src="/logo.png" alt=""><span class="brand">Arondir</span>'
    brand_html = (
        f'<a class="brand-link" href="{brand_href}">{brand_inner}</a>'
        if brand_href
        else f'<span class="brand-link">{brand_inner}</span>'
    )

    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)} · Arondir</title>"
        f"<style>{STYLE}</style>"
        f'<header><div class="wrap">{brand_html}{nav_html}{tools_html}</div></header>'
        f"{main}{script}</html>"
    )
