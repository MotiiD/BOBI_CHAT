# BOBI-BOT — Handoff

**For the agent picking this up.** Tasks 1, 4, 6 and 8–13 below are done — the
LLM is wired (with a second, opt-in client that sends through the real
`openai` package), the UI has been run and fixed, both halves package into
executables, the app now runs as *either* a desktop window or a LAN web server
with per-person profiles, and the answer rendering and light theme have been
rebuilt. What's left is Tasks 2, 3, 5 and the optional Task 7. Each task still
states what "done" means and how to prove it.

---

## 0. Orientation — do this first, it is 15 minutes

```
python -m unittest discover -s tests      # 664 tests (30 skipped), must be green before you touch anything
python server/main.py                     # terminal 1
python app/main.py                        # terminal 2  (needs: pip install pywebview)
```

What that second command opens depends on `"web_mode"` in `app/config.json`:
`false` (the default) is the desktop window, `true` is an HTTP server with no
window at all — browsers on the network are the UI. See Task 8.

Read, in this order:

1. `README.md` — what the system is and the two context windows.
2. `.github/skills/message-contract/SKILL.md` — the JSON on the wire,
   including the model/mode fields.
3. `.github/skills/folder-queue/SKILL.md` — why every write is a rename.
4. `.github/skills/llm-api/SKILL.md` — how the LLM is wired, and the
   model/mode picker.
5. `.github/skills/design-directives/SKILL.md` — block types and inline spans.
6. `.github/skills/packaging/SKILL.md` — before touching the PyInstaller
   builds or `.vscode/tasks.json`.
7. `.github/skills/planning/SKILL.md` — before starting any task below, or
   adding a new one. The tasks here are written in the format it describes.

### Rules that are not yours to change

Breaking one of these produces a bug that surfaces far from its cause.

| Rule | Why |
|---|---|
| Standard library only; PyWebview is the single *required* dependency | Ask the owner before adding another one. `openai` is the one exception (Task 13) — owner-requested, lazily imported, opt-in, `false` by default; that pattern is the template if a future dependency needs the same treatment |
| Every JSON write is `.tmp` then `os.replace` | No half-written file is ever read |
| Routing reads `client_id` / `request_id` from **inside** the JSON | Filenames are a convenience, not an address |
| Every claimed request gets a response | A claimed request with no reply leaves the UI waiting forever |
| A failed LLM call is never stored as an assistant turn | It gets replayed to the model on every later turn as though it said it |
| `textContent`, never `innerHTML` | Block content is model output |
| History never crosses the queue | The server owns context window 2; the app must not get a vote |
| `app.js` reads its transport from **`window.BOBI_REMOTE`, set by `transport.js`** — never inferred, and CSS reads the `data-transport` stamp the same file sets | Both inferences that were tried are wrong inside the app: `window.pywebview` does not exist at parse time, and `location.protocol` is `http:`, not `file:`, because pywebview serves a local path from its own BottleServer. See Task 12 |
| A profile's id **is** the `client_id` it sends | That is the entire isolation mechanism in web mode; the queue's existing routing does the rest |
| Profiles belong to web mode. **The window never creates, lists, or shows one** | The window is single-user by definition; anything profile-shaped in `app.js` must stay behind `REMOTE` |
| Both themes stack surfaces in the same order (sidebar below the page, raised above, code below) | A theme that inverts one turns its own cards into holes — see Task 10 |

If the API document forces you to break one of these, stop and say so. It means
the API has a requirement the design did not anticipate, and that is a
conversation, not a patch.

---

## Task 1 — Wire the real LLM ✅ Done

`server/config.json`'s `llm` block points at Gemini's OpenAI-compatible
endpoint (`generativelanguage.googleapis.com/v1beta/openai/chat/completions`);
`build_payload`/`extract_text` in `server/llm_client.py` needed **no changes**
since that endpoint speaks the default OpenAI shape. The key lives in the
`LLM_API_KEY` environment variable, never in the config.

Since then, `llm.models` (a list) and a top-level `modes` array were added —
a model and mode picker in the app, both resolved server-side by name so the
app can never send a system prompt or model the server doesn't recognise. See
`.github/skills/llm-api/SKILL.md`, "Model and mode picker".

If you're pointing this at a *different* API later, the two `ADAPTER` methods
and the worked examples in that skill are still exactly where you'd start —
this task only closes out the "nothing is wired at all" state, not the
adapter mechanism itself.

---

## Task 2 — Swap in the real tokenizer

`estimate_tokens` in `server/context_store.py` guesses from character counts.
It is deliberately conservative and script-aware, but it is still a guess, and
it is the number the whole context budget is computed from. Guess low and the
API rejects the request; guess high and you waste window.

Replace the body of that one function. Options, best first:

1. The provider's own token-count endpoint, if the API document has one. Cache
   per message — do not call it once per compaction pass.
2. `tiktoken` for OpenAI-family models, if the owner approves a dependency.
   **Ask first**, the standard-library rule is real.
3. Leave the estimate and lower `context_budget_tokens` to buy headroom. This
   is a legitimate answer if neither of the above is available.

### Done when

`tests/test_context.py` still passes unchanged — those tests assert budget
*behaviour*, not specific numbers, so a better estimator must not break them.
If one fails, read it before editing it; it is probably telling you something
true.

---

## Task 3 — Real summarization on eviction

When turns fall out of the context budget, `_absorb_into_summary` in
`server/context_store.py` currently keeps a deterministic list of what the user
asked about. It preserves continuity cheaply, but it is not a summary.

Replace it with a real LLM call. Constraints, all load-bearing:

- **It runs inside the user's turn.** A slow summarization call is latency the
  user sees on an ordinary message. Bound it — a short timeout and a small
  `max_tokens`, and fall back to the current topic trail if it fails.
- **A failed summarization must not fail the message.** Catch `LLMError`, keep
  the deterministic trail, carry on.
- **The result must still fit `_summary_budget()`.** Feed it through
  `_trim_summary` regardless of what the model returns.
- **Do not recurse.** Summarizing must not itself trigger compaction.
- Ideally use a cheaper/faster model than the chat model, if the API offers one.

### Done when

`test_evicted_turns_are_summarized_not_dropped` and
`test_saturated_summary_keeps_the_recent_topics` still pass (inject a fake
summarizer in the test — do not make the suite need a network), and a long
conversation still answers questions about its own beginning.

---

## Task 4 — Look at the UI ✅ Done

PyWebview is installed, the window has been run and driven for real (not just
syntax-checked), and issues that only show up on a real screen got fixed:

- The `pywebviewready` race on startup (calling the API before the bridge
  attaches) — guarded in `app.js`.
- Native `<select>` popups rendering with the light UA palette on the dark
  theme — white text on a white popup, invisible on hover. Fixed with
  `color-scheme` on the theme blocks in `style.css`; see "Knowing what is
  going on" in `README.md` if this class of bug resurfaces on a new widget.
- Hebrew/RTL text: confirmed the data layer was already UTF-8-correct
  end-to-end, the actual bug was purely `dir` — fixed with `dir="auto"` on
  every element that can hold user or model text, and `border-inline-start`
  instead of `border-left` on callouts so the accent bar follows the text.

If you're extending the UI further — a new widget, a new native form control
— re-run this task's spirit: **look at it on a real window before calling it
done.** Type checking and the test suite verify code correctness, not that
something renders the way you think it does.

---

## Task 5 — Cap prompt length

Nothing enforces a maximum prompt size. The context store truncates an
oversized message before it reaches the model, so the failure is graceful, but
the app will happily queue a 10 MB paste and write it to disk twice.

- Enforce in `Api.send_prompt` (`app/api.py`): refuse over a configured limit
  and return a reason the UI can show, rather than silently truncating.
- Mirror the check in `handle_request` (`server/main.py`). The app is the
  friendly check; the server is the real one. A second app instance, or a
  hand-dropped file in `queue/requests/`, must not be able to skip it.
- Put the limit in `server/config.json`. Derive the app's from it or duplicate
  it in `app/config.json` — but write down which is authoritative.

### Done when

A prompt over the limit is refused with a visible message, the file never
reaches the queue, and a hand-written oversized request file is also refused.

---

## Task 6 — Package both halves ✅ Done

Both build as `--onefile` PyInstaller executables. Full detail, including
every gotcha that cost real time getting here (a custom `--specpath` breaking
relative `--add-data`, PyInstaller not auto-adding the entry script's own
directory to its import path, the frozen-path split between `config.json`'s
location and a bundled asset's), is in
`.github/skills/packaging/SKILL.md` — read that before changing either build.

Build via VS Code (`Terminal → Run Task → PyInstaller: Build App` / `Build
Server` / `Build All`) or the commands in `README.md`, "Packaging".

### Still true, still worth knowing

- Each exe's `config.json` is copied in after the build, not bundled — it has
  to stay a real, editable, persistent file.
- Both exes want a file literally named `config.json` next to themselves, so
  they build into separate folders (`dist/app/`, `dist/server/`).
- Wherever the built folder is deployed, it has to sit as a sibling of
  `queue/` and `history/` for the relative paths in `config.json` to resolve.

---

## Task 7 — Sweep responses for clients that no longer exist  *(optional)*

Each app deletes every response addressed to itself, including ones it is no
longer waiting for. But if an app instance is deleted — its `client_id` gone
with its `app/config.json` — replies addressed to it are never collected and
`queue/responses/` grows slowly forever.

Only that client may safely delete them, and it is gone. So this needs an age
rule, the same shape as `recover_orphans` in `server/main.py`: delete responses
older than some hours. Keep the age generous; an app that was closed for the
weekend should still get its answer back (`Api._is_unanswered` already handles
collecting it).

Low priority. It is a slow leak, not a bug.

---

## Task 8 — Two run modes, and profiles in web mode ✅ Done

`"web_mode"` (a boolean) in `app/config.json` decides what `app/main.py`
becomes. The two are **exclusive**: one process is either a window or a
server, never both. Running both at once used to mean two servers fighting
over one port, and a desktop window quietly serving the LAN is not something
anyone should get by accident.

| | `"web_mode": false` | `"web_mode": true` |
|---|---|---|
| Opens | A desktop window | Nothing — an HTTP server on `web.host:web.port` |
| Transport | pywebview `js_api` bridge | `POST /api/<method>` as JSON |
| History | One, read straight from `history/` | One **per profile** |
| Profiles | No — the window has one user | Yes, chosen in the UI |
| Stops with | Closing the window | Ctrl+C |

Two ways this setting can go wrong silently, both refused at startup instead:
a **non-boolean** (`"false"` is a *true* string in Python, which would serve
the LAN because of a pair of quotes), and a config still carrying the old
`"mode": "app"/"web"` string, which would read as "web_mode absent, so false"
and start the wrong half without a word. Both are `_fatal` with a message
saying what to write.

**Web mode is unauthenticated on purpose.** The owner asked for it: any host
that can reach the port can use it, read every profile's chats, and spend LLM
calls. The earlier token and the fail-closed rule (non-loopback required a
token) were removed deliberately — do not reintroduce either as a "fix".

One check does remain, and it is load-bearing: `/api/` requires
`Content-Type: application/json`. A page on another site can make a visitor's
browser POST here without asking, but only as a CORS "simple request" — form
encodings and `text/plain`, never JSON, which needs a preflight this server
does not answer. It costs the real UI nothing and closes the only door a
tokenless server leaves open. `test_non_json_content_type_is_refused` pins it.

**Profiles** (`app/profiles.py`) are **web mode only** — a server on a network
has more than one user while a desktop window has exactly one. The window
never touches the registry: it reads its chats straight out of `history/` by
`client_id`, exactly as it always did. Each profile gets its own history
folder *and its own `client_id`* — and that second half is why nothing in the
message contract had to change. The server already echoes `client_id` back on
every response and each `Api` already ignored replies that were not its own; a
profile is simply another client. The browser picks one on first visit and
remembers it; "Switch" in the sidebar changes it.

Both histories share one tree and stay invisible to each other: `profiles.json`
and the per-profile folders are not session files, so the window skips them,
and the window's own transcripts sit in the root, which is nobody's profile.
`TestTheTwoHistoriesCoexist` in `tests/test_modes.py` pins it in both
directions.

### Still true, still worth knowing

- `app/main.py` and `server/main.py` are **both named `main`**. Anything that
  imports one by name poisons `sys.modules` for the other — this broke 24
  `test_server` tests the moment a test imported the app's. `tests/test_modes.py`
  loads it by path as `bobi_app_main`; do the same.
- Web mode's server runs in the **main thread** (`serve_forever`). There is no
  window to outlive it and no daemon thread to leak.

---

## Task 9 — Typed lists and tables in answers ✅ Done

`server/blocks.py` previously recognised only fences, headings, rules and
quotes, so every bullet and every pipe table arrived as literal markdown text.
Since that is most of what a model actually emits, answers did not read like
answers. Two block types were added — `list` and `table` — plus a code card
with a language/copy strip. Full shapes and properties are in
`.github/skills/design-directives/SKILL.md`.

Three parsing decisions that look like bugs if you do not know them:

- **A blank line does not end a list.** Models write loose lists; splitting
  there restarts an ordered list's numbering halfway down.
- **A changed marker starts a new list.** `1.` after `-` is a different list.
- **A line with a pipe is not a table** unless a `|---|` separator sits under
  it. Prose contains pipes far more often than tables do.

List items are **flat**, each carrying its own `level`; the front end rebuilds
the nesting with a stack. A flat array cannot describe an impossible tree, so a
level that jumps 0→2 degrades to one extra nesting instead of throwing.

### Done when

`tests/test_blocks.py` is green (46 tests, 20 of them for these two types), and
`plain_text()` in `app/api.py` still sees both — they carry a flat `content`
alongside their structure precisely so search and the sidebar preview keep
working.

---

## Task 10 — Light theme rebuilt ✅ Done

The old light theme was reported as "very bright and doesn't look good", and
brightness was only half of it. The real defect was structural: `--bg-raised`
was set *darker* than the page, inverting the dark theme's order, so every
element that means "raised" — table headers, the code strip, hovers — rendered
as a hole punched in the paper.

Now the page sits near 90% lightness, nothing large goes above it, and both
themes stack surfaces the same way. What is left of the near-white is spent
where it means something: the box you type into, and table rows.

Contrast was measured, not eyeballed: body text 11.7:1, dimmed 5.7:1, faint
3.7:1 against the page. `--text-faint` had to darken along with the page — at
its old value it fell to 2.7:1 once the canvas dimmed, and timestamps went
grey-on-grey. If you dim the page further, re-check that number first; it is
the one that runs out before the others.

---

## Task 11 — Transport and status robustness ✅ Done

Three defects found by running the thing rather than by reading it:

1. **The app window silently used the HTTP transport.** `app.js` decided its
   transport by probing `window.pywebview` at parse time, but pywebview injects
   that object *after* page scripts run (`webview/js/api.js` line 1 is a
   wholesale assignment) and only then fires `pywebviewready`. So the window
   installed the browser shim, boot died on the first null answer before the
   poll loops started, and the status line froze on the `"connecting…"` that
   ships in `index.html`. A working bridge sat unused a metre away. Boot also
   starts its poll loops *first* now and reports a dead bridge instead of
   freezing. (The fix at the time was `location.protocol` — **that turned out
   to be wrong too**; see Task 12 for the real fix and why.)
2. **A body of arbitrary bytes killed the handler thread.** `json.loads` on
   bytes raises `UnicodeDecodeError`, which is **not** a `JSONDecodeError`, so
   the `except` missed it and the caller got a dropped connection with no
   reply. Harmless when only the local UI could reach the port; not harmless
   once web mode let anyone reach it.
3. **Online is now sticky.** The app calls the server online if it looked alive
   within `HEARTBEAT_GOOD_WITHIN` (15s), and offline only on no file at all, an
   explicit non-`"online"` status, or that window passing *with the file
   unchanged*. The server stamps every 2s, so one late beat is not evidence of
   anything — it used to flip the dot to red mid-conversation. A file that
   keeps *changing* counts as alive whatever its timestamp says, because two
   machines rarely agree about the clock and a phone can now be the thing
   showing the dot. The first sighting of a file never grants life: a killed
   server's leftover heartbeat is also "new to us".

The lesson from #1 is Task 4's, again: **look at it running.** Every one of
these passed type checks and unit tests while being visibly broken.

---

## Task 12 — The transport check needed a third try ✅ Done

`location.protocol === "http:"` (Task 11's fix) shipped, passed the suite, and
was still wrong: it classified the desktop window as a browser tab. Symptom —
the profile picker opened *inside the app*, and its Create button did nothing.

**Why.** `webview.create_window()` does not load a `file://` URL for a local
path. `create_window()` (see `webview/__init__.py`) checks `is_local_url()`
and, for anything that is not already `http(s)://`/`file://`, starts its own
`BottleServer` and loads the page from **`http://127.0.0.1:<random port>`**.
Confirmed by opening a real window and reading `location.href` from inside it
— `http://127.0.0.1:46614/index.html`, not `file://…`. So `location.protocol`
inside the app is `http:`, identical to a browser tab reaching `remote_server.py`.
Two different inference strategies, two different silent failures, in opposite
directions.

**The fix does not infer anything.** `app/web/transport.js`, loaded just
before `app.js`, sets `window.BOBI_REMOTE`. The file **on disk** — what
pywebview's BottleServer serves the window — says `false`. `remote_server.py`
intercepts `GET /transport.js` and answers with a generated `true` instead of
serving that file, `Cache-Control: no-store` so a browser never caches the
wrong answer across the two roles. A marker served by whoever is actually
serving the page cannot be fooled by either inference that failed before.
`app.js` now reads `const REMOTE = window.BOBI_REMOTE === true`.

The same file also stamps the answer on `<html>` as `data-transport`, because
CSS has to know it too and cannot read a JS variable — web mode renders at
110% (`--zoom` in `style.css`). It is stamped there rather than in `app.js` so
it lands one script earlier, before the shell is painted at 100% and rescaled.
Both halves of the answer ride on the one generated file, so they cannot
disagree about which transport served the page.

**Verified against the real window**, not a simulation of one — every check
before this one had been a hand-built stand-in for pywebview, which is exactly
the gap both bugs lived in:

```
location           : http://127.0.0.1:45603/index.html
BOBI_REMOTE         : false
has_native_bridge   : true
picker_visible      : false
status_text         : "connected"
```

**Also reverted in the same pass:** a same-turn detour that let `app/config.json`
pin the window to one profile by name (`"profile": "Matvey"`) had briefly
existed and was explicitly asked to be removed — **profiles are web mode's,
full stop.** `app_mode_api()`, `Profiles.find()`/`.resolve()`, `Api.profile_name`,
the `"profile"` config key, and the sidebar's profile row inside the window are
all gone again. If a future task revisits "the window and a phone share one
history," start from `git log -p -- app/profiles.py` around this task rather
than reintroducing it from scratch — the lookup-by-name logic (case-insensitive,
create-if-missing) is still correct, it was only the *surface* that was
unwanted.

### Done when

`tests/test_remote_server.py::TestTransportMarker` (4 tests: this server
answers `true`, the on-disk file is never served by it, `Content-Type` is
`javascript`, `Cache-Control: no-store`) passes, and a real `webview.create_window()`
window shows no profile picker and a working "connected" status.

---

## Task 13 — A second LLM client, through the `openai` package ✅ Done

Explicitly requested by the owner: `server/config.json`'s `llm.use_openai_api`
(a boolean, default `false`) picks between `LLMClient` (the existing
hand-rolled `http.client` request — unchanged, still the default) and a new
`OpenAIClient` that sends the identical OpenAI Chat Completions request
through the real `openai` package. Full detail in `.github/skills/llm-api/
SKILL.md`, "The two clients" — this is the short version.

**This is the project's first real dependency exception**, and the rules
table at the top of this file was updated to say so explicitly. The `pip
install openai`/`httpx2` import is lazy — `_import_openai_sdk()`, called only
from `OpenAIClient.__init__` — so `requirements.txt`'s standing claim ("the
server needs NOTHING from this file") stays literally true for anyone who
leaves the flag at its default. `openai` is documented, not added to
`requirements.txt`, for the same reason.

**The two clients differ in transport only, not in wire shape** — both speak
OpenAI's Chat Completions format; `OpenAIClient` just sends it through the SDK
instead of by hand. One real consequence: `OpenAIClient` has **no** adapter.
`build_payload`/`extract_text` — the whole point of `LLMClient` existing —
apply to `LLMClient` only. Turning `use_openai_api` on against a non-OpenAI
API does not work; that was true before this task and stays true, now stated
loudly in three places (module docstring, skill, README) since it is the one
way to misuse this feature.

**Retries stay owned by this project**, not handed to the SDK
(`max_retries=0` on the constructed client) — otherwise its own retry loop
would run uncoordinated on top of this project's, doubling waits and ignoring
`MAX_RETRY_AFTER`. This required reconstructing `LLMClient`'s connect-phase-
vs-read-phase distinction (the doc comment at the top of `llm_client.py`:
"a connect timeout means the server is down, a read timeout means the model
is slow — retry the first, be patient with the second") from an SDK that
collapses both into one exception type. It turned out to be reconstructable:
httpx chains the original exception onto `__cause__` (PEP 3134) and names its
timeout subclasses by phase (`ConnectTimeout`/`ReadTimeout`/etc.) —
**verified against a real local server for both phases** before
`OpenAIClient._phase()` was written to rely on it, not assumed from memory of
an older SDK version. If a future `openai` release changes this exception
shape, that verification script is worth re-running before trusting the code
again — it is not preserved in the repo, but the method it exists to justify
is short and the reasoning is in its docstring.

### Done when

`tests/test_llm_client.py` passes both ways: with `openai` installed
(`OpenAIClientHappyPath`/`Retry`/`BadResponses`/`Network`/`Secrets`,
`TestOpenAIClientEndpointTrimming`, and the `make_client()` wiring tests all
run for real against a local HTTP server, the same style as `LLMClient`'s own
26), and with it **not** installed (`@unittest.skipUnless(HAVE_OPENAI, ...)`
skips exactly those and nothing else fails) — checked explicitly with
`mock.patch.dict(sys.modules, {"openai": None})` around a full suite run
rather than by uninstalling the package, so the check means the same thing on
every machine. `python -m unittest discover -s tests` was 297 either way.

---

## v2 — Launcher, Chat/Code modes, attachments, tool calling ✅ Done (Tasks 14–22)

Requested by the owner. Baseline before any of it: clean tree,
`python -m unittest discover -s tests` → **315 run, OK (19 skipped)**.
One commit per task, each green on its own.

**Decisions already made with the owner — do not re-ask:**
- Launcher: both checkboxes may be ticked at once; the launcher auto-starts the
  LLM server if its heartbeat is stale.
- Tools: list/read/search run on their own; write/edit/run_command need
  Allow/Deny in the UI. Every tool is confined to the chosen folder.
- Attachments: text/code files only, ≤ 10 MB. No images/PDF in v1.
- Web version: Chat mode + attachments only. No Code mode, folder or tools.

**Wire changes** (message-contract; all optional, old requests stay valid):
`agent` ("chat"|"code", a name, server falls back to chat); `workspace`
(absolute folder, code only — an accepted exception to "names not values":
same machine, server re-validates, web transport strips it); `attachments`
([{name, size, text}], this turn only, never history); `resume_of` +
`approvals` ({call_id: "allow"|"deny"}). Responses gain
`status: "needs_approval"` and block types `tool`, `approval`. (No
`attachment` block: the file cards above a message are drawn by the app from
the transcript's `{name, size}`, not sent by the server.)

### Task 14 — Startup launcher ✅ Done

A small window in the app's design: logo, two checkbox cards **Web server** /
**Local agent**, an LLM-server status line, Start. Starts with the last
choice pre-ticked. User-facing description in README, "The launcher".

As built:
- `app/launcher.py`, no pywebview import: `heartbeat_is_fresh` (stamp *or*
  mtime within `api.HEARTBEAT_GOOD_WITHIN`), `server_command`, `LlmServer`
  (`ensure_running` / `status` / `stop`), `load_choice` / `save_choice`, and
  `LauncherApi` (the window's js_api: `get_state`, `start(web, local,
  skip_server)`, `open_browser`, `stop_web`, `shutdown`) with the window
  actions injected.
- `LlmServer` starts the server with `CREATE_NO_WINDOW`, stdio to DEVNULL,
  `cwd` = the server's own folder. It does not wait for the first heartbeat
  (the server refreshes its model list first); it only watches 0.6 s for an
  immediate crash. `stop()` acts only on a process it started, and removes
  `server.status.json` only if the pid inside is that process's.
- `app/main.py`: `"launcher"` is validated like `web_mode` (real boolean,
  absent = false, so the old paths are unchanged). When true, `web_mode` is
  not read. `run_launcher` → `_open_chat_window` (factored out of
  `run_app_mode`) and `_start_web_in_background` (daemon thread,
  `server.shutdown` to stop). The chat window is created **before** the
  launcher is destroyed: pywebview exits the app when the last window
  closes. `api.shutdown()` runs after `webview.start()` returns.
- `app/web/launcher.html` / `launcher.js` / `launcher.css` (reuses
  `style.css` for both themes). Shipped `app/config.json` has
  `"launcher": true` and an `llm_server` block. `app/launcher.json` is in
  `.gitignore`.
- Checked by hand: the page in both themes and both views with a fake
  bridge; a real `LlmServer` start → heartbeat in 0.5 s → stop → status file
  removed; the real app under `py -3.14` opens the launcher with nothing
  logged.

**Done:** `tests/test_launcher.py` (40) and `TestLauncher` in
`tests/test_modes.py` (8). Suite: **363 run, OK (19 skipped)**.

### Task 15 — Composer redesign ✅ Done
Row under the input like Claude desktop: left **Choose folder ▾** (code only),
right model picker (+ mode picker in chat); **+** attach button. UI only.

As built (`index.html`, `style.css`, `setBusy()` in `app.js`): one rounded
box with `#attach-btn` (+), `#prompt`, and `#send` (↑, turns into ■ Stop with
`.is-stop` and `aria-label="Stop"`); under it `.composer-bar` with
`#folder-btn` + `#pending-note` on the left and `#mode-select` /
`#model-select` (`.bar-select`, text-styled with a drawn chevron, model in
full ink) on the right. The old `.composer-hint` row is gone; its "Enter to
send · Shift+Enter" text is now the send button's tooltip.
**`#attach-btn` and `#folder-btn` ship with `class="hidden"`** — Tasks 16 and
17 un-hide them when there is something behind them. Checked in a browser
with a fake bridge: dark and light, Stop state, 760 px wide, field growth
capped at 190 px with the buttons pinned to the bottom edge. Suite unchanged
at 363.

### Task 16 — Text file attachments (both halves) ✅ Done
Attach with **+** or drag & drop; app validates (≤ 10 MB, UTF-8/UTF-16, no
NUL); history keeps names only; server inlines the files with a token cap and
a "[truncated]" note; `remote_server` caps the request body.

As built:
- **App** (`app/api.py`): `stage_attachment(name, base64)` → `{id, name,
  size}` or `{error}` (in words); `decode_text`, `clean_name`; at most 20
  staged, 10 per message. `send_prompt(..., attachment_ids)` → `_queue_turn()`,
  which `retry` and `edit_prompt` now call directly with the files reloaded
  from `history/<...>/attachments/<request_id>.json` (written before the
  request, removed with the turn, the edit, or the chat). The transcript holds
  `attachments: [{name, size}]` only.
- **Wire:** `attachments: [{name, size, text}]` on every request (`[]` when
  none). Documented in the message-contract skill.
- **Server** (`server/attachments.py`): `<file name="...">` tags after the
  prompt in the user message; the turn's files share
  `(budget − reserve) × 0.5` tokens, smallest first, cut at a line break; a
  cut file adds an info box under the answer (`shortened_note`).
- **Web:** `stage_attachment` / `unstage_attachment` allowlisted;
  `MAX_BODY_BYTES` = 16 MB → 413, connection closed, body never read.
- **UI:** `#attach-btn` shown, hidden `#file-input`, `#attach-list` chips
  (loading / ready / error with the reason), `.turn-files` above a sent
  message, `#drop-overlay`; a document-level drop guard so a stray drop can't
  navigate the window away. Sending files with no words asks for words.
- Checked in a browser against real web mode + the stub server: .py accepted,
  .png and an 11 MB file refused with reasons, file echoed back by the stub,
  drag & drop.
- **Security review** (security-checker agent) found no traversal, XSS or
  content leaks, and four web-mode resource problems, all fixed:
  - Staged files live in one process-wide `api.STAGED` (`StagedFiles`) as
    bytes, capped at 10 files and 20 MB per message (`MAX_MESSAGE_BYTES`),
    100 MB across all profiles, with a 15-minute expiry.
  - `remote_server` picks the body cap from the method before reading
    (16 MB for `stage_attachment`, 2 MB otherwise). It reads in 64 KB
    chunks, has a 30 s socket timeout and a 120 s whole-body deadline, and
    allows 4 concurrent large uploads (more get a 503).
  - `attachments._probe` keeps `estimate_tokens` off the part of a file that
    cannot fit.
  - `</file` (and near-misses like `</ file`) inside a file is escaped.

  Accepted and not fixed:
  - Disk filling through unauthenticated web mode. It is already possible
    with plain prompts, and the per-message cap limits it.
  - A 100 MB global cap that one heavy user can fill. That blocks
    attachments for 15 minutes; it does not crash anything.

**Done:** `tests/test_attachments.py`, `TestAttachments` in `test_server.py`,
the attachment / `TestBodyLimit` / `TestUploadPressure` tests in
`test_remote_server.py`, and `test_e_an_attached_file_reaches_the_model` in
`test_end_to_end.py`. Suite: **429 run, OK (19 skipped)**.

### Task 17 — Chat/Code toggle + folder chooser (local only) ✅ Done
Slider in the topbar; each session has a fixed kind; sidebar filtered by kind;
folder via `FileDialog.FOLDER`, recent folders remembered.

As built:
- **App** (`app/api.py`):
  - `Api(code_mode=False, pick_folder=None)`. Only `main._open_chat_window`
    passes `code_mode=True` and a picker; web mode's Apis never get either.
  - Sessions carry `kind` (`"chat"` / `"code"`, fixed at `new_session(kind)`;
    a missing kind means chat) and, for code, `workspace`. A new Code session
    starts in the most recent folder.
  - `get_features()`, `get_recent_folders()`, `set_workspace(path)` (must be an
    existing absolute folder; Code sessions only) and `choose_folder()` (the
    system dialog through `pick_folder`).
  - Recent folders (8, newest first, ones that no longer exist dropped) are in
    `history/recent_folders.json`.
- **Wire:** `agent` + `workspace` on every request (message-contract skill). A
  Code turn without a folder is refused before anything is written. The
  server ignores both fields until Task 20.
- **Web:** `get_features` is allowlisted and answers `code_mode: false`; the
  three folder methods are not allowlisted, so they return 404.
- **UI:**
  - `#kind-switch` is a slider under the logo (Ctrl+1 / Ctrl+2), hidden unless
    `code_mode` is on. The sidebar lists only the current kind.
  - Opening a session switches the window to its kind, and boot opens the
    newest session of either kind.
  - In Code: `#folder-btn` (accent-coloured when empty) opens `#folder-menu`
    (recent folders + "Choose a folder…"), the mode picker is hidden, and the
    empty state has a "Choose a folder to work in" button.
  - Sending a Code turn without a folder opens the menu instead.
- Checked in a browser with a fake bridge (code_mode on): switching, folder
  menu, picking from recent, a new session with no folder, send blocked;
  dark and light themes.

**Done:** `tests/test_code_mode.py` (28), the code-mode tests in
`test_remote_server.py` (2) and `test_modes.py` (1), and
`test_f_a_code_turn_is_answered` in `test_end_to_end.py`. Suite: **461 run,
OK (19 skipped)**.

### Task 18 — Tool calls in both LLM clients ✅ Done
`complete_with_tools(messages, tools, model)` on `LLMClient` and
`OpenAIClient`, returning `{text, tool_calls}`.

As built (`server/llm_client.py`; full contract in the llm-api skill, "Tool
calls (Code mode)"):
- Both clients: `complete_with_tools()` returns `parse_reply()`'s
  `{text, tool_calls: [{id, name, arguments | None, raw_arguments}],
  assistant_message}`, and `tool_result_message(call, content)` builds the
  `role: "tool"` answer.
- One retry loop per client, shared by both entry points: `LLMClient._send()`,
  `OpenAIClient._create()`. `complete()` is unchanged on the wire (no
  `tools` key).
- `build_payload(messages, model, tools)` adds `tools` + `tool_choice:
  "auto"`; `extract_reply()` / `tool_result_message()` are new ADAPTER
  methods on `LLMClient`.
- `assistant_message` keeps each tool call exactly as the provider sent it
  (Gemini's `extra_content.google.thought_signature` survives the round
  trip, through the SDK too) and only role/content/tool_calls at the top.
- Not checked against the live provider: no API key in the build machine's
  environment. **Worth one manual call with a real key before Task 20.**

**Done:** `ToolCallTests` (10) run against both clients (`TestToolCalls`,
`TestOpenAIClientToolCalls` — run with `py -3.14`, which has `openai`; all 86
in `test_llm_client.py` pass there) and `TestParseReply` (6). Suite: **488
run, OK (29 skipped)** — the 10 new OpenAIClient tests are among the skips
where `openai` is not installed.

### Task 19 — `server/tools.py` ✅ Done
list_dir, read_file, search, write_file, edit_file, run_command (timeout,
output cap, API key stripped from env); `realpath` + `commonpath`
confinement; security-checker pass.

As built: see the module docstring, which also states **how the agent loop
must call it**:
- Read-only tools: `needs_approval(name)` is false → `run()`.
- Approval tools: `preview()` → the user clicks Allow →
  `run_approved(ws, name, args, card)`.
- `run()` refuses approval tools outright, and an error card is never shown
  for approval.
- Read-only, no approval: `list_dir` (depth ≤ 3, 400 entries), `read_file`
  (numbered lines, offset/limit ≤ 2000, regular files ≤ 5 MB), `search`
  (substring, or a regex run in a **child process** with a 10 s limit;
  glob; skips `.git`, `node_modules` and similar; 50k entries / 10 s / 200
  matches budget; skips cloud placeholders).
- Approval: `write_file` (UTF-8, through `mkstemp` + `os.replace`),
  `edit_file` (exactly one match, strict UTF-8, keeps BOM and CRLF),
  `run_command` (one line, ≤ 2000 chars, no invisible characters; 1–300 s;
  a Windows job object kills everything it started when it ends; 256 KB of
  output kept; secrets removed from the environment; programs in the
  workspace never shadow real ones).
- `preview()` is a real unified diff with invisible characters shown, never
  cut (too big → refused), with notes for encoding / line-ending changes, a
  `fingerprint` of the file (size + sha256), and a `call` digest of the exact
  arguments.
- **Security review** (security-checker) found 3 high / 5 medium / 4 low
  issues, all fixed and pinned by tests:
  - UNC paths spelled `\/host/share` reached the network with no approval.
    Network spellings are now refused before any file-system call, and links
    are read with `readlink` instead of being followed.
  - Regex backtracking could hang the server; regex search now runs in a
    child process with a time limit.
  - `start /b` could hang `run_command` forever; a job object now ends
    everything the command started, and the waits are bounded.

  Also fixed: junctions pointing outside the workspace, found by probing
  before the review.

  A **second review round** (re-check of those fixes) found:
  - A chain of links (A → B → `\\host\share`) still reached the network.
    Links are now resolved one at a time by `_follow()`, with an allow-list
    of local targets.
  - `run_approved()` must be given the exact approved card (digest of the
    call plus the file's fingerprint).
  - Smaller fixes: kept file permissions; commands created suspended so they
    join the kill-on-close job before they can start anything; CRLF kept for
    every edit; a wider set of invisible characters; fingerprints never
    opening FIFOs.

  A **third round** found one more link route: a link target containing
  `..` after a missing folder. `_follow()` now keeps walking past missing
  components. It also fixed: read-only files (refused before a temp file is
  made), the umask read once at import, and the Unicode default-ignorable
  characters.

  **Accepted, not fixed:**
  - A race where links are swapped between the check and the use. It needs
    another process writing at the same moment.
  - Link targets on a mapped network drive letter (`Z:\`). They reach only
    the user's own mapped server.
  - Hardlinks. They cannot be seen from a path, and creating one needs an
    approved command.
- `server/main.py` calls `multiprocessing.freeze_support()` for the frozen
  build (the regex child is the same exe started again). **Check this when
  packaging (Task 22).**

**Done:** `tests/test_tools.py` (107, every review proof of concept a
regression test). Suite: **595 run, OK (30 skipped)**.

### Task 20 — Agent loop with approvals ✅ Done
*(Superseded in part by Task 23: the tools, the cards and Allow/Deny moved to
the app; the server now relays `tool_calls`. Kept here as the history of
what was built first.)*

`server/agent.py`; a tool needing approval saves loop state and answers
`needs_approval`; `resume_of` continues. Only the final answer goes into
window 2; an LLM failure mid-loop stores no assistant turn.

As built (the wire is in the message-contract skill, "Resuming a Code turn"):
- **Server**:
  - `main.handle_request` hands `"agent": "code"` requests (with a config)
    to `agent.handle`.
  - The loop: `complete_with_tools`, read-only calls through `tools.run`, and
    approval calls through `tools.preview`. An error card goes straight back
    to the model; otherwise the turn pauses.
  - While paused, the checkpoint is `context/<session>.agent.json` (scratch
    messages, pending calls, card, steps, model, workspace). A resume runs
    `tools.run_approved` or a denial, then continues.
  - Ends: an answer (stored with a `[Tools used this turn: …]` line), an LLM
    failure (`error`, no assistant turn), or the `max_steps` limit (`error`).
  - The heartbeat is written before every LLM call (`on_step`).
  - Older tool outputs are cut once `agent.budget_tokens` (default 64k, never
    below `context_budget_tokens`) is reached.
  - The system prompt is `agent.system_prompt`, with `{folder}`, `{os}` and
    `{shell}` filled in, or the built-in one.
- **Blocks**: `blocks.tool_block` and `blocks.approval_block`. Both have a
  `content` fallback, so today's renderer shows their title until Task 21
  draws them properly.
- **App**:
  - `Api.approve(request_id, decision)` writes the resume request.
  - The decided card keeps `decision` and `resume_request_id`.
  - Continuations get `turn_of`, so Retry, `_is_unanswered` and
    `_session_for_request` understand them.
  - Code turns time out after `code_request_timeout_seconds` (app config,
    default 900).

**Done:** `tests/test_agent.py` (29), `TestApprove` in `test_code_mode.py`
(8), and `TestCodeEndToEnd` in `test_end_to_end.py`: the real server process,
a scripted OpenAI-compatible model over HTTP, `read_file` run, a pause on
`write_file`, `Api.approve("allow")`, the file written, and context window 2
holding only the question and the answer.

A code review found one bug, now fixed and pinned by a test: the folder check
ran before the user turn was stored, so an edit that hit a missing folder
never unwound the old turn on the server. The turn is now stored first, as
in Chat.

Suite: **633 run, OK (30 skipped)**.

### Task 21 — Tool and approval rendering (app) ✅ Done
`tool` blocks (collapsible), `approval` blocks (Allow/Deny), longer timeout
for code turns.

As built (`app/web/app.js`, `style.css`; documented in the design-directives
skill, which now lists both types):
- `renderBlock(block, message)` takes the message, so a card knows its reply.
- `renderToolStep` is a one-line row (✓/✕, name, summary) and a folded
  `<details>` with the output.
- `renderApproval` shows a diff (`renderDiff`, one coloured line per
  element) or a command, plus the note, and **Deny** / **Allow** (**Allow and
  run**) only while it is the newest reply and nothing is in flight.
  Decided cards say Allowed / Denied; superseded ones say "Not decided".
- `decide()` calls `Api.approve`, marks the card, sets the pending request
  (thinking row reads "Working"), and unlocks when the continuation lands.
- The note under the box says "a change above is waiting for your Allow or
  Deny" while one is open (`updatePendingNote`).
- Web mode never gets the buttons: `approve` is not in its method list.
- Code timeouts were Task 20 (`code_request_timeout_seconds`, 900 s).

**Checked:**
- With a fake bridge: steps, diff card, Allow → continuation, a command card,
  Deny, a superseded card, dark and light themes.
- End to end in the real page against the real server and tools, with a
  scripted model over HTTP: list and read, the edit card, Allow (file changed
  on disk), the command card, Allow and run (exit 0), then the final answer.
  The harness was temporary and is not in the repo.

**Done:** `TestCodeBlocks` in `tests/test_blocks.py` (5) pins both block
shapes.

Also fixed along the way: a flaky
`test_non_json_content_type_is_refused`. The 404/415 refusals answered
without reading the request body, and on Windows the connection reset could
overtake the reply. `_discard_body()` now reads a small body first (10/10
clean runs).

Suite: **638 run, OK (30 skipped)**.

### Task 22 — Docs, skills, packaging ✅ Done
README, skills, test count.

As built:
- **Three builds** in `packaging/build.py`, each a VS Code task:
  - `onefile [app|server|all]` — the original two tasks and Build All,
    same outputs.
  - `folder` → `dist/BOBI/{app,server,queue,history}`.
  - `installer` → `dist/installer/BOBI-Setup.exe` via NSIS
    (`packaging/installer.nsi`: per user, no admin, keeps `config.json` and
    `history\` on upgrade, asks before deleting chats).

  The tasks run `py -3.14`: the PATH `python` (3.15) has neither
  PyInstaller nor pywebview. The folder build and installer ship cleaned
  configs (no `client_id`, no API key).
- **Found by packaging, fixed:** closing BOBI left a packaged server running.
  A one-file `BOBI-SERVER.exe` is a bootloader plus a child, and only the
  bootloader was stopped. `LlmServer.stop()` now stops the whole tree and
  clears the heartbeat if any of those pids wrote it (2 tests).
- **Verified:**
  - On packaged builds: launcher → server auto-started → a Code turn
    (catastrophic regex stopped in its child process, so `freeze_support`
    works frozen) → approval → file written → close with nothing left
    running. Both kinds: one-file (13:10) and folder (13:33).
  - Installer: a silent install to a temp folder gave the right layout, both
    shortcuts and the uninstall entry. Not checked: an upgrade over an
    existing install, run by hand.
  - Icons embedded.
- **Windows Defender** quarantined a rebuilt **one-file** `BOBI.exe` as
  `Trojan:Win32/Bearfoos.B!ml`, a false positive on the self-extracting
  format. Folder build and installer were not flagged. Documented in the
  README ("Windows Defender") and the packaging skill (gotchas 11–14:
  two-process one-file exe, `freeze_support`, Defender, NSIS).
- Docs: README (Packaging, the test table, project structure), the packaging
  skill (three builds, gotchas 1, 2, 5, 6, 8–14), test counts here and in
  `.github/copilot-instructions.md`.

**Done:** `tests/test_launcher.py` (+2). Suite: **640 run, OK (30 skipped)**.

### Task 23 — Run the Code tools in the app, not the server ✅ Done

Code mode assumed the app and the server share one PC. They need not: the
queue can be a shared folder, with the server on another machine. Then the
server opened the app's folder path on **its own** disk: either "folder does
not exist", or worse, the server's own files of the same name.

Decision (owner): the tools move to the app, one design for one PC or two.

- **Server** (`server/agent.py`): only talks to the model. When the model
  calls tools it saves the turn (as for approvals before) and answers
  `status: "tool_calls"` with `tool_calls: [{id, name, arguments}]`. A
  resume request carries `tool_results: [{call_id, ok, output, summary}]`
  for every pending call, and the loop continues. Tool definitions sent to
  the model live in `server/tool_specs.py`; a test pins them to the app's.
  The server never sees a folder path: the request carries
  `environment: {folder: <name>, os, shell}` for the system prompt only.
- **App**: `server/tools.py` moves to `app/tools.py` unchanged (the three
  security reviews still hold). `app/code_runner.py` is a worker thread that
  runs a batch: read-only tools at once, approval tools via `preview()` →
  the card, then `run_approved()` after Allow. It then sends the results,
  showing each step as it happens. `Api` gets a lock, since the worker and
  the bridge threads both touch sessions. Unfinished batches resume when
  the app restarts.
- **Wire**: the `workspace` path and `approval` leave the request;
  `environment`, `tool_results` and the `tool_calls` status arrive. The
  path was the one value on the wire, and now it is gone.
- Web mode stays Chat only.

Done when: `test_agent.py` (server protocol), `test_code_runner.py` (app
execution), `test_tools.py` from `app/`, and `TestCodeEndToEnd` (real server
process, tools run by the app's worker, Allow, file written) all pass.

As built:
- `app/tools.py` is the old server module with path-free messages (an
  "outside the workspace" error names the folder, not its path) and
  `environment(ws)`. `server/tool_specs.py` is a copy of the definitions.
- `app/code_runner.py`: `CodeRunner` (one worker thread per `Api`; the
  `Api` lock is held only while a message is read or changed, never while a
  tool runs), `tool_block` / `approval_block` (moved from `server/blocks.py`),
  `clean_calls` (≤ 20 calls, unique string ids), `hide_root`.
- `app/api.py`: `_locked` on every bridge method (it copies
  `__signature__`, because pywebview names the JS parameters from it);
  `_record_reply` turns a `tool_calls` reply into a batch; `poll_response`
  returns worker `update`s first, then replies; `approve` resubmits the
  batch; `cancel` stops a running batch, or the results request if the page
  has not caught up yet; `_resume_tool_batches` on start.
- `app/web/app.js`: `applyUpdate` / `upsertMessage` replace a Code reply in
  place; `pending_request_id` keeps the chat busy while tools run;
  `state.stopped` ignores late updates after Stop.
- `app/main.py` calls `multiprocessing.freeze_support()` first (the regex
  search's child is now `BOBI.exe`); `server/main.py` no longer does.
- A code review found five problems, all fixed with regression tests
  (`TestReviewFindings`): the folder path leaking through an error message;
  a folder switch while a card waited (the batch is now pinned to the folder
  its question was asked in); an allowed command run twice after a crash
  (`started` is saved before it runs); Stop in the moment after results go
  out; and tool calls for an older turn arriving after a restart.
- Checked in a browser with the real `Api` behind an HTTP bridge and a
  scripted server: steps appearing one by one, the card, Allow, Deny, a
  failed command, and Stop during a running command (no results sent).
- Not done: a packaged build was not rebuilt and re-tested for this task
  (packaging gotcha 12: check the regex search in a frozen `BOBI.exe`).
  Stop does not kill a command that is already running; it finishes, and
  its result is dropped.

**Done:** `tests/test_code_runner.py` (new), `tests/test_agent.py`
(rewritten), and updates to `test_code_mode.py`, `test_tools.py`,
`test_blocks.py` and `test_end_to_end.py`. Suite: **664 run, OK (30 skipped)**.

**Out of scope for v2:** images/PDF, Code mode over the web, streaming,
git integration, "always allow" per tool.

---

## Definition of done for the whole project

- [x] Task 1 — real LLM wired.
- [x] Task 4 — UI run on a real window, defects fixed.
- [x] Task 6 — both halves package into executables.
- [x] Task 8 — app/web modes, and profiles in web mode.
- [x] Task 9 — lists and tables as typed blocks.
- [x] Task 10 — light theme rebuilt.
- [x] Task 11 — transport and heartbeat robustness.
- [x] Task 12 — transport marker replaces both failed inferences; profiles reverted out of app mode.
- [x] Task 13 — `OpenAIClient`, opt-in via `llm.use_openai_api`, same retry/error contract as `LLMClient`.
- [x] Tasks 14–22 (v2) — launcher, composer, attachments, Chat/Code, tool calls, confined tools, agent loop with approvals, their UI, and the three builds.
- [x] Task 23 — the Code tools run in the app, so the LLM server can be on another PC.
- [ ] Task 2 — real tokenizer.
- [ ] Task 3 — real summarization on eviction.
- [ ] Task 5 — cap prompt length.
- [ ] Task 7 — sweep responses for dead clients *(optional)*.
- [x] `python -m unittest discover -s tests` green (664 tests, 30 skipped).
- [x] Web mode driven for real: two profiles, separate histories, separate
      `client_id`s in the queue, neither seeing the other's chats.
- [x] Two terminals, real model, a multi-turn conversation that demonstrably
      remembers earlier turns.
- [x] Kill the server mid-answer: the app shows an error with a retry, and the
      restarted server does not reprocess or lose the request.
- [ ] No key in any committed file. `grep -ri "sk-\|api_key.*[A-Za-z0-9]\{20\}" .`
      comes back clean. *(True as of the last check — re-verify before any
      future commit that touches `config.json`.)*

## What not to do

- **Do not put conversation history in a request.** It bloats the queue and
  hands the front end control of the model's context window.
- **Do not reintroduce a message-count cap** on the context. Twenty `hi`s is
  ~110 tokens and one pasted log is 60k; the count carries no information about
  what actually fits. This was already tried and reverted.
- **Do not add streaming** without agreement. One file in, one file out — a
  token stream has no representation in this contract, and adding it changes the
  message contract, the queue, and the front end at once.
- **Do not parse markdown in the front end.** The server sends typed blocks;
  the UI maps them to elements. That boundary is what keeps model output from
  becoming markup.
- **Do not rewrite `llm_client.py`'s transport** because the shape did not fit.
  Change the two adapter methods. If that is genuinely not enough, say why
  first.
- **Do not put authentication back into web mode** on your own judgement. It is
  open because the owner asked for it (Task 8). The JSON content-type check is
  not authentication and must stay.
- **Do not detect the transport by probing `window.pywebview`.** It is the one
  thing guaranteed absent at the moment that check would run inside the app.

## Where things live

| Question | File |
|---|---|
| What goes on the wire, and the heartbeat rules | `.github/skills/message-contract/SKILL.md` |
| The two run modes, web host/port, profiles | `README.md`, "Two modes" and "Profiles" |
| How the queue is safe | `.github/skills/folder-queue/SKILL.md` |
| How to wire the LLM, the model/mode picker | `.github/skills/llm-api/SKILL.md` |
| What a block is, how it renders, inline spans | `.github/skills/design-directives/SKILL.md` |
| Building the executables and the installer, and why each flag is there | `.github/skills/packaging/SKILL.md`, `packaging/build.py` |
| Code mode: the tools, the loop, Allow/Deny, tool calls on the wire | `app/tools.py`, `app/code_runner.py` and `server/agent.py` docstrings; message-contract skill, "Code turns: tool calls and results" |
| Why the context is bounded the way it is | `README.md`, "Compaction budgets tokens" |
| The original plan and phases | `PROJECT-PLAN.md` |
