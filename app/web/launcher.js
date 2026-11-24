/* The launcher window. Talks to launcher.LauncherApi in app/launcher.py.
 *
 * Desktop only: it is never served with a bridge over the network, so there
 * is no HTTP shim here. Text goes in with textContent, as everywhere else. */

const $ = (id) => document.getElementById(id);
const STATE_MS = 1500;

let skipServer = false;   // set after "start the LLM server" has failed once
let busy = false;

/* ── Theme: shared with the chat window ─────────────────────── */

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem("bobi-theme", theme); } catch (e) { /* no storage */ }
}

function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem("bobi-theme"); } catch (e) { /* no storage */ }
  applyTheme(saved || "dark");
}

$("theme-toggle").addEventListener("click", () => {
  applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
});

/* ── State ──────────────────────────────────────────────────── */

const LLM_LABELS = {
  running: ["dot dot-online", "LLM server: running"],
  starting: ["dot dot-stub", "LLM server: starting…"],
};

function showLlm(state) {
  let [dot, text] = LLM_LABELS[state.llm_server] || [
    "dot dot-offline",
    state.server_here === false
      ? "LLM server: not installed here — waiting for the one on your network"
      : state.auto_start
        ? "LLM server: not running — Start will launch it"
        : "LLM server: not running",
  ];
  $("llm-dot").className = dot;
  $("llm-text").textContent = text;
}

function showWebAddress(web) {
  const where = web.host === "0.0.0.0" || web.host === "::"
    ? "Any browser on your network"
    : web.host === "127.0.0.1" || web.host === "localhost"
      ? "A browser on this computer"
      : `Browsers reaching ${web.host}`;
  $("web-desc").textContent = `${where} · port ${web.port}`;
}

function showServing(web) {
  $("choose").classList.add("hidden");
  $("serving").classList.remove("hidden");
  $("url-local").textContent = web.url;
  const lan = $("url-lan");
  lan.classList.toggle("hidden", !web.lan_url);
  lan.textContent = web.lan_url || "";
}

function showChoose() {
  $("serving").classList.add("hidden");
  $("choose").classList.remove("hidden");
}

async function refresh() {
  let state;
  try {
    state = await window.pywebview.api.get_state();
  } catch (e) {
    return;
  }
  if (!state) return;
  showLlm(state);
  if (!state.web.running) showWebAddress(state.web);
  return state;
}

/* ── Choosing ───────────────────────────────────────────────── */

function syncStart() {
  const any = $("opt-local").checked || $("opt-web").checked;
  $("launch-start").disabled = busy || !any;
}

function showError(message) {
  const box = $("launch-error");
  box.textContent = message || "";
  box.classList.toggle("hidden", !message);
}

for (const id of ["opt-local", "opt-web"]) {
  $(id).addEventListener("change", () => {
    // A different choice deserves a fresh attempt at the LLM server too.
    skipServer = false;
    $("launch-start").textContent = "Start";
    showError("");
    syncStart();
  });
}

async function start() {
  if (busy) return;
  const local = $("opt-local").checked;
  const web = $("opt-web").checked;
  if (!local && !web) return;

  busy = true;
  syncStart();
  showError("");
  $("launch-start").textContent = "Starting…";

  let result = null;
  try {
    result = await window.pywebview.api.start(web, local, skipServer);
  } catch (e) {
    result = { ok: false, error: "The launcher could not reach BOBI." };
  }
  busy = false;

  if (!result || !result.ok) {
    showError((result && result.error) || "Something went wrong.");
    if (result && result.server_error) {
      // Offer the way round it rather than a dead end: the chat still opens,
      // and shows "server offline" until a server appears.
      skipServer = true;
      $("launch-start").textContent = "Start without the LLM server";
    } else {
      $("launch-start").textContent = "Start";
    }
    syncStart();
    return;
  }

  if (result.local) {
    // This window is about to close; the chat window is opening.
    $("launch-start").textContent = "Opening…";
    return;
  }
  showServing(result.web);
  refresh();
}

$("launch-start").addEventListener("click", start);
document.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !$("choose").classList.contains("hidden")) {
    event.preventDefault();
    start();
  }
});

$("open-browser").addEventListener("click", () => window.pywebview.api.open_browser());

$("stop-web").addEventListener("click", async () => {
  await window.pywebview.api.stop_web();
  $("launch-start").textContent = "Start";
  showChoose();
  syncStart();
  refresh();
});

/* ── Boot ───────────────────────────────────────────────────── */

async function boot() {
  const state = await refresh();
  if (state) {
    $("opt-local").checked = state.choice.local;
    $("opt-web").checked = state.choice.web;
  }
  syncStart();
  setInterval(refresh, STATE_MS);
  $("launch-start").focus();
}

/* Same dance as app.js: the bridge is injected after page scripts run. */
initTheme();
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
  const waited = setInterval(() => {
    if (window.pywebview && window.pywebview.api) {
      clearInterval(waited);
      bootOnce();
    }
  }, 100);
}
