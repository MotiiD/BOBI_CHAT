# BOBI-BOT

A two-part desktop system: a web-based chatbot app and an LLM server, connected
by a folder-based message queue. Two processes, no web framework, no database,
no message broker — the queue is a folder and the protocol is JSON files.

The LLM client is written and tested but not pointed at anything yet, so out of
the box the server answers with a stub. See
[Connecting a real LLM](#connecting-a-real-llm).

**Continuing this project?** [`HANDOFF.md`](HANDOFF.md) is the remaining work,
in order, with the definition of done for each task.

## Quick start

### 1. Install PyWebview

```
pip install pywebview
```

That is the only dependency. Everything else is the standard library.

### 2. Start the server

```
python server/main.py
```

It watches `queue/requests/`, writes to `queue/responses/`, and prints on
startup whether it is talking to a real model or answering with the stub.

### 3. Launch the app (second terminal)

```
python app/main.py
```

On first launch a `client_id` is generated and saved into `app/config.json`, so
responses are routed to the right window and sessions stay separate per client.

### The launcher

With `"launcher": true` (the shipped default), BOBI opens a small window first
and asks how to run this time:

- **Local agent** — the chat window on this PC.
- **Web server** — the chat UI for browsers on the network, at `web.host:web.port`.

Tick one or both. The last choice is remembered in `app/launcher.json`. With
**Web server** alone, the launcher stays open as the server's status panel
(its address, **Open in browser**, **Stop server**); closing it stops the
server. With both, the chat window opens and the web server keeps running
until the chat window closes.

The launcher also checks the LLM server's heartbeat and starts it if it is
not running: `server/main.py` from source, `../server/BOBI-SERVER.exe` from a
packaged build. A server the launcher started is stopped again when BOBI
exits; one that was already running is left alone.

```jsonc
{
  "launcher": true,
  "llm_server": {
    "auto_start": true,     // false = never start it, just show its status
    "path": "",             // override where the server is, relative to app/
    "show_console": false   // true = give it its own console window
  }
}
```

If the server cannot be started, the launcher says why and offers **Start
without the LLM server**. The chat shows "server offline" until one appears.
A port already in use (another copy of BOBI) is reported in the launcher
rather than ending the program.

### Two modes without the launcher

With `"launcher": false` (or absent), `web_mode` in `app/config.json` decides
what `app/main.py` starts, with no questions asked. They are exclusive: one
process is either a window or a server, never both.

| | `"web_mode": false` | `"web_mode": true` |
|---|---|---|
| What opens | A desktop window on this PC | Nothing — an HTTP server |
| Who can use it | Whoever is at the machine | Any device that can reach `host:port` |
| Transport | pywebview's `js_api` bridge | `POST /api/<method>` as JSON |
| History | One, read straight from `history/` | One **per profile**, in `history/<profile-id>/` |
| Profiles | No — a window has one user | Yes, chosen on first visit |
| Stops with | Closing the window | Ctrl+C |

```jsonc
{
  "web_mode": true,
  "web": { "host": "0.0.0.0", "port": 8765 }   // 0.0.0.0 = every interface
}
```

It must be a real boolean. The string `"false"` is *true* in Python, and
serving the network because of a stray pair of quotes is not a failure anyone
would think to look for, so anything that is not `true`/`false` is refused at
startup with a message rather than guessed at. Omitting the key entirely means
the window — never the server.

Put a specific address in `host` to bind one interface, or `127.0.0.1` to keep
it on this machine. The port actually bound is printed on startup, which
matters if you set `0` and let the OS choose.

**Web mode is unauthenticated by design.** Anyone who can reach the port can
use it, read the profiles' chats and spend LLM calls. Put it on a network where
that is what you want. The one check that remains is that `/api/` requires a
JSON content type, which keeps a random website you happen to be visiting from
making your own browser POST to it.

### Profiles (web mode only)

The desktop window has one user by definition, and reads its chats straight
out of `history/` using the `client_id` from its config. A server on the
network does not, so the first thing a browser sees is a picker: choose an
existing profile or create one. Each profile is a separate history folder and
its own `client_id`, which is what keeps two people's chats — and the replies
coming back through the queue — from mixing. The choice is remembered per
browser; "Switch" in the sidebar changes it.

The two live in the same tree without seeing each other. `profiles.json` and
the per-profile folders are not session files, so the window ignores them; the
window's own transcripts sit in the root, which is nobody's profile. Running
one mode does not disturb the other's history.

```
history/
  <session-id>.json                 the window's own chats
  profiles.json                     the registry (web mode)
  <profile-id>/<session-id>.json    that profile's chats
```

There is deliberately **no way to create or choose a profile from the desktop
window.** It has one user, it reads `history/` directly, and that is the whole
of its logic.

## Features

**Chat**
- Typed response blocks: paragraphs, headings, callouts, code blocks with a
  copy button and language label, dividers.
- Inline **bold** and `code` within a paragraph, heading, or callout — sent as
  styled spans, not markup, so the front end still never parses text.
- A model picker and a mode picker (Default, Code, Explain, ... — whatever
  `server/config.json` defines) in the row under the message box. Retry
  resends under the same model and mode the turn was originally sent with.
- **Attach text and code files** — with the **+** button or by dragging them
  onto the chat — in both the desktop window and web mode. Up to 10 files per
  message, 10 MB each and 20 MB together; images, PDFs and other binary files are refused with a
  reason. The model sees each file after your message, trimmed to fit the
  context budget (and says so under the answer when it had to trim). Retry and
  Edit send the same files again.
- **Chat and Code** (desktop window only). A slider at the top of the sidebar
  switches between two kinds of session; each lists its own. A Code session
  works in a folder on this computer: pick it under the message box (recent
  folders, or **Choose a folder…** for the system dialog). Ctrl+1 / Ctrl+2
  switch modes. Web mode is Chat only — a browser on the network never gets
  to choose a folder on this machine. In a Code session the model can list,
  read and search the folder on its own; writing a file, editing one, or
  running a command waits for your **Allow** (it shows you the exact diff or
  command first). The tools run in the app, on this computer, so the LLM
  server can be on another one: it relays the model's calls and never sees
  the folder's path, only its name. A command shows its output live while it
  runs, with a **Stop** button that ends it at once (the model gets what it
  printed, and carries on); the Stop under the message box ends the whole
  turn, the running command included. Commands see PATH as a new Command
  Prompt would -- a program installed after BOBI started is found. At the step
  limit the model sums up what it did instead of failing, and a turn that
  ends early (Stop, an error) leaves a note in the model's memory of what had
  already run. Settings live under `agent` in
  `server/config.json`: `max_steps` (25), `budget_tokens` (64000) and an
  optional `system_prompt` (`{folder}`, `{os}` and `{shell}` are filled in
  from the app's computer).
- Right-to-left languages (Hebrew, Arabic) lay out correctly — the composer,
  bubbles, and rendered blocks all pick direction per-message rather than
  assuming left-to-right.
- A thinking indicator with a live elapsed-time counter, so a slow model looks
  slow rather than broken.
- Failed turns render as an error box with a **Retry** button that resends the
  same prompt and removes the dead end from the transcript.
- **Edit an earlier question** and ask it again from that point. Hovering any
  message you sent reveals an Edit control; saving a rewrite drops that turn
  and everything after it from *both* context windows, so the model answers
  the new wording without still remembering the old one and its own replies
  to it. The editor says how many messages the change will remove before you
  commit to it.
- Copy any reply as plain text.
- Timestamps on every turn.

**Sessions**
- Sidebar of all conversations, most recently updated first, with a preview of
  the last message.
- Search across titles and message text.
- Rename (double-click or the pencil on the row) and delete (the ✕ beside
  it). The delete controls are always visible rather than hover-only, so they
  can be reached on a touch screen, and deleting asks first — naming the chat
  and counting what is in it, since a row shows a title but not how much
  conversation is behind it.
- Auto-titled from your first message; a title you choose is never overwritten.
- Full history persists in `history/` and survives restarts.

**Knowing what is going on**
- A status dot showing whether the server is running, and whether it is using a
  real model or the stub — the two failure modes look identical otherwise.
- A context meter in the top bar showing how much of the token budget the
  conversation is using, turning amber then red as it fills.
- Requests that nothing answers time out client-side instead of spinning
  forever.

**Interface**
- Dark and light themes, remembered between launches. The sidebar wordmark
  ships in two versions and swaps with the theme — white artwork on the dark
  sidebar, black on the light one.
- **Web mode renders at 110%** by default. A browser on the network is usually
  further from the reader than the desktop window is — a phone at arm’s
  length, a laptop across the room — and the type sizes were chosen for a
  window you are sitting at. The desktop window is unchanged at 100%. It is a
  CSS `zoom`, so the layout scales rather than a finished layout being
  stretched, and the viewer can still zoom on top of it in the browser.
- Auto-growing composer; Enter sends, Shift+Enter adds a line.
- Ctrl+N for a new chat, Ctrl+K to focus search.
- Scroll-to-bottom hint that appears only when you have scrolled away, and
  auto-scroll that does not fight you when you are reading back.

## How it works — two context windows

The system keeps **two separate conversation contexts**, owned by different
halves. They are not the same object and must not be merged:

| | Context 1: App <-> Server | Context 2: Server <-> LLM |
|---|---|---|
| **Owner** | App | Server |
| **Purpose** | Display transcript the user reads | `messages` array sent to the LLM |
| **Bounded?** | No — full history, forever | Yes — compacted to fit the token limit |
| **System prompt?** | No | Yes (user never sees it) |
| **Stored in** | `history/<session_id>.json` | `server/context/<session_id>.json` |

The request on the wire stays tiny — just `session_id` + `prompt`. The server
**rehydrates** context 2 from its own store, keyed by `session_id`. The app never
sends conversation history across the queue.

```
App                                    Server
 |                                      |
 |-- send_prompt() -------------------> queue/requests/<id>.json
 |   {request_id, client_id,            |   (small: no history)
 |    session_id, prompt}               |
 |                                      |-- claim -> queue/processing/
 |                                      |-- load context/<session_id>.json  <-- window 2
 |                                      |-- append user turn, compact
 |                                      |-- call LLM(system + messages)
 |                                      |-- parse reply into typed blocks
 |                                      |-- append reply, save context
 |                                      \-- write -> queue/responses/<id>.json
 |                                            (copies back client_id + session_id)
 \-- poll_response() <-----------------/
 |-- match on client_id + request_id
 |-- render blocks in the chat UI
 \-- append to history/<session_id>.json  <-- window 1
```

**Why split them?** Window 1 must stay complete so the sidebar can replay any
conversation verbatim. Window 2 must stay *small* so it fits the model's context
limit.

A failed LLM call keeps the user turn and discards the assistant turn. Storing
the error text as the model's reply would feed it back on every later turn as
though the model had actually said it.

### Compaction budgets tokens, not messages

The unit matters. Capping at "the last N messages" fails in both directions:

- Twenty `hi` turns is about 110 tokens. Evicting there throws away 99.9% of a
  200k window for no reason.
- Two pasted stack traces is two messages but can be 60k tokens. A message cap
  never fires, and the API rejects the request.

So `ContextStore.compact` (`server/context_store.py`) budgets tokens:

1. **Reserve output room.** The budget covers the prompt *and* the reply. The
   reply has not been generated yet, so `reserve_output_tokens` is subtracted up
   front — otherwise the model runs out of room mid-sentence.
2. **Pin the system prompt.** It is charged against the budget but never evicted.
3. **Truncate an oversized single message** rather than evicting the entire
   conversation around it. A pasted log gets a `...[truncated]` marker.
4. **Evict oldest-first**, walking newest → oldest and keeping what fits.
5. **Summarize what was evicted** instead of dropping it silently, so the model
   still knows the earlier turns happened. `_absorb_into_summary` currently keeps
   a deterministic topic trail; it is the one method to replace with a real
   summarization call once the LLM is wired up.
6. **Never open on an assistant turn** — most chat APIs reject that.

Eviction feeds the summary, which enlarges the system prompt, which shrinks the
budget again — so compaction repeats until it settles. The summary has its own
cap (a fraction of the budget) to make that loop converge.

Token counting lives in `estimate_tokens`, deliberately conservative and
script-aware (Hebrew, Cyrillic and CJK pack fewer characters per token than
Latin). It is the only place to change when swapping in the provider's real
tokenizer.

Tune it in `server/config.json`:

```json
{
  "system_prompt": "You are a helpful assistant.",
  "context_budget_tokens": 8000,
  "reserve_output_tokens": 1024
}
```

`context_budget_tokens` should be the model's context limit (or whatever slice
of it you want to spend); `reserve_output_tokens` should be at least the largest
reply you expect.

## Connecting a real LLM

`server/llm_client.py` is complete: connection handling, separate connect and
read timeouts, retry with backoff, `Retry-After`, error classification, and key
redaction. What it cannot know is your API's request and response *shape*, so
that is isolated in two methods marked `ADAPTER`:

| Method | What to change it to |
|---|---|
| `build_payload(messages)` | The body your API expects |
| `extract_text(payload)` | How to read the reply out of the response |

Plus `build_headers()` if the auth scheme is not `Authorization: Bearer`.

The defaults already match the OpenAI-style `/v1/chat/completions` shape, which
vLLM, LM Studio, TGI, LiteLLM and Azure OpenAI all speak — if yours is one of
those, only the config changes.

Then fill in the `llm` block of `server/config.json`:

```jsonc
"llm": {
  "enabled": true,
  "use_openai_api": false,       // true sends through the `openai` package instead
  "endpoint": "http://llm.internal.example:8000/v1/chat/completions",
  "model": "the-model-name",
  "api_key": "",                 // leave empty
  "api_key_env": "LLM_API_KEY",  // key is read from this environment variable
  "temperature": 0.7,
  "max_tokens": 1024,
  "connect_timeout": 10,
  "read_timeout": 120,
  "max_retries": 3,
  "backoff_seconds": 1.0,
  "verify_tls": true,
  "extra_headers": {}
}
```

`endpoint` is the full URL including the path. Leave `api_key` empty and set the
environment variable instead — a key in `config.json` is a key in the repo.

Until `enabled` is true and `endpoint` is filled in, `make_client()` returns
`None` and the server answers with the stub. That is deliberate: a fresh clone
runs end-to-end, and every test except the client's own runs without a model.

### Regular request, or the `openai` package?

`use_openai_api` picks the transport, not the wire shape — both clients speak
the same OpenAI Chat Completions request either way; the default one just
builds it by hand.

| | `false` (default) | `true` |
|---|---|---|
| Sends the request via | `http.client`, standard library, no install | the official `openai` package |
| Needs installed | nothing beyond `pywebview` | `pip install openai` |
| The two `ADAPTER` methods (below) | apply | **do not** — the SDK always sends/expects the strict OpenAI shape |

Leave it `false` unless you have a specific reason to want the real client —
an endpoint that behaves differently for the SDK's own user agent, say, or
simply preferring to depend on it. It is not installed by
`requirements.txt`, on purpose: a config that never turns this on must still
run the server on a bare Python install, same as before this option existed.
`make_client()` raises a clear, one-line error at startup — not a stack trace
mid-conversation — if it is on and the package is missing, or if the value is
anything other than a real `true`/`false`.

The full implementation contract — including worked examples for Ollama,
Anthropic-style and single-prompt APIs, the retry rules and what not to touch —
is in [`.github/skills/llm-api/SKILL.md`](.github/skills/llm-api/SKILL.md).

### Retry rules

Retried: connection failures, 429, and 5xx. Not retried: read timeouts (the
model being slow is not transient, and retrying doubles the user's wait), 4xx
other than 429, and auth failures. `Retry-After` is honoured, capped at 30s.
The same rules apply whichever client is sending the request — retries,
backoff and error classification are owned by this project either way, never
handed off to the `openai` package's own (it is constructed with its retries
disabled for exactly this reason).

## Identity model

| ID | Scope | Lifetime | Generated |
|---|---|---|---|
| `client_id` | One app **install folder** (app mode) or one **profile** (web mode) | Persistent | `uuid4()` on first run into `app/config.json`; in web mode the profile's own id |
| `profile_id` | One person in web mode | Persistent | `uuid4()` on create, listed in `history/profiles.json` |
| `session_id` | One conversation | Persistent | `uuid4()` on new chat |
| `request_id` | One turn | Seconds | `uuid4()` per prompt |

In app mode `client_id` is **per install folder — not per PC and not per
session.** Copying the `app/` folder clones the id; two windows launched from
the same folder share both the id and `history/`, so they will compete over the
same session files. For a per-PC identity, derive it from the machine or store
the config in `%APPDATA%`.

In web mode the profile's id *is* the `client_id` it sends. Nothing in the
queue protocol had to change for profiles to work: the server already echoes
`client_id` back on every response, and each `Api` already ignored replies that
were not its own. A profile is simply another client.

**Safety:** every JSON write goes to a `.tmp` file first, then is atomically
renamed, so no half-written file is ever read. Routing is decided by the
`client_id` and `request_id` *inside* the JSON, never by the filename, and the
app skips any response that is not its own — leaving it on disk rather than
deleting another instance's mail.

Model output reaches the DOM through `textContent`, never `innerHTML`, and the
front end never parses markdown — the server sends typed blocks and the UI only
maps them to elements.

## Run the tests

```
python -m unittest discover -s tests -v
```

688 tests (30 skipped where `openai` is not installed, plus a few
POSIX-only cases on Windows), standard library only, no network access
required.

| File | Covers |
|---|---|
| `test_routing.py` | Response routing, foreign `client_id` rejection, session auto-creation, history persistence, multi-session isolation |
| `test_context.py` | Token estimation, the token budget (including the regression test that twenty short turns are *not* evicted), output reservation, oversized-message truncation, summarization-on-eviction, UTF-8 round-tripping, and an end-to-end proof that the two windows diverge |
| `test_llm_client.py` | The HTTP client against a real local server: happy path, retry and backoff, `Retry-After`, timeouts that must not retry, malformed bodies, and that the API key never appears in an error |
| `test_blocks.py` | Text-to-blocks parsing: fences, headings, dividers, callout styles, unclosed fences, inline `**bold**`/`` `code` `` spans |
| `test_server.py` | Request handling: blocks in the response, both turns reaching the context, usage reporting, that a failed call does not poison the context, recovery of requests abandoned by a crashed run, model/mode selection and fallback |
| `test_app_features.py` | Server status (including the grace window that keeps one late heartbeat from reading as an outage), rename, delete, retry, editing an earlier question (including that a queue failure leaves the conversation intact and that a late answer to the replaced turn is discarded), client-side request expiry, and answers that arrive while the app is closed |
| `test_remote_server.py` | Web mode as a server: static files, path-escape refusal, the method allowlist, profile routing and isolation, and that a body of arbitrary bytes is a clean 400 rather than a dropped connection |
| `test_profiles.py` | The profile registry: creation rules, persistence, a corrupt index, and one `Api` (with its own history and `client_id`) per profile |
| `test_end_to_end.py` | Starts the real `server/main.py` process against a temporary queue and drives it through the app's own bridge -- a chat turn, an attached file, and a whole Code turn (a scripted model over HTTP, the calls relayed to the app, a card, Allow, the file written by the app, and no folder path ever reaching the model) |
| `test_launcher.py` | The startup window's logic: heartbeat freshness, finding and starting the LLM server, stopping only the one it started (whole process tree), the remembered choice |
| `test_attachments.py` | Attaching files: what counts as text, size and count limits, the shared staging budget, what the request and the transcript carry, Retry/Edit/Delete |
| `test_code_mode.py` | Chat/Code sessions, the folder a Code session works in, recent folders, what a Code request carries (the folder's name, never its path) |
| `test_tools.py` | The Code tools and their confinement to the folder -- every security-review finding is a test here |
| `test_code_runner.py` | Running a Code turn's tool calls in the app: steps, Allow/Deny, a file changed while waiting, Stop, a new message, restart mid-batch, bad calls, the server's tool list matching the app's |
| `test_agent.py` | The server's Code loop: relaying tool calls, accepting only the awaited results, their order and caps, the step limit, failures |

`test_end_to_end.py` is the one that catches what unit tests structurally
cannot: a config key read but never written, an import that only resolves from
the right directory, a heartbeat never stamped. If it passes, a fresh clone
works.

## Packaging

Three kinds of Windows build, all from `packaging/build.py` and all available
as VS Code tasks (`Terminal → Run Task`):

| Task | Command | Output | Use it for |
|---|---|---|---|
| `PyInstaller: Build App` / `Build Server` / `Build All` | `py -3.14 packaging/build.py onefile [app\|server\|all]` | `dist/app/BOBI.exe`, `dist/server/BOBI-SERVER.exe` + their `config.json` | One file each. Slower to start, and the build most often flagged by Windows Defender (below) |
| `PyInstaller: Build Folder` | `py -3.14 packaging/build.py folder` | `dist/BOBI/` -- `app/`, `server/`, `queue/`, `history/` | **Recommended.** Ready to run: copy the folder anywhere, start `app\BOBI.exe` |
| `Installer: Build BOBI-Setup.exe` | `py -3.14 packaging/build.py installer` | `dist/installer/BOBI-Setup.exe` | Giving BOBI to someone: installs the folder build per user (no admin), with Start menu / desktop shortcuts and an uninstaller |

Build with the Python that has **PyInstaller and pywebview** (`py -3.14` on
the machine this was built on; `build.py` says so if they are missing). The
installer also needs [NSIS](https://nsis.sourceforge.io) (`makensis.exe`).

- **The folder build and the installer ship clean configs**: no `client_id`
  (each install makes its own on first run) and no API key (set the
  environment variable named by `llm.api_key_env`, `LLM_API_KEY` by default).
  The one-file tasks copy your own `config.json` files, as they always did.
- **The installer keeps what is yours on an upgrade**: program files are
  replaced, an existing `config.json` is not, `history\` is never touched, and
  uninstalling asks before deleting chats. It installs to
  `%LOCALAPPDATA%\Programs\BOBI` because BOBI writes beside itself (its
  config, `queue\`, `history\`), which Program Files would not allow.
- **The installer asks what to install**: **BOBI app (agent)**, **LLM
  server**, or both (the default). For one computer, take both. For two,
  install the app on the computer you work on and the server on the other,
  and point both `config.json` files at one shared queue folder. An app
  installed without a server does not try to start one; its launcher shows
  "not installed here" and waits for the other computer's server heartbeat.
  On a reinstall the page starts with what is already installed; unticking
  something already there leaves it in place. Scripted installs:
  `BOBI-Setup.exe /S /COMPONENTS=app|server|both`.
- **Deployment layout:** each `config.json` points at `../queue` and
  `../history`, so `app\` and `server\` must sit side by side with those two
  folders -- exactly what `dist/BOBI/` and the installer lay out. A one-file
  build copied somewhere needs the same layout around it.

### Windows Defender

A brand-new, **unsigned one-file** PyInstaller exe is often flagged by
Defender's machine-learning check (it reported `Trojan:Win32/Bearfoos.B!ml`
on a test build of `BOBI.exe` here). It is a false positive: a one-file exe
unpacks itself to a temp folder on every start, which is what self-extracting
malware also does. In practice:

| | Flagged? |
|---|---|
| Running from Python (`py -3.14 app\main.py`) | Never -- there is no new exe |
| Folder build / installer, **signed** with a code-signing certificate | Very rarely |
| Folder build / installer, unsigned | Seldom (not on this machine so far), but every rebuild is judged anew |
| One-file build, unsigned | Most often |

To give BOBI to other people, sign the folder build's two exes and the
installer (a certificate from IT, a commercial one, or Microsoft's Trusted
Signing). A wrongly flagged build can also be reported at
microsoft.com/wdsi/filesubmission.

### Brand assets

`pic/` holds the originals; `app/web/assets/` holds the copies the UI actually
loads, and `pic/logo-rounded.ico` is what both `--icon` flags point at.

| File | Used by | Notes |
|---|---|---|
| `app/web/assets/bobi-logo-white.png` | The sidebar wordmark, dark theme | 532×190, transparent background. Both wordmarks are always loaded and the theme picks one in CSS, so switching theme never waits on a download and the right mark is painted on the first frame |
| `app/web/assets/bobi-logo-black.png` | The sidebar wordmark, light theme | The same artwork in black. Neither file is tinted or filtered in CSS — a knocked-out logo loses the weight the artwork was drawn with |
| `app/web/assets/favicon-rounded-64.ico` | Browser tab in web mode | |
| `app/web/assets/logo-rounded-512.png` | `apple-touch-icon` — web mode saved to a phone's home screen | |
| `pic/logo-rounded.ico` | Both executables' `--icon` | Generated from `logo-rounded-512.png` at 16/24/32/48/64/128/256 |

The `.ico` is **committed, not generated at build time.** Deriving it needs
Pillow, and the standing rule is that this project builds with the standard
library plus PyWebview. If you replace the logo, regenerate it once by hand:

```python
from PIL import Image
Image.open("pic/logo-rounded-512.png").convert("RGBA").save(
    "pic/logo-rounded.ico",
    sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])
```

256 is the ceiling: an ICO directory entry stores each side in a single byte,
so 512 has no representation in the format at all.

See `.github/skills/packaging/SKILL.md` for the gotchas that made each of
those flags necessary (a bare `--add-data` doesn't survive a custom
`--specpath`, PyInstaller doesn't add the entry script's own directory to its
import search path, frozen path resolution needs two different answers for
"where am I" depending on whether it's `config.json` or a bundled asset being
looked up, and more).

## Project structure

```
app/                  Chat app -- a desktop window and/or a web server
  main.py             Entry point (config, launcher or mode), fatal-error logging
  launcher.py         The startup window: Local agent / Web server, starts the LLM server
  api.py              The methods both transports call: sessions, send/poll, status,
                      attachments, Chat/Code sessions and folders, Allow/Deny
  code_runner.py      Code mode: runs the model's tool calls here, asks before changes
  tools.py            Code mode: the tools, confined to the chosen folder
  remote_server.py    Web mode: static files + /api/ over HTTP
  profiles.py         Web mode: one history and one client_id per person
  config.json         App config (launcher, dirs, client_id, llm_server, web)
  web/                UI -- index.html/app.js/style.css, launcher.html/js/css
contract/             Shared code imported by BOTH halves
  queue_io.py         Atomic write / claim / read -- the rule that must not drift
server/               Queue watcher
  main.py             Entry point, poll loop, heartbeat, request handling
  agent.py            Code mode: the model loop; relays tool calls to the app
  tool_specs.py       Code mode: the tool definitions offered to the model
  attachments.py      Attached files -> the user message, within a budget
  context_store.py    Context window 2: the LLM conversation context
  llm_client.py       HTTP client for the LLM (ADAPTER methods to fill in)
  blocks.py           Raw reply text -> typed UI blocks (+ inline spans)
  config.json         Server config (dirs, prompt, modes, budgets, llm, agent)
  context/            Per-session LLM context and paused Code turns (server-owned)
queue/                Folder-based message queue
  requests/           App drops request JSON here
  processing/         Server claims requests here while working
  responses/          Server drops response JSON here
  server.status.json  Server heartbeat -- also carries the model/mode lists
packaging/            build.py (all three builds) and installer.nsi (NSIS)
dist/, build/         Build output and scratch (gitignored; see "Packaging")
history/              Session history (one JSON file per session)
tests/                688 tests
.vscode/tasks.json    Build tasks: one-file, folder, installer
.github/skills/       Implementation contracts (message shapes, queue rules,
                      LLM adapter, block rendering, packaging, planning)
```

`server/main.py` accepts a config path as its first argument, so a second server
can run against a different queue:

```
python server/main.py /path/to/other-config.json
```

## Runtime data

`history/`, `server/context/`, `queue/**/*.json` and `queue/server.status.json`
are runtime state, not source. They are safe to delete — doing so clears the
conversations — and should not be committed (see `.gitignore`).

`app.log` and `server.log` (written next to `config.json` — see `_fatal()` in
either `main.py`) are the same: local diagnostic output, safe to delete, not
committed. `dist/` and `build/` are PyInstaller output — see "Packaging"
above — regenerated on demand and also not committed.
