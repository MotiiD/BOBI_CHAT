/* BOBI chat UI.
 *
 * Talks to Python through window.pywebview.api. Every method there is async,
 * so everything here is too.
 *
 * Rendering rule: model output is inserted with textContent, never innerHTML.
 * The server hands us typed blocks precisely so the UI never has to parse or
 * trust markup.
 */

/* Which transport is this page on?
 *
 * Whoever served the page answers, in transport.js -- loaded just before this
 * file. Nothing here infers it, because both available inferences are wrong in
 * a real configuration and both failed silently when tried:
 *
 *   - `window.pywebview` does not exist yet inside the app. The bridge is
 *     injected AFTER page scripts run, with a wholesale assignment, and only
 *     then is `pywebviewready` fired. The test always missed, the HTTP shim
 *     installed itself in the desktop window, and boot died on the first null
 *     answer with a working bridge sitting unused beside it.
 *   - `location.protocol` is not file: in the app either. pywebview serves a
 *     local path from its own BottleServer, so the window runs on
 *     http://127.0.0.1:<random port>. That made the window look exactly like a
 *     browser tab: the profile picker appeared where it has no business being,
 *     and its Create button POSTed to a server with no such route.
 *
 * See transport.js for how the marker is served. */
const REMOTE = window.BOBI_REMOTE === true;

/* No native bridge will ever appear in a browser tab, so synthesize a
 * same-shaped api object that calls the same method names over HTTP. Nothing
 * below this block needs to know which transport it is running on. */
if (REMOTE) {
  const REMOTE_METHODS = [
    "get_sessions", "new_session", "load_session", "rename_session",
    "delete_session", "get_status", "send_prompt", "edit_prompt", "retry",
    "cancel", "poll_response", "list_profiles", "create_profile",
    "stage_attachment", "unstage_attachment", "get_features",
  ];

  const callRemote = (method) => async (...args) => {
    let response;
    try {
      response = await fetch(`/api/${method}`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          // Whose history this call acts on. The server refuses anything
          // else with 409 until a profile has been chosen.
          ...(profileId ? { "X-Profile-Id": profileId } : {}),
        },
        body: JSON.stringify(args),
      });
    } catch (e) {
      return null; // server unreachable -- same shape as a pywebview bridge hiccup
    }

    if (response.status === 409) {
      // The profile in this browser's storage is gone (deleted, or a fresh
      // history folder). Forget it and ask again rather than looping on 409.
      //
      // Only ask once. The poll loop keeps calling every 100ms with no
      // profile, so every one of those calls lands here too -- re-opening the
      // picker each time wiped the list to "Loading…" ten times a second.
      forgetProfile();
      // Reload once picked, same as switchProfile(): the transcript on screen
      // belongs to the profile that just vanished.
      if (!pickerOpen) openProfilePicker(() => location.reload());
      return null;
    }
    return response.ok ? response.json() : null;
  };

  const api = {};
  for (const name of REMOTE_METHODS) api[name] = callRemote(name);
  window.pywebview = { api };
}

/* The chosen profile, remembered per browser. Web mode only: the desktop
 * window has exactly one user and never asks. */
let profileId = null;
try {
  profileId = REMOTE ? localStorage.getItem("bobi-profile") : null;
} catch (e) {
  /* storage can be unavailable in a locked-down browser; the choice just
     will not persist across visits, which is not worth failing over */
}

const POLL_MS = 100;
const STATUS_MS = 3000;

const state = {
  sessions: [],
  currentSessionId: null,
  messages: [],
  // session_id -> { requestId, startedAt }. Per session, not one global slot:
  // a reply being worked on in one chat must not lock the composer -- or put
  // a "Thinking" bubble -- in whichever chat the user switches to next.
  pending: {},
  // Requests the user pressed Stop on; late Code updates for them are
  // ignored (see applyUpdate).
  stopped: new Set(),
  search: "",
  renaming: null,
  editing: null,       // request_id of the user turn open in the editor
  editDraft: "",       // its working text; see userEditor()
  stickToBottom: true,
  model: "",           // both mirror the server's advertised lists; see
  mode: "",            // syncPickers()
  // Files waiting to go with the next message, in the order they were added:
  // { key, id, name, size, status: "loading" | "ready" | "error", error }.
  attachments: [],
  // "chat" or "code". The sidebar lists only this kind's sessions; the open
  // session is always one of them.
  kind: "chat",
  workspace: "",       // the open Code session's folder, "" if none yet
  codeMode: false,     // get_features(): false in web mode
};

const $ = (id) => document.getElementById(id);

/* The request the open chat is waiting on, or null. */
function currentPending() {
  return (state.currentSessionId && state.pending[state.currentSessionId]) || null;
}

/* Forget whichever session was waiting on this request. Returns that
 * session's id, or null if nothing was. */
function clearPending(requestId) {
  for (const [sessionId, pending] of Object.entries(state.pending)) {
    if (pending.requestId === requestId) {
      delete state.pending[sessionId];
      return sessionId;
    }
  }
  return null;
}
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

/* ── Confirm dialog ─────────────────────────────────── */

/* Ask before something cannot be undone.
 *
 * This replaces window.confirm(), which was the wrong tool twice over: it
 * blocks the webview's script thread while it is open -- freezing the poll
 * loop, so a reply landing mid-question is not collected until the dialog is
 * dismissed -- and an embedded webview is free to suppress it entirely, in
 * which case confirm() returns false and the delete silently never happens.
 *
 * Resolves true only if the destructive button was pressed. Escape, Cancel and
 * a click on the backdrop all resolve false, because every way OUT of a dialog
 * like this has to mean "no". */
function askConfirm({ title, body, confirmLabel }) {
  const modal = $("confirm-modal");
  const ok = $("confirm-ok");
  const cancel = $("confirm-cancel");

  $("confirm-title").textContent = title;
  $("confirm-body").textContent = body;
  ok.textContent = confirmLabel;
  modal.classList.remove("hidden");

  const previous = document.activeElement;

  return new Promise((resolve) => {
    const close = (answer) => {
      modal.classList.add("hidden");
      document.removeEventListener("keydown", onKey, true);
      // Put focus back where it was, so the sidebar does not lose the row the
      // user was working on and keyboard navigation carries on from there.
      if (previous && previous.focus) previous.focus();
      resolve(answer);
    };

    // Assigned, not added: the dialog is opened once per deletion, and
    // stacking listeners would resolve a stale promise as many times as the
    // dialog had ever been shown.
    ok.onclick = () => close(true);
    cancel.onclick = () => close(false);
    modal.onclick = (event) => {
      if (event.target === modal) close(false);
    };

    // Capture phase, so Escape closes the dialog instead of reaching the
    // search field or the composer underneath it.
    const onKey = (event) => {
      if (event.key === "Escape") { event.preventDefault(); close(false); }
    };
    document.addEventListener("keydown", onKey, true);

    setTimeout(() => ok.focus(), 0);
  });
}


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

  const visible = state.sessions
    .filter((s) => (s.kind || "chat") === state.kind)
    .filter(matchesSearch);
  if (!visible.length) {
    const none = state.kind === "code" ? "No code sessions yet" : "No chats yet";
    list.append(el("div", "session-meta", state.search ? "No matches" : none));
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
  if (session.kind === "code" && session.workspace) parts.push(baseName(session.workspace));
  if (session.message_count) parts.push(`${session.message_count} msg`);
  if (state.pending[session.session_id]) parts.push("thinking…");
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
  remove.title = "Delete chat";
  remove.setAttribute("aria-label", `Delete ${session.title || "New Chat"}`);
  remove.addEventListener("click", async (event) => {
    event.stopPropagation();

    const name = session.title || "New Chat";
    const count = session.message_count || 0;
    const ok = await askConfirm({
      title: "Delete this chat?",
      // Naming the chat and counting what is in it is the difference between
      // a question someone can answer and a reflex they click through. The
      // count is the part that matters: the row shows a title, not how much
      // conversation is behind it.
      body:
        `"${name}" and its ${count} message${count === 1 ? "" : "s"} ` +
        `will be deleted from this device. This cannot be undone.`,
      confirmLabel: "Delete chat",
    });
    if (!ok) return;

    await window.pywebview.api.delete_session(session.session_id);
    // Nothing will ever be shown for a reply to a chat that no longer exists.
    delete state.pending[session.session_id];
    if (session.session_id === state.currentSessionId) {
      state.currentSessionId = null;
      state.messages = [];
      state.editing = null;
      state.workspace = "";
      showWorkspace();
      $("chat-title").textContent = "New Chat";
      updateMeter(null);
      setBusy(false);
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

function renderBlock(block, message, index) {
  const content = block.content !== undefined ? block.content : (block.text || "");

  switch (block.type) {
    case "tool":
      return renderToolStep(block, message, index);

    case "approval":
      return renderApproval(block, message);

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

    case "list":
      return renderList(block);

    case "table":
      return renderTable(block);

    case "code": {
      // A titled card: language on the left of the strip, copy on the right,
      // code below. The strip also stops the copy button from sitting on top
      // of the first line of code, which it did when it floated.
      const wrap = el("div", "code-wrap");
      const head = el("div", "code-head");
      head.append(el("span", "code-lang", block.language || "text"));
      head.append(copyButton(content));

      const pre = document.createElement("pre");
      pre.append(el("code", null, content));
      wrap.append(head, pre);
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

/* Items arrive flat, each carrying its own `level`. Rebuild the nesting with a
 * stack of open lists rather than trusting the server to send a tree: a flat
 * array cannot describe an impossible shape, so a level that jumps from 0 to 2
 * degrades to one extra nesting instead of throwing. */
function renderList(block) {
  const tag = block.ordered ? "ol" : "ul";
  const root = autoDir(el(tag, "md-list"));
  const stack = [root];

  for (const item of block.items || []) {
    const level = Math.min(Math.max(item.level || 0, 0), 2);

    while (stack.length > level + 1) stack.pop();
    while (stack.length < level + 1) {
      const parent = stack[stack.length - 1];
      const nested = el(tag, "md-list");
      // A nested list belongs inside the item above it; with no item above
      // (a reply that opens at level 1) it hangs off the list itself, which
      // is still valid enough to render.
      (parent.lastElementChild || parent).append(nested);
      stack.push(nested);
    }

    const li = document.createElement("li");
    stack[stack.length - 1].append(fillStyled(li, item, item.content || ""));
  }
  return root;
}

/* ── Code: tool steps and approval cards ─────────────────── */

/* Which tool steps the user opened. The chat is redrawn on every update while
 * tools run, and a fresh <details> starts closed -- so without this, an
 * opened step snapped shut a second later and its output could not be read. */
const openSteps = new Set();

function stepKey(block, message, index) {
  return `${(message && message.request_id) || ""}|${block.call_id || index}`;
}

/* One step the model took. A one-line summary, and -- when the tool said
 * anything -- its output folded away underneath. <details> does the folding,
 * so it opens with the keyboard and needs no script. A command that is still
 * running shows its output as it comes, with a button to stop it. */
function renderToolStep(block, message, index) {
  if (block.running) return renderRunningStep(block, message);

  const ok = block.ok !== false;
  const hasOutput = Boolean(block.output);
  const step = el(hasOutput ? "details" : "div", "tool-step" + (ok ? "" : " is-failed"));
  const head = el(hasOutput ? "summary" : "div", "tool-head");
  head.append(el("span", "tool-mark", ok ? "✓" : "✕"));
  head.append(el("span", "tool-name", block.name || "tool"));
  head.append(autoDir(el("span", "tool-summary", block.content || "")));
  step.append(head);
  if (hasOutput) {
    const pre = el("pre", "tool-output");
    pre.append(el("code", null, block.output));
    step.append(pre);
    const key = stepKey(block, message, index);
    step.open = openSteps.has(key);
    step.addEventListener("toggle", () => {
      if (step.open) openSteps.add(key);
      else openSteps.delete(key);
    });
  }
  return step;
}

function renderRunningStep(block, message) {
  const step = el("div", "tool-step is-running");
  const head = el("div", "tool-head");
  head.append(el("span", "tool-mark tool-spinner", ""));
  head.append(el("span", "tool-name", block.name || "tool"));
  head.append(autoDir(el("span", "tool-summary", block.content || "Running…")));

  if (window.pywebview.api.stop_command && message && message.request_id) {
    const stop = el("button", "btn-quiet tool-stop", "Stop");
    stop.type = "button";
    stop.title = "Stop this command now. What it printed goes to the model, which carries on.";
    stop.addEventListener("click", async () => {
      stop.disabled = true;
      stop.textContent = "Stopping…";
      const stopped = await window.pywebview.api.stop_command(message.request_id);
      if (!stopped) {
        stop.disabled = false;
        stop.textContent = "Stop";
      }
    });
    head.append(stop);
  }
  step.append(head);

  const pre = el("pre", "tool-output tool-live");
  pre.append(el("code", null, block.output || "(no output yet)"));
  step.append(pre);
  // The newest output is at the bottom; keep it in view.
  requestAnimationFrame(() => { pre.scrollTop = pre.scrollHeight; });
  return step;
}

/* A unified diff, one line per element, coloured by what the line does.
 * Each line is set with textContent: this is file content. */
function renderDiff(body) {
  const pre = el("pre", "approval-body approval-diff");
  for (const line of String(body || "").split("\n")) {
    let kind = "ctx";
    if (line.startsWith("+++") || line.startsWith("---")) kind = "file";
    else if (line.startsWith("@@")) kind = "hunk";
    else if (line.startsWith("+")) kind = "add";
    else if (line.startsWith("-")) kind = "del";
    pre.append(el("span", `diff-line diff-${kind}`, line || " "));
  }
  return pre;
}

/* Undecided cards in the open chat: the one waiting is always the newest
 * reply, and only while nothing is already on its way. */
function isOpenApproval(block, message) {
  if (block.decision || !message || message.status !== "needs_approval") return false;
  return state.messages[state.messages.length - 1] === message;
}

function renderApproval(block, message) {
  const open = isOpenApproval(block, message);
  const card = el("div", "approval");
  if (block.decision) card.classList.add(`is-${block.decision}`);
  else if (!open) card.classList.add("is-stale");

  const head = el("div", "approval-head");
  const tag = block.decision === "allow" ? "Allowed"
    : block.decision === "deny" ? "Denied"
    : open ? "Needs your approval" : "Not decided";
  head.append(el("span", "approval-tag", tag));
  head.append(autoDir(el("span", "approval-title", block.content || "")));
  card.append(head);

  if (block.kind === "command") {
    const pre = el("pre", "approval-body approval-command");
    pre.append(el("code", null, block.body || ""));
    card.append(pre);
  } else if (block.kind === "diff") {
    card.append(renderDiff(block.body));
  } else if (block.body) {
    card.append(el("div", "approval-note", block.body));
  }
  if (block.note) card.append(el("div", "approval-note", block.note));

  if (open && window.pywebview.api.approve) {
    const actions = el("div", "approval-actions");
    const deny = el("button", "btn-quiet", "Deny");
    deny.type = "button";
    const allow = el("button", "approval-allow", block.kind === "command" ? "Allow and run" : "Allow");
    allow.type = "button";
    const busy = Boolean(currentPending());
    deny.disabled = allow.disabled = busy;
    deny.addEventListener("click", () => decide(message, block, "deny", [deny, allow]));
    allow.addEventListener("click", () => decide(message, block, "allow", [deny, allow]));
    actions.append(deny, allow);
    card.append(actions);
  } else if (!block.decision && !open) {
    card.append(el("div", "approval-note", "A newer message replaced this request; nothing was changed."));
  }
  return card;
}

async function decide(message, block, decision, buttons) {
  if (currentPending() || block.decision) return;
  for (const button of buttons) button.disabled = true;

  const sent = await window.pywebview.api.approve(message.request_id, decision);
  if (!sent) {
    // Nothing was decided: the card is still waiting.
    for (const button of buttons) button.disabled = false;
    flashPlaceholder("That decision could not be sent. Try again.");
    return;
  }
  // The bridge stored the decision; mirror it so the card redraws decided.
  // The worker carries on with this same reply, and its updates replace it.
  block.decision = decision;
  message.status = "tool_calls";
  state.pending[sent.session_id] = { requestId: sent.request_id, startedAt: Date.now() };
  if (state.currentSessionId === sent.session_id) {
    setBusy(true);
    state.stickToBottom = true;
    renderMessages();
  }
  await refreshSessions();
}

/* True while the open chat's newest reply is a change waiting on the user. */
function waitingForDecision() {
  const last = state.messages[state.messages.length - 1];
  return Boolean(
    last && last.status === "needs_approval" &&
    (last.blocks || []).some((b) => b.type === "approval" && !b.decision)
  );
}

function updatePendingNote() {
  const note = $("pending-note");
  if (currentPending()) note.textContent = state.kind === "code" ? "working…" : "waiting for a reply…";
  else if (waitingForDecision()) note.textContent = "a change above is waiting for your Allow or Deny";
  else note.textContent = "";
}

function renderTable(block) {
  const table = el("table", "md-table");

  if (block.head && block.head.length) {
    const row = document.createElement("tr");
    for (const cell of block.head) {
      row.append(autoDir(fillStyled(el("th"), cell, cell.content || "")));
    }
    const head = el("thead");
    head.append(row);
    table.append(head);
  }

  const body = el("tbody");
  for (const cells of block.rows || []) {
    const row = document.createElement("tr");
    for (const cell of cells) {
      row.append(autoDir(fillStyled(el("td"), cell, cell.content || "")));
    }
    body.append(row);
  }
  table.append(body);

  // A wide table scrolls inside its own box; without this the whole message
  // column widens and the prose around it has to be scrolled sideways too.
  const wrap = el("div", "table-wrap");
  wrap.append(table);
  return wrap;
}

function copyButton(text) {
  const button = el("button", "copy-btn", "Copy");
  button.type = "button";
  button.addEventListener("click", async (event) => {
    event.stopPropagation();
    button.textContent = (await copyText(text)) ? "Copied" : "Select it";
    setTimeout(() => { button.textContent = "Copy"; }, 1400);
  });
  return button;
}

/* Put text on the clipboard. Resolves true if it got there.
 *
 * navigator.clipboard alone is not enough here, and relying on it is why Copy
 * used to do nothing at all. It only exists in a secure context -- web mode is
 * plain http:// to a LAN address, so there it is simply undefined -- and in the
 * desktop webview its promise can wait on a permission prompt that is never
 * shown, so neither "Copied" nor the error label ever appeared.
 *
 * execCommand("copy") is old, but it is synchronous, needs no permission
 * inside a click handler and works in both places, so it goes first. It must
 * run before any await: once the handler yields, the click no longer counts as
 * a user gesture and the browser refuses the copy. */
function copyText(text) {
  if (legacyCopy(text)) return Promise.resolve(true);
  if (!navigator.clipboard || !navigator.clipboard.writeText) {
    return Promise.resolve(false);
  }
  const gaveUp = new Promise((resolve) => setTimeout(() => resolve(false), 1500));
  const wrote = navigator.clipboard.writeText(text).then(() => true, () => false);
  return Promise.race([wrote, gaveUp]);
}

function legacyCopy(text) {
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  // On screen (execCommand ignores a hidden element) but invisible, and fixed
  // so selecting it cannot scroll the transcript.
  area.style.cssText =
    "position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;pointer-events:none;";
  const previous = document.activeElement;
  document.body.append(area);

  let ok = false;
  try {
    area.focus({ preventScroll: true });
    area.select();
    area.setSelectionRange(0, text.length);
    ok = document.execCommand("copy");
  } catch (e) {
    ok = false;
  }
  area.remove();
  if (previous && previous.focus) previous.focus({ preventScroll: true });
  return ok;
}

/* ── Messages ────────────────────────────────────────────── */

function renderMessages() {
  const container = $("messages");
  container.replaceChildren();

  if (!state.messages.length && !currentPending()) {
    container.append(emptyState());
    updatePendingNote();
    return;
  }

  for (const message of state.messages) {
    container.append(message.role === "user" ? userTurn(message) : botTurn(message));
  }
  if (currentPending()) container.append(thinkingTurn());
  updatePendingNote();

  scrollToBottom(true);
}

function emptyState() {
  const wrap = el("div", "empty");
  if (state.kind === "code") {
    wrap.append(el("div", "empty-mark", "</>"));
    wrap.append(el("h2", null, "What are we working on?"));
    if (state.workspace) {
      wrap.append(autoDir(el("p", null, `Working in ${state.workspace}`)));
    } else {
      wrap.append(el("p", null, "Code mode works in a folder on this computer."));
      const pick = el("button", "empty-folder");
      pick.type = "button";
      pick.append(folderIcon(), el("span", null, "Choose a folder to work in"));
      pick.addEventListener("click", () => openFolderMenu());
      wrap.append(pick);
    }
    return wrap;
  }
  wrap.append(el("div", "empty-mark", "✳"));
  wrap.append(el("h2", null, "How can I help?"));
  wrap.append(el("p", null, "Chats are saved locally and listed on the left."));
  return wrap;
}

function userTurn(message) {
  if (state.editing && state.editing === message.request_id) {
    return userEditor(message);
  }

  const turn = el("div", "turn turn-user");
  if (message.attachments && message.attachments.length) {
    const files = el("div", "turn-files");
    for (const file of message.attachments) files.append(fileChip(file));
    turn.append(files);
  }
  const bubble = autoDir(el("div", "bubble", message.text || ""));
  bubble.title = clockTime(message.timestamp);
  turn.append(bubble);

  // No request_id means no way to tell the server which turn is being
  // replaced, so there is nothing to edit -- that is a turn from a history
  // file written before this feature existed. While a reply is in flight the
  // control is left out too: editing would rewind a conversation the server is
  // still adding to.
  if (message.request_id && !currentPending()) {
    const foot = el("div", "turn-foot turn-foot-user");
    const edit = el("button", "act-btn", "Edit");
    edit.type = "button";
    edit.title = "Edit this message and ask again";
    edit.addEventListener("click", () => beginEdit(message));
    foot.append(edit);
    turn.append(foot);
  }
  return turn;
}

/* The same turn, open for rewriting.
 *
 * The draft lives in state, not only in the textarea, because renderMessages()
 * rebuilds the whole transcript -- a reply arriving for this session while
 * someone is mid-sentence would otherwise throw their typing away. */
function userEditor(message) {
  const turn = el("div", "turn turn-user turn-editing");
  const box = el("div", "edit-box");

  const area = autoDir(el("textarea", "edit-area"));
  area.value = state.editDraft;
  area.addEventListener("input", () => { state.editDraft = area.value; });

  const actions = el("div", "edit-actions");
  const later = state.messages.length - messageIndex(message.request_id) - 1;
  actions.append(
    el(
      "div",
      "edit-warn",
      later > 0
        ? `Sending this removes the ${later} message${later === 1 ? "" : "s"} below it.`
        : "The answer to this message will be replaced."
    )
  );

  const cancel = el("button", "act-btn", "Cancel");
  cancel.type = "button";
  cancel.addEventListener("click", cancelEdit);

  const save = el("button", "edit-save", "Save & resend");
  save.type = "button";
  save.addEventListener("click", () => saveEdit(message.request_id));

  actions.append(cancel, save);

  area.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { event.preventDefault(); cancelEdit(); }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      saveEdit(message.request_id);
    }
  });

  box.append(area, actions);
  turn.append(box);

  // After the node is in the document, or focus() lands on nothing. The
  // caret goes to the END rather than selecting the whole message: an edit is
  // usually a change to part of a question, and a select-all means the first
  // keystroke silently destroys the rest of it.
  setTimeout(() => {
    area.focus();
    area.setSelectionRange(area.value.length, area.value.length);
    area.style.height = Math.min(area.scrollHeight + 2, 240) + "px";
  }, 0);
  return turn;
}

function messageIndex(requestId) {
  return state.messages.findIndex(
    (m) => m.role === "user" && m.request_id === requestId
  );
}

function beginEdit(message) {
  if (currentPending()) return;
  state.editing = message.request_id;
  state.editDraft = message.text || "";
  renderMessages();
}

function cancelEdit() {
  state.editing = null;
  state.editDraft = "";
  renderMessages();
  promptEl.focus();
}

/* Send the rewritten question, and drop everything the old one led to.
 *
 * The transcript is reloaded from the bridge rather than spliced here. The app
 * and the server both unwind to this turn, and reading back what was actually
 * stored is the only way the screen is guaranteed to agree with the file --
 * patching it by hand is how the two drift apart. */
async function saveEdit(requestId) {
  if (currentPending()) return;

  const text = state.editDraft.trim();
  const index = messageIndex(requestId);
  const before = index >= 0 ? (state.messages[index].text || "").trim() : "";

  state.editing = null;
  state.editDraft = "";

  // Nothing typed, or nothing changed: close the editor and leave the
  // conversation alone. Resending identical words would still throw away
  // every message under it, which is a lot to lose to a stray click on Save.
  if (!text || text === before) {
    renderMessages();
    return;
  }

  const sessionId = state.currentSessionId;
  setBusy(true);
  const sent = await window.pywebview.api.edit_prompt(
    requestId, text, state.model, state.mode
  );
  if (!sent) {
    // The bridge refused it and nothing was changed on disk. Put the
    // transcript back on screen as it was.
    if (state.currentSessionId === sessionId) {
      setBusy(false);
      renderMessages();
    }
    return;
  }

  state.pending[sent.session_id] = { requestId: sent.request_id, startedAt: Date.now() };

  // The user may have opened another chat while the bridge was answering.
  // That chat is what is on screen now; reloading this one would replace it.
  if (state.currentSessionId !== sent.session_id) {
    await refreshSessions();
    return;
  }

  const session = await window.pywebview.api.load_session(sent.session_id);
  state.messages = session ? session.messages : [];
  $("chat-title").textContent = sent.title;
  state.stickToBottom = true;
  renderMessages();
  updateMeter(lastUsage());
  await refreshSessions();
}

function botTurn(message) {
  const turn = el("div", "turn turn-bot");
  const blocks = el("div", "blocks");
  const list = message.blocks && message.blocks.length
    ? message.blocks
    : [{ type: "text", content: message.text || "" }];
  list.forEach((block, index) => blocks.append(renderBlock(block, message, index)));
  turn.append(blocks);

  const foot = el("div", "turn-foot");
  const stamp = clockTime(message.timestamp);
  if (stamp) foot.append(el("span", null, stamp));

  if (message.status === "error" || message.status === "cancelled") {
    foot.classList.add("always");
    const retry = el("button", "act-btn retry-btn", "Try again");
    retry.type = "button";
    retry.addEventListener("click", () => retryTurn(message.request_id));
    foot.append(retry);
  } else {
    foot.append(copyPlainButton(list.map(blockToText).join("\n\n")));
  }

  turn.append(foot);
  return turn;
}

/* What "Copy" puts on the clipboard for one block.
 *
 * The block's own `content` is a flat string -- fine for search, useless for a
 * list or a table, where pasting "a b c" loses the shape the reader saw. So
 * structured blocks are rebuilt here in the plain-text form of themselves. */
function blockToText(block) {
  switch (block.type) {
    case "list":
      return (block.items || [])
        .map((item, i) => {
          const pad = "  ".repeat(Math.min(item.level || 0, 2));
          const marker = block.ordered ? `${i + 1}.` : "-";
          return `${pad}${marker} ${item.content || ""}`;
        })
        .join("\n");

    case "table": {
      const cells = (row) => row.map((c) => c.content || "").join(" | ");
      const lines = [];
      if (block.head && block.head.length) lines.push(cells(block.head));
      for (const row of block.rows || []) lines.push(cells(row));
      return lines.join("\n");
    }

    case "approval":
      return [block.content || "", block.body || ""].filter(Boolean).join("\n");

    default:
      return block.content !== undefined ? block.content : block.text || "";
  }
}

function copyPlainButton(text) {
  const button = el("button", "act-btn", "Copy");
  button.type = "button";
  button.addEventListener("click", async () => {
    button.textContent = (await copyText(text)) ? "Copied" : "Blocked";
    setTimeout(() => { button.textContent = "Copy"; }, 1400);
  });
  return button;
}

function thinkingTurn() {
  const turn = el("div", "turn turn-bot");
  const row = el("div", "thinking");

  const pips = el("span", "pips");
  pips.append(el("span", "pip"), el("span", "pip"), el("span", "pip"));
  row.append(pips, el("span", "shimmer", state.kind === "code" ? "Working" : "Thinking"),
             el("span", "elapsed", ""));

  turn.append(row);
  turn.dataset.thinking = "1";
  return turn;
}

function tickElapsed() {
  const pending = currentPending();
  if (!pending) return;
  const node = document.querySelector('[data-thinking="1"] .elapsed');
  if (!node) return;
  const seconds = Math.floor((Date.now() - pending.startedAt) / 1000);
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
  // The session decides the mode, not the other way round: opening a Code
  // session (from a search, or at boot) switches the window to Code.
  showKind(session.kind || "chat");
  state.workspace = session.workspace || "";
  showWorkspace();
  // An editor open on the session being left would reopen on whichever turn
  // in the new one happens to share its request_id -- nothing does, so it
  // would simply never close.
  state.editing = null;
  state.editDraft = "";
  state.stickToBottom = true;
  $("chat-title").textContent = session.title || "New Chat";
  // The composer follows the chat on screen: locked only if THIS chat is
  // still waiting on a reply, whatever the others are doing.
  setBusy(Boolean(currentPending()));
  renderMessages();
  scrollToBottom(false);
  updateMeter(lastUsage());
  renderSessions();
}

async function startNewChat() {
  const session = await window.pywebview.api.new_session(state.kind);
  if (!session) {
    // Reading session_id off a null answer is what used to take boot() down
    // with it, and a dead boot is invisible: no poll loop, no status, no
    // error -- just a window that never finishes connecting.
    bridgeFailed(new Error("new_session returned nothing"));
    return;
  }
  state.currentSessionId = session.session_id;
  state.messages = [];
  state.editing = null;
  state.editDraft = "";
  showKind(session.kind || "chat");
  state.workspace = session.workspace || "";
  showWorkspace();
  $("chat-title").textContent = session.title;
  setBusy(false);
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
  // The prompt field stays locked while busy -- one request in flight at a
  // time -- but the button itself stays enabled and turns into Stop, rather
  // than being disabled the way it was before Stop existed.
  promptEl.disabled = busy;
  const send = $("send");
  send.textContent = busy ? "■" : "↑";
  send.classList.toggle("is-stop", busy);
  send.title = busy ? "Stop waiting for a reply" : "Send (Enter) · Shift+Enter for a new line";
  send.setAttribute("aria-label", busy ? "Stop" : "Send");
  updatePendingNote();
  if (!busy) promptEl.focus();
}

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();

  if (currentPending()) {
    await stopPending();
    return;
  }

  const text = promptEl.value.trim();
  if (state.attachments.some((a) => a.status === "loading")) {
    flashPlaceholder("Wait a moment — files are still being read…");
    return;
  }
  const ready = state.attachments.filter((a) => a.status === "ready");
  if (!text) {
    if (ready.length) flashPlaceholder("Add a message to go with the files…");
    return;
  }
  // The open session was deleted: start one of the kind on screen, rather
  // than let the bridge fall back to a Chat.
  if (!state.currentSessionId) await startNewChat();
  if (state.kind === "code" && !state.workspace) {
    flashPlaceholder("Choose a folder to work in first…");
    openFolderMenu();
    return;
  }

  // An editor left open belongs to a conversation that is about to grow past
  // it. Close it rather than leaving a rewrite pointing at a turn that is no
  // longer the last thing said.
  state.editing = null;
  state.editDraft = "";

  promptEl.value = "";
  autoGrow();
  setBusy(true);

  const asked = state.currentSessionId;
  const sent = await window.pywebview.api.send_prompt(
    text, state.model, state.mode, "", ready.map((a) => a.id)
  );
  if (!sent) {
    // Nothing went out: give the words back rather than losing them.
    promptEl.value = text;
    autoGrow();
    if (state.currentSessionId === asked) setBusy(false);
    return;
  }

  // Gone with the message. A refusal still on screen goes too: it was about
  // a file this message was never going to carry.
  state.attachments = [];
  renderAttachments();
  state.pending[sent.session_id] = { requestId: sent.request_id, startedAt: Date.now() };

  // Another chat was opened while the bridge was answering. The question is
  // saved in its own chat and shows up there; this one must not grow it.
  if (state.currentSessionId !== asked) {
    await refreshSessions();
    return;
  }

  state.currentSessionId = sent.session_id;
  state.messages.push({ role: "user", text, request_id: sent.request_id,
                        attachments: sent.attachments || [],
                        timestamp: new Date().toISOString() });
  $("chat-title").textContent = sent.title;
  state.stickToBottom = true;
  renderMessages();
  await refreshSessions();
});

/* Stop only tells THIS app to give up waiting -- the server has no idea and
 * keeps working the request to completion in the background. cancel()
 * records a "cancelled" turn immediately so that if the server's real answer
 * shows up later, poll_response() sees this request as already answered and
 * quietly discards it instead of surprising the user with a stale reply. */
async function stopPending() {
  const pending = currentPending();
  if (!pending) return;
  const requestId = pending.requestId;
  // A Code batch can have an update queued from just before this Stop; it
  // must not mark the chat busy again when the next poll brings it.
  state.stopped.add(requestId);
  delete state.pending[state.currentSessionId];
  setBusy(false);
  // The thinking bubble lives in the DOM from the last renderMessages() call
  // while this chat was pending -- clearing the entry above does not, by
  // itself, remove it. This has to run unconditionally, not only when the
  // "Stopped." message below also gets appended, or the bubble is left
  // on screen forever whenever cancel() returns nothing (session already
  // answered/deleted) or the user has since switched sessions.
  state.stickToBottom = true;
  renderMessages();

  const message = await window.pywebview.api.cancel(requestId);
  if (message && message.session_id === state.currentSessionId) {
    // Stopping a Code turn mid-tools changes the reply already on screen.
    upsertMessage(message);
    renderMessages();
  }
  await refreshSessions();
}

async function retryTurn(requestId) {
  if (currentPending()) return;
  const asked = state.currentSessionId;
  setBusy(true);
  const sent = await window.pywebview.api.retry(requestId);
  if (!sent) {
    if (state.currentSessionId === asked) setBusy(false);
    return;
  }

  state.pending[sent.session_id] = { requestId: sent.request_id, startedAt: Date.now() };
  if (state.currentSessionId !== sent.session_id) {
    await refreshSessions();
    return;
  }

  // The failed exchange was dropped server-side; reload so the transcript
  // matches what is actually stored rather than patching it by hand.
  const session = await window.pywebview.api.load_session(sent.session_id);
  state.messages = session ? session.messages : [];
  state.stickToBottom = true;
  renderMessages();
  await refreshSessions();
}

/* ── Chat / Code ─────────────────────────────────────────── */

/* Two kinds of session, one window. Code mode is the desktop window's alone:
 * its sessions work in a folder on this computer, so a browser on the network
 * never sees the switch (get_features() says code_mode: false there, and the
 * server refuses the folder calls whatever the page does). */

const PLACEHOLDERS = {
  chat: "Send a message…",
  code: "Ask BOBI to work on your code…",
};

function baseName(path) {
  const parts = String(path || "").split(/[\\/]+/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : String(path || "");
}

function folderIcon() {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("class", "bar-icon");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", "M1.5 4.5v8h13v-6.5h-6.5l-1.5-1.5z");
  svg.append(path);
  return svg;
}

/* Paint the window for one kind. Does not open or create a session. */
function showKind(kind) {
  state.kind = kind === "code" && state.codeMode ? "code" : "chat";
  const code = state.kind === "code";

  const sw = $("kind-switch");
  sw.dataset.kind = state.kind;
  for (const button of sw.querySelectorAll("button[data-kind]")) {
    button.setAttribute("aria-selected", String(button.dataset.kind === state.kind));
  }
  $("folder-btn").classList.toggle("hidden", !code);
  // Code turns answer with the server's own prompt for code; the mode
  // picker is a Chat thing.
  $("mode-wrap").classList.toggle("hidden", code);
  $("new-chat").title = code ? "New code session (Ctrl+N)" : "New chat (Ctrl+N)";
  promptEl.placeholder = PLACEHOLDERS[state.kind];
  if (!code) closeFolderMenu();
}

function showWorkspace() {
  const button = $("folder-btn");
  $("folder-label").textContent = state.workspace ? baseName(state.workspace) : "Choose folder";
  button.title = state.workspace || "Choose the folder this session works in";
  button.classList.toggle("is-empty", !state.workspace);
}

/* The user flipped the switch: open that kind's newest session, or start
 * one. Switching never deletes or changes anything. */
async function setKind(kind) {
  if (!state.codeMode || kind === state.kind) return;
  showKind(kind);
  state.search = "";
  $("search").value = "";
  const newest = state.sessions.find((s) => (s.kind || "chat") === kind);
  if (newest) await openSession(newest.session_id);
  else await startNewChat();
}

for (const button of document.querySelectorAll("#kind-switch button[data-kind]")) {
  button.addEventListener("click", () => setKind(button.dataset.kind));
}

/* ── The folder menu ── */

function folderMenuOpen() {
  return !$("folder-menu").classList.contains("hidden");
}

function closeFolderMenu() {
  $("folder-menu").classList.add("hidden");
  $("folder-btn").setAttribute("aria-expanded", "false");
}

function folderItem(label, detail, onPick, current) {
  const item = el("button", "folder-item" + (current ? " is-current" : ""));
  item.type = "button";
  item.setAttribute("role", "menuitem");
  item.append(autoDir(el("span", null, label)));
  if (detail) item.append(autoDir(el("span", "folder-item-path", detail)));
  item.addEventListener("click", onPick);
  return item;
}

async function useFolder(result) {
  const menu = $("folder-menu");
  if (!result) return;                       // the dialog was cancelled
  if (result.error) {
    menu.querySelectorAll(".folder-error").forEach((n) => n.remove());
    menu.prepend(el("div", "folder-error", result.error));
    menu.classList.remove("hidden");
    return;
  }
  closeFolderMenu();
  state.workspace = result.workspace;
  showWorkspace();
  if (!state.messages.length) renderMessages();
  await refreshSessions();
  promptEl.focus();
}

async function openFolderMenu() {
  if (state.kind !== "code") return;
  const menu = $("folder-menu");
  menu.replaceChildren();

  const recent = (await window.pywebview.api.get_recent_folders()) || [];
  if (recent.length) {
    menu.append(el("div", "folder-menu-head", "Recent folders"));
    for (const folder of recent) {
      const current = folder.path === state.workspace;
      menu.append(folderItem(folder.name, folder.path, async () => {
        await useFolder(await window.pywebview.api.set_workspace(folder.path));
      }, current));
    }
    menu.append(el("div", "folder-menu-sep"));
  }
  menu.append(folderItem("Choose a folder…", null, async () => {
    closeFolderMenu();
    await useFolder(await window.pywebview.api.choose_folder());
  }));

  menu.classList.remove("hidden");
  $("folder-btn").setAttribute("aria-expanded", "true");
  const first = menu.querySelector(".folder-item");
  if (first) first.focus();
}

$("folder-btn").addEventListener("click", (event) => {
  event.stopPropagation();
  if (folderMenuOpen()) closeFolderMenu();
  else openFolderMenu();
});

document.addEventListener("click", (event) => {
  if (folderMenuOpen() && !event.target.closest(".folder-wrap")) closeFolderMenu();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && folderMenuOpen()) {
    closeFolderMenu();
    $("folder-btn").focus();
  }
});

/* ── Attachments ─────────────────────────────────────────── */

/* Text and code files go with the next message. The page reads each file and
 * hands its bytes to Python as base64; Python decides whether it is text and
 * keeps it until Send (Api.stage_attachment). Only names and sizes ever come
 * back -- the transcript never carries file contents. */

const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;   // api.MAX_ATTACHMENT_BYTES
const MAX_ATTACHMENTS = 10;                       // api.MAX_ATTACHMENTS
let attachKey = 0;

function formatSize(size) {
  if (size >= 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  if (size >= 1024) return `${Math.round(size / 1024)} KB`;
  return `${size} bytes`;
}

function badgeFor(name) {
  const dot = name.lastIndexOf(".");
  const ext = dot > 0 ? name.slice(dot + 1) : "";
  return ext && ext.length <= 4 ? ext : "file";
}

/* One file as a card. `onRemove` adds the ✕; without it, it is the
 * read-only copy shown above a sent message. */
function fileChip(file, onRemove) {
  const chip = el("div", "attach-chip");
  if (file.status === "loading") chip.classList.add("is-loading");
  if (file.status === "error") chip.classList.add("is-error");

  chip.append(el("span", "attach-badge", file.status === "error" ? "!" : badgeFor(file.name)));
  const text = el("span", "attach-text");
  text.append(autoDir(el("span", "attach-name", file.name)));
  const meta = file.status === "error"
    ? file.error
    : file.status === "loading" ? "reading…" : formatSize(file.size || 0);
  text.append(el("span", "attach-meta", meta));
  chip.append(text);
  chip.title = file.status === "error" ? file.error : file.name;

  if (onRemove) {
    const remove = el("button", "attach-remove", "✕");
    remove.type = "button";
    remove.title = file.status === "error" ? "Dismiss" : "Remove";
    remove.setAttribute("aria-label", `Remove ${file.name}`);
    remove.addEventListener("click", onRemove);
    chip.append(remove);
  }
  return chip;
}

function renderAttachments() {
  const list = $("attach-list");
  list.replaceChildren();
  for (const file of state.attachments) {
    list.append(fileChip(file, () => removeAttachment(file.key)));
  }
  list.classList.toggle("hidden", !state.attachments.length);
}

function removeAttachment(key) {
  const file = state.attachments.find((a) => a.key === key);
  if (!file) return;
  state.attachments = state.attachments.filter((a) => a.key !== key);
  if (file.id) window.pywebview.api.unstage_attachment(file.id);
  renderAttachments();
  promptEl.focus();
}

function readAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

async function attachOne(file) {
  const entry = { key: ++attachKey, id: null, name: file.name, size: file.size, status: "loading" };
  const waiting = state.attachments.filter((a) => a.status !== "error").length;

  // Refused here when the answer is already known, so a 50 MB video is never
  // read into memory just to be turned away.
  if (waiting >= MAX_ATTACHMENTS) {
    Object.assign(entry, { status: "error", error: `Up to ${MAX_ATTACHMENTS} files per message.` });
  } else if (file.size > MAX_ATTACHMENT_BYTES) {
    Object.assign(entry, {
      status: "error",
      error: `Too large (${formatSize(file.size)}) — files can be up to ${formatSize(MAX_ATTACHMENT_BYTES)}.`,
    });
  }
  state.attachments.push(entry);
  renderAttachments();
  if (entry.status === "error") return;

  let result = null;
  try {
    result = await window.pywebview.api.stage_attachment(file.name, await readAsBase64(file));
  } catch (e) {
    result = null;
  }

  // Removed while it was being read: let go of the staged copy too.
  if (!state.attachments.includes(entry)) {
    if (result && result.id) window.pywebview.api.unstage_attachment(result.id);
    return;
  }
  if (result && result.id) {
    Object.assign(entry, { id: result.id, name: result.name, size: result.size, status: "ready" });
  } else {
    // The message names the file for anyone reading it alone; the chip
    // already shows the name right above it.
    let error = (result && result.error) || "This file could not be attached.";
    if (error.startsWith(entry.name + " ")) {
      error = error.slice(entry.name.length + 1);
      error = error.charAt(0).toUpperCase() + error.slice(1);
    }
    Object.assign(entry, { status: "error", error });
  }
  renderAttachments();
}

function attachFiles(files) {
  for (const file of Array.from(files || [])) attachOne(file);
  promptEl.focus();
}

/* A hint in the empty field for a moment, rather than a dialog. */
let placeholderTimer = null;
function flashPlaceholder(message) {
  promptEl.placeholder = message;
  promptEl.focus();
  clearTimeout(placeholderTimer);
  placeholderTimer = setTimeout(() => { promptEl.placeholder = PLACEHOLDERS[state.kind]; }, 3000);
}

$("attach-btn").addEventListener("click", () => $("file-input").click());
$("file-input").addEventListener("change", (event) => {
  attachFiles(event.target.files);
  // Cleared so picking the same file again still fires "change".
  event.target.value = "";
});

/* Drag and drop onto the chat column. dragenter/dragleave fire for every
 * child crossed, so a counter -- not the last event -- says whether the
 * pointer is still over the column. */
const chatEl = $("chat");
let dragDepth = 0;
const carriesFiles = (event) =>
  Array.from((event.dataTransfer && event.dataTransfer.types) || []).includes("Files");

chatEl.addEventListener("dragenter", (event) => {
  if (!carriesFiles(event)) return;
  event.preventDefault();
  dragDepth += 1;
  $("drop-overlay").classList.remove("hidden");
});
chatEl.addEventListener("dragover", (event) => {
  if (!carriesFiles(event)) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = "copy";
});
chatEl.addEventListener("dragleave", (event) => {
  if (!carriesFiles(event)) return;
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) $("drop-overlay").classList.add("hidden");
});
chatEl.addEventListener("drop", (event) => {
  if (!carriesFiles(event)) return;
  event.preventDefault();
  dragDepth = 0;
  $("drop-overlay").classList.add("hidden");
  attachFiles(event.dataTransfer.files);
});

/* A file dropped anywhere else would make the window navigate to it, which in
 * the desktop app replaces BOBI with the file's contents and no way back. */
for (const type of ["dragover", "drop"]) {
  document.addEventListener(type, (event) => {
    if (carriesFiles(event)) event.preventDefault();
  });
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
    if (response.update) {
      if (applyUpdate(response)) changed = true;
      continue;
    }
    const waited = clearPending(response.request_id);
    // Timed-out requests come back with no session_id, so fall back to the
    // session that was waiting on them.
    const sessionId = response.session_id || waited;
    if (response.pending_request_id && sessionId) {
      // The model asked for tools: they run in the app now, and the chat
      // stays busy until the model has answered them.
      state.pending[sessionId] = { requestId: response.pending_request_id, startedAt: Date.now() };
    }
    if (waited && waited === state.currentSessionId) {
      setBusy(Boolean(currentPending()));
      // The thinking bubble has to come off even if nothing else below
      // changes the transcript.
      changed = true;
    }
    // A reply can arrive for a session the user has since navigated away
    // from. It is already saved to history; just do not splice it in here.
    if (!sessionId || sessionId !== state.currentSessionId) continue;

    upsertMessage({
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

/* Put a bot message in the open chat: in place of the one with the same
 * request_id (a Code reply whose tools have moved on), or at the end. */
function upsertMessage(message) {
  const at = state.messages.findIndex(
    (m) => m.role === "bot" && m.request_id === message.request_id
  );
  if (at >= 0) state.messages[at] = message;
  else state.messages.push(message);
}

/* A Code reply the tool worker changed: a step finished, a card opened, or
 * the results went back to the server. Returns true if the open chat
 * needs redrawing. */
function applyUpdate(update) {
  if (state.stopped.has(update.request_id)) return false;
  const sessionId = update.session_id;
  const pending = state.pending[sessionId];
  // Only the request this chat is waiting on (or nothing) may be replaced:
  // anything else is a newer turn the update must not touch.
  const ours = !pending || pending.requestId === update.request_id;
  if (ours) {
    if (update.pending_request_id) {
      state.pending[sessionId] = {
        requestId: update.pending_request_id,
        startedAt: pending ? pending.startedAt : Date.now(),
      };
    } else {
      delete state.pending[sessionId];
    }
  }
  if (sessionId !== state.currentSessionId) return false;
  upsertMessage(update.message);
  setBusy(Boolean(currentPending()));
  return true;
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

  // A remembered choice the server no longer offers -- the server refreshes
  // its model list from the provider at startup -- falls back to the
  // server's default rather than silently selecting nothing.
  const chosen = values.includes(remembered)
    ? remembered
    : values.includes(fallback) ? fallback : values[0];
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

/* ── Profiles (web mode only) ────────────────────────────── */

/* Who is using this browser. The desktop window skips all of this: it has one
 * user by definition. A browser on the LAN does not, so the first thing a new
 * visitor sees is this picker, and every call afterwards carries the id it
 * returns. Each profile is a separate history on the server -- see
 * app/profiles.py. */

function rememberProfile(id, name) {
  profileId = id;
  try {
    localStorage.setItem("bobi-profile", id);
    if (name) localStorage.setItem("bobi-profile-name", name);
  } catch (e) { /* see the read at the top of this file */ }
  showProfileName(name);
}

function forgetProfile() {
  profileId = null;
  try {
    localStorage.removeItem("bobi-profile");
    localStorage.removeItem("bobi-profile-name");
  } catch (e) { /* see above */ }
}

function showProfileName(name) {
  if (!REMOTE) return;            // the window has one user and no profiles
  let stored = name;
  if (!stored) {
    try {
      stored = localStorage.getItem("bobi-profile-name");
    } catch (e) { /* see above */ }
  }
  $("profile-row").classList.remove("hidden");
  $("profile-name").textContent = stored || "profile";
}

/* Resolve to the chosen profile id, showing the picker for as long as it
 * takes. Boot waits on this: with no profile there is nothing to load, and
 * every API call would come back 409 anyway. */
function chooseProfile() {
  return new Promise((resolve) => {
    openProfilePicker(resolve);
  });
}

/* True while the modal is showing. Guards against re-entry from the 409
 * handler above: with no profile chosen, every poll tick is a 409. */
let pickerOpen = false;

async function openProfilePicker(onPicked) {
  const modal = $("profile-modal");
  const list = $("profile-list");
  pickerOpen = true;
  modal.classList.remove("hidden");
  list.replaceChildren(el("div", "profile-empty", "Loading…"));

  const profiles = (await window.pywebview.api.list_profiles()) || [];
  list.replaceChildren();

  if (!profiles.length) {
    list.append(el("div", "profile-empty", "No profiles yet — create the first one."));
  }

  for (const profile of profiles) {
    const row = el("button", "profile-row-btn");
    row.type = "button";
    row.append(autoDir(el("span", "profile-row-name", profile.name)));
    const count = profile.session_count;
    row.append(el("span", "profile-row-meta",
                  count ? `${count} chat${count === 1 ? "" : "s"}` : "empty"));
    row.addEventListener("click", () => {
      rememberProfile(profile.id, profile.name);
      closeProfilePicker(onPicked);
    });
    list.append(row);
  }

  const input = $("profile-new");
  input.value = "";

  const create = async () => {
    const name = input.value.trim();
    if (!name) { input.focus(); return; }
    const created = await window.pywebview.api.create_profile(name);
    if (!created) return;
    rememberProfile(created.id, created.name);
    closeProfilePicker(onPicked);
  };

  // Replaced rather than added to: the picker can be opened more than once
  // per page (switching profiles, or a 409), and stacking listeners would
  // create the profile once per time it had ever been opened.
  $("profile-create").onclick = create;
  input.onkeydown = (event) => {
    if (event.key === "Enter") { event.preventDefault(); create(); }
  };

  setTimeout(() => input.focus(), 0);
}

function closeProfilePicker(onPicked) {
  pickerOpen = false;
  $("profile-modal").classList.add("hidden");
  if (onPicked) onPicked(profileId);
}

/* Switching profiles reloads the page rather than surgically resetting the
 * transcript, pickers, pending request and meter by hand. It is one line
 * instead of five things to keep in step, and it is what the user expects
 * from "log in as someone else". */
async function switchProfile() {
  forgetProfile();
  await chooseProfile();
  location.reload();
}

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
  if (meta && state.codeMode && (event.key === "1" || event.key === "2")) {
    event.preventDefault();
    setKind(event.key === "1" ? "chat" : "code");
  }
});

/* ── Boot ────────────────────────────────────────────────── */

async function boot() {
  initTheme();

  // Before anything is loaded, settle whose history we are loading. Without a
  // profile every call comes back 409, so there is nothing to start.
  if (REMOTE) {
    if (!profileId) await chooseProfile();
    else showProfileName();
    $("profile-switch").addEventListener("click", switchProfile);
  }

  // The poll loops start FIRST. They used to start last, after the session
  // load below -- so anything that threw on the way (a bridge that answers
  // null, a corrupt history file) took the loops down with it, and the window
  // sat there with a dead status line and no explanation.
  setInterval(poll, POLL_MS);
  setInterval(pollStatus, STATUS_MS);
  setInterval(tickElapsed, 1000);

  try {
    const features = await window.pywebview.api.get_features();
    state.codeMode = Boolean(features && features.code_mode);
    $("kind-switch").classList.toggle("hidden", !state.codeMode);

    await refreshSessions();
    // The newest session of either kind; opening it picks the mode.
    if (state.sessions.length) await openSession(state.sessions[0].session_id);
    else await startNewChat();
  } catch (e) {
    bridgeFailed(e);
  }

  await pollStatus();
  promptEl.focus();
}

/* The UI cannot talk to Python at all. Say so in the status line: its initial
 * "connecting…" is a lie once we have tried and failed, and a frozen label is
 * the least debuggable thing this window can show. */
function bridgeFailed(error) {
  $("status-dot").className = "dot dot-offline";
  $("status-text").textContent = REMOTE ? "no connection to BOBI" : "app bridge failed";
  console.error("BOBI: bridge unavailable", error);
}

/* Inside the app the bridge is injected asynchronously and announced with
 * `pywebviewready`; calling the API before that fires is the classic way to
 * get "api is undefined" on startup. In a browser tab the shim at the top of
 * this file is already in place and there is nothing to wait for. */
let booted = false;
function bootOnce() {
  if (booted) return;
  booted = true;
  boot();
}

if (window.pywebview && window.pywebview.api) {
  bootOnce();
} else {
  window.addEventListener("pywebviewready", bootOnce);

  // Belt and braces. If pywebviewready fired before this script was parsed,
  // the listener above would wait for an event that has already come and
  // gone, and the window would hang on "connecting…" forever -- which is
  // exactly the failure this whole block exists to make impossible.
  const waited = setInterval(() => {
    if (window.pywebview && window.pywebview.api) {
      clearInterval(waited);
      bootOnce();
    }
  }, 100);

  setTimeout(() => {
    clearInterval(waited);
    if (!booted) bridgeFailed(new Error("no bridge after 10s"));
  }, 10000);
}
