/* BOBI chat UI.
 *
 * Talks to Python through window.pywebview.api. Every method there is async,
 * so everything here is too.
 *
 * Rendering rule: model output is inserted with textContent, never innerHTML.
 * The server hands us typed blocks precisely so the UI never has to parse or
 * trust markup.
 */

const POLL_MS = 100;
const STATUS_MS = 3000;

const state = {
  sessions: [],
  currentSessionId: null,
  messages: [],
  pending: null,       // { requestId, startedAt }
  search: "",
  renaming: null,
  stickToBottom: true,
  model: "",           // both mirror the server's advertised lists; see
  mode: "",            // syncPickers()
};

const $ = (id) => document.getElementById(id);
const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
};

function relativeTime(iso) {
  if (!iso) return "";
  const then = Date.parse(iso.endsWith("Z") ? iso : iso + "Z");
  if (Number.isNaN(then)) return "";
  const seconds = Math.max(0, (Date.now() - then) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  if (seconds < 604800) return `${Math.floor(seconds / 86400)}d ago`;
  return new Date(then).toLocaleDateString();
}

function clockTime(iso) {
  if (!iso) return "";
  const then = Date.parse(iso.endsWith("Z") ? iso : iso + "Z");
  if (Number.isNaN(then)) return "";
  return new Date(then).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function compactNumber(n) {
  return n >= 1000 ? (n / 1000).toFixed(1).replace(/\.0$/, "") + "k" : String(n);
}

/* ── Theme ───────────────────────────────────────────────── */

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem("bobi-theme", theme);
  } catch (e) {
    /* storage can be unavailable in a packaged webview; the theme just
       will not persist, which is not worth failing over */
  }
}

function initTheme() {
  let saved = null;
  try {
    saved = localStorage.getItem("bobi-theme");
  } catch (e) { /* see above */ }
  applyTheme(saved || "dark");
}

$("theme-toggle").addEventListener("click", () => {
  applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
});

/* ── Sidebar ─────────────────────────────────────────────── */

async function refreshSessions() {
  state.sessions = (await window.pywebview.api.get_sessions()) || [];
  renderSessions();
}

function matchesSearch(session) {
  if (!state.search) return true;
  const needle = state.search.toLowerCase();
  return (
    (session.title || "").toLowerCase().includes(needle) ||
    (session.preview || "").toLowerCase().includes(needle)
  );
}

function renderSessions() {
  const list = $("session-list");
  list.replaceChildren();

  const visible = state.sessions.filter(matchesSearch);
  if (!visible.length) {
    list.append(el("div", "session-meta", state.search ? "No matches" : "No chats yet"));
    return;
  }

  for (const session of visible) {
    list.append(
      state.renaming === session.session_id
        ? renameRow(session)
        : sessionRow(session)
    );
  }
}

function sessionRow(session) {
  const row = el("div", "session");
  if (session.session_id === state.currentSessionId) row.classList.add("active");
  // Titles are cut from the user's first message, so they are Hebrew whenever
  // the chat is.
  row.append(autoDir(el("div", "session-title", session.title || "New Chat")));

  const parts = [relativeTime(session.updated_at)];
  if (session.message_count) parts.push(`${session.message_count} msg`);
  row.append(el("div", "session-meta", parts.filter(Boolean).join(" · ")));

  const menu = el("div", "session-menu");
  const rename = el("button", null, "✎");
  rename.title = "Rename";
  rename.addEventListener("click", (event) => {
    event.stopPropagation();
    state.renaming = session.session_id;
    renderSessions();
  });

  const remove = el("button", "danger", "✕");
  remove.title = "Delete";
  remove.addEventListener("click", async (event) => {
    event.stopPropagation();
    if (!confirm(`Delete "${session.title || "New Chat"}"? This cannot be undone.`)) return;
    await window.pywebview.api.delete_session(session.session_id);
    if (session.session_id === state.currentSessionId) {
      state.currentSessionId = null;
      state.messages = [];
      $("chat-title").textContent = "New Chat";
      renderMessages();
    }
    await refreshSessions();
  });

  menu.append(rename, remove);
  row.append(menu);
  row.addEventListener("click", () => openSession(session.session_id));

  // Double-click renames too. The pencil is small, and renaming a chat by
  // double-clicking its name is what every file manager has trained people
  // to expect.
  row.addEventListener("dblclick", (event) => {
    event.stopPropagation();
    state.renaming = session.session_id;
    renderSessions();
  });
  return row;
}

function renameRow(session) {
  const row = el("div", "session");
  const input = autoDir(el("input", "rename-input"));
  input.value = session.title || "";

  const commit = async () => {
    if (state.renaming !== session.session_id) return;
    state.renaming = null;
    await window.pywebview.api.rename_session(session.session_id, input.value);
    if (session.session_id === state.currentSessionId) {
      $("chat-title").textContent = input.value.trim() || "New Chat";
    }
    await refreshSessions();
  };

  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); commit(); }
    if (event.key === "Escape") { state.renaming = null; renderSessions(); }
  });
  input.addEventListener("blur", commit);

  row.append(input);
  setTimeout(() => { input.focus(); input.select(); }, 0);
  return row;
}

$("search").addEventListener("input", (event) => {
  state.search = event.target.value.trim();
  renderSessions();
});

$("search").addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.target.value = "";
    state.search = "";
    renderSessions();
  }
});

/* ── Blocks ──────────────────────────────────────────────── */

/* Fill a node from a block's `spans`, falling back to plain text.
 *
 * Every span becomes an element with textContent set -- never innerHTML. The
 * server sends styling as data (`{"text": "...", "bold": true}`) precisely so
 * the UI never parses markup, and that guarantee only holds if this stays the
 * only place spans are turned into elements.
 */
function fillStyled(node, block, content) {
  if (!Array.isArray(block.spans) || !block.spans.length) {
    node.textContent = content;
    return node;
  }
  for (const span of block.spans) {
    const text = span.text || "";
    if (span.bold) node.append(el("strong", null, text));
    else if (span.code) node.append(el("code", "inline-code", text));
    else node.append(document.createTextNode(text));
  }
  return node;
}

/* Hebrew and other RTL text must lay out right-to-left, but the same UI shows
 * English. dir="auto" lets the browser decide per element from the first
 * strong character, which is right for both without a language setting. */
function autoDir(node) {
  node.dir = "auto";
  return node;
}

function renderBlock(block) {
  const content = block.content !== undefined ? block.content : (block.text || "");

  switch (block.type) {
    case "heading": {
      const level = Math.min(Math.max(block.level || 2, 1), 3);
      return autoDir(fillStyled(el("h" + level), block, content));
    }

    case "divider":
      return document.createElement("hr");

    case "box": {
      const styles = ["info", "success", "warning", "error"];
      const style = styles.includes(block.style) ? block.style : "info";
      return autoDir(fillStyled(el("div", `box box-${style}`), block, content));
    }

    case "code": {
      const wrap = el("div", "code-wrap");
      const pre = document.createElement("pre");
      const code = el("code", null, content);
      pre.append(code);
      wrap.append(pre);
      if (block.language) wrap.append(el("span", "code-lang", block.language));
      wrap.append(copyButton(content));
      return wrap;
    }

    default: {
      const p = document.createElement("p");
      if (block.bold) p.append(el("strong", null, content));
      else fillStyled(p, block, content);
      return autoDir(p);
    }
  }
}

function copyButton(text) {
  const button = el("button", "copy-btn", "Copy");
  button.type = "button";
  button.addEventListener("click", async (event) => {
    event.stopPropagation();
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = "Copied";
    } catch (e) {
      // Clipboard access can be blocked in an embedded webview. Fall back to
      // selecting the text so the user can still copy it by hand.
      button.textContent = "Select it";
    }
    setTimeout(() => { button.textContent = "Copy"; }, 1400);
  });
  return button;
}

/* ── Messages ────────────────────────────────────────────── */

function renderMessages() {
  const container = $("messages");
  container.replaceChildren();

  if (!state.messages.length && !state.pending) {
    container.append(emptyState());
    return;
  }

  for (const message of state.messages) {
    container.append(message.role === "user" ? userTurn(message) : botTurn(message));
  }
  if (state.pending) container.append(thinkingTurn());

  scrollToBottom(true);
}

function emptyState() {
  const wrap = el("div", "empty");
  wrap.append(el("h2", null, "Ask me something"));
  wrap.append(el("p", null, "Your chats are saved locally and listed on the left."));
  return wrap;
}

function userTurn(message) {
  const turn = el("div", "turn turn-user");
  const bubble = autoDir(el("div", "bubble", message.text || ""));
  bubble.title = clockTime(message.timestamp);
  turn.append(bubble);
  return turn;
}

function botTurn(message) {
  const turn = el("div", "turn turn-bot");
  const blocks = el("div", "blocks");
  const list = message.blocks && message.blocks.length
    ? message.blocks
    : [{ type: "text", content: message.text || "" }];
  for (const block of list) blocks.append(renderBlock(block));
  turn.append(blocks);

  const foot = el("div", "turn-foot");
  const stamp = clockTime(message.timestamp);
  if (stamp) foot.append(el("span", null, stamp));

  if (message.status === "error") {
    foot.classList.add("always");
    const retry = el("button", "retry-btn", "Try again");
    retry.type = "button";
    retry.addEventListener("click", () => retryTurn(message.request_id));
    foot.append(retry);
  } else {
    const plain = list
      .map((b) => (b.content !== undefined ? b.content : b.text || ""))
      .join("\n\n");
    foot.append(copyPlainButton(plain));
  }

  turn.append(foot);
  return turn;
}

function copyPlainButton(text) {
  const button = el("button", "retry-btn", "Copy");
  button.type = "button";
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = "Copied";
    } catch (e) { button.textContent = "Blocked"; }
    setTimeout(() => { button.textContent = "Copy"; }, 1400);
  });
  return button;
}

function thinkingTurn() {
  const turn = el("div", "turn turn-bot");
  const row = el("div", "thinking");
  row.append(el("span", "pip"), el("span", "pip"), el("span", "pip"));
  const elapsed = el("span", "elapsed", "");
  row.append(elapsed);
  turn.append(row);
  turn.dataset.thinking = "1";
  return turn;
}

function tickElapsed() {
  if (!state.pending) return;
  const node = document.querySelector('[data-thinking="1"] .elapsed');
  if (!node) return;
  const seconds = Math.floor((Date.now() - state.pending.startedAt) / 1000);
  node.textContent = seconds >= 2 ? `${seconds}s` : "";
}

/* ── Scrolling ───────────────────────────────────────────── */

const messagesEl = $("messages");

messagesEl.addEventListener("scroll", () => {
  const distance = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight;
  state.stickToBottom = distance < 60;
  $("scroll-hint").classList.toggle("hidden", state.stickToBottom);
});

function scrollToBottom(onlyIfSticking) {
  // Yanking someone back down while they are reading older messages is the
  // single most irritating thing a chat UI can do.
  if (onlyIfSticking && !state.stickToBottom) {
    $("scroll-hint").classList.remove("hidden");
    return;
  }
  messagesEl.scrollTop = messagesEl.scrollHeight;
  state.stickToBottom = true;
  $("scroll-hint").classList.add("hidden");
}

$("scroll-hint").addEventListener("click", () => scrollToBottom(false));

/* ── Context meter ───────────────────────────────────────── */

function updateMeter(usage) {
  const fill = $("meter-fill");
  const label = $("meter-label");

  if (!usage || !usage.budget_tokens) {
    fill.style.width = "0%";
    fill.className = "";
    label.textContent = "—";
    $("context-meter").title = "LLM context used";
    return;
  }

  const ratio = Math.min(usage.context_tokens / usage.budget_tokens, 1);
  fill.style.width = `${(ratio * 100).toFixed(1)}%`;
  fill.className = ratio > 0.9 ? "hot" : ratio > 0.7 ? "warm" : "";
  label.textContent =
    `${compactNumber(usage.context_tokens)}/${compactNumber(usage.budget_tokens)}`;

  const dropped = usage.dropped_turns
    ? `, ${usage.dropped_turns} older turn(s) summarized away`
    : "";
  $("context-meter").title =
    `LLM context: ${usage.context_tokens} of ${usage.budget_tokens} tokens${dropped}`;
}

function lastUsage() {
  for (let i = state.messages.length - 1; i >= 0; i--) {
    const usage = state.messages[i].usage;
    if (usage && usage.budget_tokens) return usage;
  }
  return null;
}

/* ── Sessions: open / create ─────────────────────────────── */

async function openSession(sessionId) {
  const session = await window.pywebview.api.load_session(sessionId);
  if (!session) return;
  state.currentSessionId = session.session_id;
  state.messages = session.messages || [];
  state.stickToBottom = true;
  $("chat-title").textContent = session.title || "New Chat";
  renderMessages();
  scrollToBottom(false);
  updateMeter(lastUsage());
  renderSessions();
}

async function startNewChat() {
  const session = await window.pywebview.api.new_session();
  state.currentSessionId = session.session_id;
  state.messages = [];
  $("chat-title").textContent = session.title;
  renderMessages();
  updateMeter(null);
  await refreshSessions();
  $("prompt").focus();
}

$("new-chat").addEventListener("click", startNewChat);

/* ── Composer ────────────────────────────────────────────── */

const promptEl = $("prompt");

// Keep in step with #prompt max-height in style.css.
const PROMPT_MAX_HEIGHT = 190;

function autoGrow() {
  promptEl.style.height = "auto";

  // scrollHeight excludes the border, but box-sizing is border-box, so
  // assigning it directly leaves the content box short by the border and the
  // field scrolls even when a single line is showing.
  const border = promptEl.offsetHeight - promptEl.clientHeight;
  const needed = promptEl.scrollHeight + border;

  promptEl.style.height = Math.min(needed, PROMPT_MAX_HEIGHT) + "px";
  // Only once the box has stopped growing is there anything to scroll.
  promptEl.style.overflowY = needed > PROMPT_MAX_HEIGHT ? "auto" : "hidden";
}

promptEl.addEventListener("input", autoGrow);

promptEl.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});

function setBusy(busy) {
  promptEl.disabled = busy;
  $("send").disabled = busy;
  $("pending-note").textContent = busy ? "waiting for a reply…" : "";
  if (!busy) promptEl.focus();
}

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = promptEl.value.trim();
  if (!text || state.pending) return;

  promptEl.value = "";
  autoGrow();
  setBusy(true);

  const sent = await window.pywebview.api.send_prompt(text, state.model, state.mode);
  if (!sent) { setBusy(false); return; }

  state.currentSessionId = sent.session_id;
  state.pending = { requestId: sent.request_id, startedAt: Date.now() };
  state.messages.push({ role: "user", text, request_id: sent.request_id,
                        timestamp: new Date().toISOString() });
  $("chat-title").textContent = sent.title;
  state.stickToBottom = true;
  renderMessages();
  await refreshSessions();
});

async function retryTurn(requestId) {
  if (state.pending) return;
  setBusy(true);
  const sent = await window.pywebview.api.retry(requestId);
  if (!sent) { setBusy(false); return; }

  // The failed exchange was dropped server-side; reload so the transcript
  // matches what is actually stored rather than patching it by hand.
  const session = await window.pywebview.api.load_session(sent.session_id);
  state.messages = session ? session.messages : [];
  state.pending = { requestId: sent.request_id, startedAt: Date.now() };
  state.stickToBottom = true;
  renderMessages();
  await refreshSessions();
}

/* ── Polling ─────────────────────────────────────────────── */

async function poll() {
  let responses;
  try {
    responses = await window.pywebview.api.poll_response();
  } catch (e) {
    return; // the bridge is briefly unavailable during startup or teardown
  }
  if (!responses || !responses.length) return;

  let changed = false;
  for (const response of responses) {
    if (state.pending && response.request_id === state.pending.requestId) {
      state.pending = null;
      setBusy(false);
    }
    // A reply can arrive for a session the user has since navigated away
    // from. It is already saved to history; just do not splice it in here.
    if (response.session_id !== state.currentSessionId) continue;

    state.messages.push({
      role: "bot",
      blocks: response.blocks || [],
      status: response.status || "ok",
      usage: response.usage || {},
      request_id: response.request_id,
      timestamp: response.created_at,
    });
    updateMeter(response.usage);
    changed = true;
  }

  if (changed) renderMessages();
  await refreshSessions();
}

async function pollStatus() {
  let status;
  try {
    status = await window.pywebview.api.get_status();
  } catch (e) {
    return;
  }
  const dot = $("status-dot");
  const text = $("status-text");

  if (!status.online) {
    dot.className = "dot dot-offline";
    text.textContent = "server offline";
  } else if (status.llm === "stub") {
    dot.className = "dot dot-stub";
    text.textContent = "stub mode — no LLM";
  } else {
    dot.className = "dot dot-online";
    text.textContent = "connected";
  }

  syncPickers(status);
}

/* ── Model and mode pickers ──────────────────────────────── */

/* Both lists come from the server's config by way of the heartbeat, so the
 * app never offers a model or mode the server would refuse. Rebuilt only when
 * the list actually changes -- rewriting the options on every poll would drop
 * an open dropdown and stomp the user's selection three times a second. */
function syncPickers(status) {
  fillPicker($("model-select"), status.models || [], "model", status.default_model);
  fillPicker($("mode-select"), status.modes || [], "mode", (status.modes || [])[0]);
}

function fillPicker(select, values, key, fallback) {
  const signature = values.join(" ");
  if (select.dataset.signature === signature) return;
  select.dataset.signature = signature;

  const remembered = state[key] || readStored(key) || fallback || values[0] || "";
  select.replaceChildren();

  if (!values.length) {
    const option = el("option", null, "unavailable");
    option.value = "";
    select.append(option);
    select.disabled = true;
    state[key] = "";
    return;
  }

  for (const value of values) {
    const option = el("option", null, value);
    option.value = value;
    select.append(option);
  }
  select.disabled = false;

  // A remembered choice the server no longer offers falls back rather than
  // silently selecting nothing.
  const chosen = values.includes(remembered) ? remembered : values[0];
  select.value = chosen;
  state[key] = chosen;
}

function readStored(key) {
  try {
    return localStorage.getItem("bobi-" + key);
  } catch (e) {
    return null;  // storage can be unavailable in a packaged webview
  }
}

function rememberPick(key, value) {
  state[key] = value;
  try {
    localStorage.setItem("bobi-" + key, value);
  } catch (e) { /* see readStored */ }
}

$("model-select").addEventListener("change", (event) => {
  rememberPick("model", event.target.value);
});

$("mode-select").addEventListener("change", (event) => {
  rememberPick("mode", event.target.value);
});

/* ── Shortcuts ───────────────────────────────────────────── */

document.addEventListener("keydown", (event) => {
  const meta = event.ctrlKey || event.metaKey;
  if (meta && event.key.toLowerCase() === "n") {
    event.preventDefault();
    startNewChat();
  }
  if (meta && event.key.toLowerCase() === "k") {
    event.preventDefault();
    $("search").focus();
    $("search").select();
  }
});

/* ── Boot ────────────────────────────────────────────────── */

async function boot() {
  initTheme();
  await refreshSessions();

  if (state.sessions.length) await openSession(state.sessions[0].session_id);
  else await startNewChat();

  await pollStatus();
  setInterval(poll, POLL_MS);
  setInterval(pollStatus, STATUS_MS);
  setInterval(tickElapsed, 1000);
  promptEl.focus();
}

// pywebview injects the bridge asynchronously; calling the API before this
// event fires is the classic way to get "api is undefined" on startup.
if (window.pywebview && window.pywebview.api) boot();
else window.addEventListener("pywebviewready", boot);
