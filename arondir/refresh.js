// Update the server-rendered view without recreating the document or its controls.
const main = document.querySelector("main");
const readerToggles = new WeakSet();
const serverOpen = new WeakSet(main.querySelectorAll("details[open]"));
const copyLabels = new WeakMap();
const copyTimers = new WeakMap();
const renderedToml = new WeakMap();
let timer;
let pendingTomlTimer = 0;
let request;
let failures = 0;
let retryAt = 0;

function key(node) {
  if (node.nodeType !== Node.ELEMENT_NODE) return node.nodeName;
  const summary = node.matches("details") ? node.firstElementChild : null;
  const identity = node.getAttribute("id") || node.dataset.key || summary?.id ||
    node.classList[0] || node.getAttribute("name") || "";
  return node.nodeName + ":" + identity;
}

function patch(current, incoming, preservePoll = false) {
  if (current.isEqualNode(incoming)) return;
  if (current.nodeType !== Node.ELEMENT_NODE) {
    current.nodeValue = incoming.nodeValue;
    return;
  }
  if (current.hasAttribute("data-preserve") || (preservePoll && current.hasAttribute("data-preserve-poll"))) return;

  // Radio/checkbox state (e.g. the Config file / Reference tabs) is a reader
  // choice, not server data: keep it across patches like details toggles.
  const checked = current instanceof HTMLInputElement && ["checkbox", "radio"].includes(current.type)
    ? current.checked : undefined;

  // Follow the server's default (e.g. failure diagnostics) until the reader
  // changes it. Native disclosure state can also change without a click.
  if (current instanceof HTMLDetailsElement) {
    if (readerToggles.has(current) || current.open !== serverOpen.has(current)) {
      incoming.open = current.open;
    } else if (incoming.open) {
      serverOpen.add(current);
    } else {
      serverOpen.delete(current);
    }
  }

  // Dirty controls keep their value. Hidden fields still receive fresh tokens.
  for (const name of current.getAttributeNames()) {
    if (!incoming.hasAttribute(name)) current.removeAttribute(name);
  }
  for (const { name, value } of incoming.attributes) {
    if (current.getAttribute(name) !== value) current.setAttribute(name, value);
  }
  if (checked !== undefined) current.checked = checked;

  // Match repeated rows by stable server IDs, other siblings in display order.
  const available = new Map();
  for (const node of current.childNodes) {
    const id = key(node);
    if (!available.has(id)) available.set(id, []);
    available.get(id).push(node);
  }
  const children = [...incoming.childNodes].map(child => [child, available.get(key(child))?.shift()]);
  // When the oldest log row expires, leave the other 39 nodes in place.
  for (const unused of available.values()) {
    for (const node of unused) node.remove();
  }
  let cursor = current.firstChild;
  for (const [child, match] of children) {
    if (!match) {
      current.insertBefore(child, cursor);
    } else {
      if (match !== cursor) current.insertBefore(match, cursor);
      patch(match, child, preservePoll);
      cursor = match.nextSibling;
    }
  }
}

function scrollConfigMessages() {
  const scroller = main.querySelector(".config-messages-scroll") ?? main.querySelector("#config-messages");
  if (scroller) scroller.scrollTop = scroller.scrollHeight;
}

function update(next, trigger, url) {
  const focused = document.activeElement;
  const follow = !trigger && main.querySelector("#session-log") && !main.querySelector("#diagnosis") &&
    window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2;
  const beforeMessages = main.querySelector("#config-messages");
  const beforeArticle = beforeMessages?.querySelector(":scope > article:last-of-type");
  const beforeKey = beforeArticle?.dataset.key ?? beforeMessages?.lastElementChild?.className;
  const beforeHtml = beforeArticle?.innerHTML ?? beforeMessages?.lastElementChild?.innerHTML;
  // Only the original POST response contains a newly created MCP token.
  const token = main.querySelector("#created-token");
  if (token) (next.querySelector(".ui-toolbar") || next.querySelector(".ui-heading")).after(token.cloneNode(true));
  // A task or conversation update must leave the draft, its revision and
  // validation feedback together, even across edits in another tab.
  const scope = trigger?.closest("[data-refresh-scope]");
  const incoming = scope ? next.ownerDocument.getElementById(scope.id) : next;
  if (!incoming) throw new Error("Missing refresh scope");
  for (const item of incoming.querySelectorAll("details[open]")) serverOpen.add(item);
  patch(scope || main, incoming, !trigger?.hasAttribute("data-reload-draft"));
  const paging = trigger?.hasAttribute("data-refresh-page");
  if (paging) {
    history.pushState(null, "", url);
  } else if (trigger && !scope && url.search !== location.search) {
    history.replaceState(null, "", url);
  }
  const target = trigger && url.hash && document.getElementById(url.hash.slice(1));
  if (target) {
    target.focus({ preventScroll: true });
    target.scrollIntoView({ block: paging ? "start" : "nearest" });
  } else if (focused && focused !== document.activeElement) {
    // At completion a live entry link becomes a summary with the same ID.
    const replacement = focused.isConnected ? focused : document.getElementById(focused.id);
    replacement?.focus({ preventScroll: true });
  }
  if (follow) window.scrollTo(0, document.documentElement.scrollHeight);
  const afterMessages = main.querySelector("#config-messages");
  const afterArticle = afterMessages?.querySelector(":scope > article:last-of-type");
  const afterKey = afterArticle?.dataset.key ?? afterMessages?.lastElementChild?.className;
  const afterHtml = afterArticle?.innerHTML ?? afterMessages?.lastElementChild?.innerHTML;
  if (!trigger?.matches('button[value^="before-"]') && afterMessages &&
      (afterKey !== beforeKey || afterHtml !== beforeHtml || trigger?.matches('button[value="latest"]'))) {
    scrollConfigMessages();
  }
  syncConfigEditor(main.querySelector("#config-text"));
}

const TOML_WS = /^[ \t]+/;
const TOML_BARE_KEY = /^[A-Za-z0-9_-]+/;
const TOML_BOOL = /^(?:true|false)(?![A-Za-z0-9_-])/;
const TOML_NUM_OR_DATE = /^(?:\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?|\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?|[+-]?(?:0x[0-9a-fA-F_]+|0o[0-7_]+|0b[01_]+|\d[\d_]*(?:\.[\d_]+)?(?:[eE][+-]?\d[\d_]*)?|inf|nan))(?![A-Za-z0-9_.-])/;
const TOML_PLAIN = /^[^\s#"'=\[\]{},]+/;

function scanTomlMultilineEnd(line, start, delim) {
  const n = line.length;
  if (delim === '"""') {
    let j = start;
    while (j < n) {
      if (line[j] === "\\") {
        j += 2;
      } else if (line.startsWith('"""', j)) {
        let end = j + 3;
        while (end < n && line[end] === '"' && end < j + 5) end += 1;
        return end;
      } else {
        j += 1;
      }
    }
    return -1;
  }
  const idx = line.indexOf("'''", start);
  if (idx === -1) return -1;
  let end = idx + 3;
  while (end < n && line[end] === "'" && end < idx + 5) end += 1;
  return end;
}

function scanTomlSingleString(line, start) {
  const quote = line[start];
  let j = start + 1;
  while (j < line.length) {
    if (quote === '"' && line[j] === "\\") {
      j += 2;
    } else if (line[j] === quote) {
      return j + 1;
    } else {
      j += 1;
    }
  }
  return line.length;
}

function renderTomlInto(code, text) {
  const frag = document.createDocumentFragment();
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  let multiline = null;
  const containers = [];

  const emit = (cls, chunk) => {
    if (!chunk) return;
    if (!cls) {
      frag.append(document.createTextNode(chunk));
      return;
    }
    const span = document.createElement("span");
    span.className = cls;
    span.textContent = chunk;
    frag.append(span);
  };

  for (let idx = 0; idx < lines.length; idx += 1) {
    if (idx > 0) frag.append(document.createTextNode("\n"));
    const line = lines[idx];
    const n = line.length;
    let i = 0;

    if (multiline !== null) {
      const end = scanTomlMultilineEnd(line, 0, multiline);
      if (end === -1) {
        emit("toml-str", line);
        continue;
      }
      emit("toml-str", line.slice(0, end));
      i = end;
      multiline = null;
    }

    let expectKey = containers.length === 0;
    if (i === 0 && containers.length === 0) {
      const ws = TOML_WS.exec(line);
      if (ws) {
        emit(null, ws[0]);
        i = ws[0].length;
      }
      if (i < n && line[i] === "[") {
        const dbl = line.startsWith("[[", i);
        let j = i + (dbl ? 2 : 1);
        while (j < n) {
          if (line[j] === '"' || line[j] === "'") {
            j = scanTomlSingleString(line, j);
          } else if (line[j] === "#") {
            break;
          } else if (dbl && line.startsWith("]]", j)) {
            j += 2;
            break;
          } else if (!dbl && line[j] === "]") {
            j += 1;
            break;
          } else {
            j += 1;
          }
        }
        emit("toml-section", line.slice(i, j));
        i = j;
        expectKey = false;
      }
    }

    while (i < n) {
      const ch = line[i];
      const rest = line.slice(i);
      if (ch === " " || ch === "\t") {
        const ws = TOML_WS.exec(rest)[0];
        emit(null, ws);
        i += ws.length;
      } else if (ch === "#") {
        emit("toml-comment", rest);
        break;
      } else if (!expectKey && (line.startsWith('"""', i) || line.startsWith("'''", i))) {
        const delim = line.slice(i, i + 3);
        const end = scanTomlMultilineEnd(line, i + 3, delim);
        if (end === -1) {
          emit("toml-str", rest);
          multiline = delim;
          break;
        }
        emit("toml-str", line.slice(i, end));
        i = end;
      } else if (ch === '"' || ch === "'") {
        const end = scanTomlSingleString(line, i);
        emit(expectKey ? "toml-key" : "toml-str", line.slice(i, end));
        i = end;
      } else if (ch === "=") {
        emit(null, "=");
        i += 1;
        expectKey = false;
      } else if (ch === "[" || ch === "{") {
        emit(null, ch);
        containers.push(ch);
        expectKey = ch === "{";
        i += 1;
      } else if (ch === "]" || ch === "}") {
        emit(null, ch);
        if (containers.length) containers.pop();
        expectKey = false;
        i += 1;
      } else if (ch === ",") {
        emit(null, ",");
        expectKey = containers.length > 0 && containers[containers.length - 1] === "{";
        i += 1;
      } else if (expectKey) {
        const key = TOML_BARE_KEY.exec(rest);
        if (key) {
          emit("toml-key", key[0]);
          i += key[0].length;
        } else {
          emit(null, ch);
          i += 1;
        }
      } else {
        const boundary = i === 0 || !/[A-Za-z0-9_-]/.test(line[i - 1]);
        const atom = boundary ? TOML_BOOL.exec(rest) : null;
        if (atom) {
          emit("toml-atom", atom[0]);
          i += atom[0].length;
          continue;
        }
        const num = boundary ? TOML_NUM_OR_DATE.exec(rest) : null;
        if (num) {
          emit("toml-num", num[0]);
          i += num[0].length;
          continue;
        }
        const plain = TOML_PLAIN.exec(rest);
        if (plain) {
          emit(null, plain[0]);
          i += plain[0].length;
        } else {
          emit(null, ch);
          i += 1;
        }
      }
    }
  }

  if (text.endsWith("\n") || text.endsWith("\r")) {
    frag.append(document.createTextNode(" "));
  }
  code.replaceChildren(frag);
}

function syncConfigScroll(textarea) {
  const code = textarea?.closest(".config-editor-wrap")?.querySelector("#config-highlight-code");
  if (!code) return;
  code.style.transform = `translate(${-textarea.scrollLeft}px, ${-textarea.scrollTop}px)`;
}

function syncConfigEditor(textarea) {
  clearTimeout(pendingTomlTimer);
  pendingTomlTimer = 0;
  const wrap = textarea?.closest(".config-editor-wrap");
  const code = wrap?.querySelector("#config-highlight-code");
  if (!wrap || !code) return;
  if (renderedToml.get(code) !== textarea.value) {
    renderTomlInto(code, textarea.value);
    renderedToml.set(code, textarea.value);
  }
  wrap.classList.add("is-highlighted");
  syncConfigScroll(textarea);
}

function scheduleConfigEditor(textarea) {
  clearTimeout(pendingTomlTimer);
  pendingTomlTimer = setTimeout(() => syncConfigEditor(textarea), 16);
}

function schedule() {
  clearTimeout(timer);
  const seconds = Number(main.dataset.refreshSeconds);
  if (seconds > 0 && !document.hidden && !request) {
    const delay = Math.max(seconds * 1000, retryAt - Date.now());
    // Long Retry-After deadlines must not overflow the browser's timer.
    timer = delay > 2147483647 ? setTimeout(schedule, 2147483647) : setTimeout(() => refresh(), delay);
  }
}

function deferPoll(response) {
  const seconds = Number(main.dataset.refreshSeconds);
  if (!seconds) return;
  if (response && !response.ok && response.status < 500 && ![408, 429].includes(response.status)) {
    delete main.dataset.refreshSeconds;
    return;
  }
  // Spread retries over the last fifth of an exponentially growing interval.
  failures = Math.min(failures + 1, 6);
  const limit = Math.min(60000, seconds * 1000 * 2 ** failures);
  const now = Date.now();
  const hint = response?.headers.get("Retry-After");
  const deadline = /^\d+$/.test(hint) ? now + Number(hint) * 1000 : Date.parse(hint);
  retryAt = Math.max(now + limit * (0.8 + Math.random() * 0.2), Number.isFinite(deadline) ? deadline : 0);
}

const notice = document.createElement("div");
notice.className = "banner notice";
notice.setAttribute("role", "alert");

function stopRefresh() {
  clearTimeout(timer);
  if (!request) return;
  request.controller.abort();
  request.trigger?.removeAttribute("aria-busy");
  request = null;
}

async function refresh(url = new URL(location.href), trigger = null, body = null) {
  stopRefresh();
  const controller = new AbortController();
  request = { controller, trigger };
  const editor = (body || trigger?.hasAttribute("data-reload-draft"))
    ? trigger?.closest("#config-editor")?.querySelector("#config-text")
    : null;
  const draft = editor?.value;
  trigger?.setAttribute("aria-busy", "true");
  let response;
  try {
    response = await fetch(url, {
      method: body ? "POST" : "GET", body,
      headers: { "X-Arondir-Refresh": "1" },
      mode: "same-origin", redirect: "error", cache: "no-store",
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]),
    });
    if (controller.signal.aborted) return;
    if (response.status === 401) {
      delete main.dataset.refreshSeconds;
      const link = document.createElement("a");
      link.href = "/login?next=" + encodeURIComponent(location.pathname + location.search);
      link.textContent = "Sign in again";
      notice.replaceChildren("Your session expired. ", link);
      main.prepend(notice);
      return;
    }
    if (!response.ok || !response.headers.get("content-type")?.startsWith("text/html")) {
      throw new Error("Refresh failed");
    }
    const html = await response.text();
    if (controller.signal.aborted) return;
    const doc = new DOMParser().parseFromString(html, "text/html");
    const next = doc.querySelector("body > main:only-child");
    if (!next || doc.querySelector("script, header")) throw new Error("Unexpected refresh response");
    // Both file revisions and proposal diffs must match the draft the user sees.
    if (editor && editor.value !== draft) {
      notice.textContent = body ? "Draft changed. Check the conversation again for updated proposals."
        : "File reload cancelled because you edited the draft.";
      main.prepend(notice);
      return;
    }
    notice.remove();
    update(next, trigger, url);
    if (editor && !body && trigger?.hasAttribute("data-reload-draft")) {
      editor.value = editor.defaultValue;
      syncConfigEditor(editor);
    }
    failures = 0;
    retryAt = 0;
  } catch {
    if (controller.signal.aborted) return;
    deferPoll(response);
    if (!notice.isConnected) {
      notice.textContent = "Could not refresh. The last available data is still shown.";
      main.prepend(notice);
    }
  } finally {
    if (request?.controller === controller) {
      trigger?.removeAttribute("aria-busy");
      request = null;
      schedule();
    }
  }
}

main.addEventListener("click", async event => {
  const copy = event.target.closest("button[data-copy-prompt]");
  if (copy) {
    const prompt = document.getElementById("fix-prompt");
    const label = copy.querySelector("span");
    let original = copyLabels.get(copy);
    if (!original) {
      original = label.textContent;
      copyLabels.set(copy, original);
    }
    try {
      await navigator.clipboard.writeText(prompt.textContent);
    } catch {
      // The local HTTP dashboard may not have the secure Clipboard API.
      const selection = window.getSelection();
      selection.selectAllChildren(prompt);
      if (!document.execCommand?.("copy")) {
        clearTimeout(copyTimers.get(copy));
        label.textContent = "Select and copy";
        return;
      }
      selection.removeAllRanges();
    }
    label.textContent = "Copied";
    clearTimeout(copyTimers.get(copy));
    copyTimers.set(copy, setTimeout(() => { label.textContent = original; }, 2500));
    return;
  }
  const summary = event.target.closest("details > summary");
  if (summary) readerToggles.add(summary.parentElement);
  const link = event.target.closest("a[data-refresh]");
  if (!link || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const url = new URL(link.href);
  if (url.origin !== location.origin || url.pathname !== location.pathname) return;
  event.preventDefault();
  const filters = link.closest(".run-filters");
  if (filters) {
    filters.open = false;
    filters.querySelector("summary").focus({ preventScroll: true });
  }
  refresh(url, link);
});

document.addEventListener("click", event => {
  const filters = main.querySelector(".run-filters[open]");
  if (filters && !filters.contains(event.target)) filters.open = false;
});

main.addEventListener("keydown", event => {
  const filters = event.target.closest(".run-filters[open]");
  if (filters && event.key === "Escape") {
    filters.open = false;
    filters.querySelector("summary").focus();
  }
});

// Reading conversation history needs the current draft to render proposal diffs.
// Only these read-only config actions opt in. Never replay a write on a timer.
main.addEventListener("submit", event => {
  if (event.submitter?.matches("#config-editor button[data-refresh]")) {
    event.preventDefault();
    const data = new FormData(event.target, event.submitter);
    const action = event.submitter.getAttribute("formaction") ?? event.target.getAttribute("action");
    const url = new URL(action || location.href, document.baseURI);
    refresh(url, event.submitter, new URLSearchParams(data));
  } else {
    stopRefresh();
  }
});

main.addEventListener("input", event => {
  if (event.target.id === "config-text") scheduleConfigEditor(event.target);
});

main.addEventListener("scroll", event => {
  if (event.target.id === "config-text") syncConfigScroll(event.target);
}, true);

document.addEventListener("visibilitychange", schedule);
window.addEventListener("popstate", () => {
  if (main.querySelector("#session-log, .run-filters")) refresh();
});
window.addEventListener("pagehide", stopRefresh);
window.addEventListener("pageshow", schedule);
syncConfigEditor(main.querySelector("#config-text"));
schedule();
scrollConfigMessages();
