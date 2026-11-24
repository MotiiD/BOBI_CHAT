# Skill: Packaging

## When to load

Any task that touches building, distributing, or debugging a PyInstaller
build of `app/` or `server/`, the installer, `packaging/`, or
`.vscode/tasks.json`.

---

## The three builds

All three are `packaging/build.py`, and each is a VS Code task in
`.vscode/tasks.json`. Run the tasks rather than retyping the commands; the
script already avoids every gotcha below.

| Task | Command | Output |
|---|---|---|
| `PyInstaller: Build App` / `Build Server` / `Build All` | `py -3.14 packaging/build.py onefile [app\|server\|all]` | `dist/app/BOBI.exe`, `dist/server/BOBI-SERVER.exe`, each with a copy of its source `config.json` |
| `PyInstaller: Build Folder` | `py -3.14 packaging/build.py folder` | `dist/BOBI/{app,server,queue,history}` -- runnable as is |
| `Installer: Build BOBI-Setup.exe` | `py -3.14 packaging/build.py installer` | The folder build, then `dist/installer/BOBI-Setup.exe` via NSIS (`packaging/installer.nsi`) |

The PyInstaller flags it uses, for reference:

```bash
--name BOBI --windowed --icon <abs>/pic/logo-rounded.ico \
  --paths app --paths contract --add-data "<abs>/app/web;web" app/main.py
--name BOBI-SERVER --console --icon <abs>/pic/logo-rounded.ico \
  --exclude-module openai --exclude-module httpx2 \
  --paths server --paths contract server/main.py
```

plus `--onefile` or `--onedir`, and `--distpath/--workpath/--specpath` under
`build/onefile/` or `build/onedir/`.

**Configs.** The one-file builds copy the developer's own `app/config.json` /
`server/config.json` beside the exe, as they always did. The folder build and
the installer ship cleaned copies (`clean_config()`): `client_id` is emptied
(each install generates its own on first run, so two installs never share
one) and `llm.api_key` is emptied (the key comes from the environment
variable `llm.api_key_env`).

**The installer** (NSIS 3, `makensis.exe` from `Program Files (x86)\NSIS`)
installs per user to `%LOCALAPPDATA%\Programs\BOBI` with
`RequestExecutionLevel user`. That is required, not a preference: BOBI writes
beside itself (`config.json` gets its `client_id`, and `queue\` and
`history\` are written constantly), and Program Files is read-only for a
normal user. On upgrade, program files are replaced, an existing
`config.json` is left alone, and `history\` is never touched. The uninstaller
asks before deleting chats; a silent uninstall (`/S`) keeps them.

The Components page chooses **BOBI app (agent)**, **LLM server**, or both
(the default; at least one is enforced in `.onSelChange`). Shortcuts,
`DisplayIcon` and the finish page's "Start BOBI" follow what was installed
(the server's shortcut is "BOBI Server"). A reinstall preselects what is on
disk; an unticked component that is already there is left in place.
`/COMPONENTS=app|server|both` sets it from the command line; any other value
aborts. An app-only install has no `..\server\BOBI-SERVER.exe`, so
`launcher.server_command` returns None and the launcher never tries to start
a server (`server_here: false`); an explicit `llm_server.path` that is
missing is still an error.

---

## Gotchas, each one found the hard way

### 1. `config.json` must never be bundled with `--add-data`

If it were, PyInstaller would freeze a snapshot of it into the archive.
`config.json` has to stay a real, separately-editable file the user can
change, and it has to persist a generated `client_id` between runs (`app/`)
or survive edits without a rebuild (`server/`). `build.py` copies it in after
every build (cleaned, for the folder build and the installer).

### 2. Each exe needs its **own folder**

Both `app/main.py` and `server/main.py` look for a file literally named
`config.json` next to themselves. Two exes in the same folder means the
second build's config silently overwrites the first's. `dist/app/` and
`dist/server/` (one-file), and `dist/BOBI/app/` and `dist/BOBI/server/`
(folder), exist as separate folders for exactly this reason.

### 3. `--paths` for both the entry script's own directory *and* `contract/`

PyInstaller's static analyzer does not automatically add the entry script's
own directory to its module search path the way running `python app/main.py`
does. Without `--paths app` (or `--paths server`), a plain
`from api import Api` (or `from context_store import ContextStore`, etc.)
comes back `missing module named api` in the build log and `ModuleNotFoundError`
at runtime — the build *succeeds* with this error only as a warning, so it is
easy to miss until you actually run the exe.

Same reasoning for `contract/queue_io.py`, imported via a runtime
`sys.path.insert` in `app/api.py` and `server/main.py`: the analyzer cannot
follow that at build time, so `--paths contract` is what actually gets it
bundled.

### 4. A custom `--specpath` breaks a relative `--add-data` source

`--add-data "app/web;web"` (a path relative to the repo root) resolves fine
with the default specpath, but combined with `--specpath build/app` it
resolves relative to the *specpath* instead, producing a nonsensical doubled
path (`build/app/app/web`) and failing with "Unable to find ... when adding
binary and data files." **Always pass an absolute path** for `--add-data`'s
source when using a custom `--specpath` (which the VS Code task does, to keep
`.spec` files out of the repo root). `${workspaceFolder}` in the task, or the
shell's own absolute-path expansion on the command line, both work.

### 5. Frozen path resolution splits into two, not one

`os.path.dirname(os.path.abspath(__file__))` — what both halves used before
packaging existed — means nothing once frozen. `app/main.py` defines two
separate helpers instead of one, because a `--onefile` build genuinely has
two different "here"s:

- **`_exe_dir()`** — `os.path.dirname(sys.executable)`. Always the real,
  persistent location of the `.exe` on disk. Used for `config.json`, because
  it has to survive between runs.
- **`_bundle_dir()`** — `sys._MEIPASS` when frozen (falling back to
  `_exe_dir()` if unset). In `--onefile` mode this is a **temp folder
  recreated on every launch** — used only for the read-only `web/` assets,
  never for anything that needs to persist.

In a `--onedir` build (the folder build) `_MEIPASS` is the `_internal\`
folder beside the exe -- PyInstaller 6's default `--contents-directory` --
and `web\` lives there. That is correct as long as `_bundle_dir()` keeps
reading `_MEIPASS` and never assumes "next to the exe". Keep the two helpers
separate regardless of which mode is in use.

`server/main.py` only ever deals with `config.json`, so it has just the one
helper (`_base_dir()`, same logic as `_exe_dir()`).

### 6. Deployment depth: `app/` and `server/` sit beside `queue/` and `history/`

`config.json`'s paths (`../queue/requests`, `../history`, etc.) are relative
to wherever it's placed. The folder build and the installer lay this out
themselves (`dist/BOBI/{app,server,queue,history}`). The one-file builds do
not: `dist/app/` placed as-is resolves `../queue` to `dist/queue`, so
whoever deploys a one-file exe must put it in an `app\` (or `server\`)
folder that is a **sibling of `queue/` and `history/`**, or edit the copied
`config.json`'s paths.

The launcher finds the server the same way: a frozen `BOBI.exe` starts
`..\server\BOBI-SERVER.exe` (`launcher.server_command`), unless
`llm_server.path` says otherwise.

### 7. `--icon` wants a `.ico`, and 256 is the ceiling

Point it at `pic/logo-rounded.ico`, which is **committed rather than generated
during the build**. PyInstaller can convert a `.png` on the fly, but only when
Pillow is installed — and Pillow is not a dependency of this project. Building
must not start requiring one.

An ICO directory entry stores each side in a **single byte**, so 512 cannot be
expressed; `logo-rounded-512.png` is downscaled into entries at
16/24/32/48/64/128/256 (the regeneration snippet is in `README.md`, "Brand
assets"). Windows picks per context — 16 for the title bar, 32 for the
taskbar, 256 for large tiles — so shipping only one size leaves the others to
be scaled badly by the OS.

To verify the icon actually landed rather than trusting the flag, look for the
ICO's own image bytes inside the built exe:

```python
ico = open("pic/logo-rounded.ico", "rb").read()
exe = open("dist/BOBI/app/BOBI.exe", "rb").read()   # or dist/app/BOBI.exe
print(ico[-14597:][:100] in exe)      # the 256px entry's first bytes
```

The Win32 `EnumResourceNamesW` route is the "proper" check and crashes CPython
3.14 in a callback — do not spend time on it.

### 8. `--onefile` vs `--onedir`

| | `--onefile` | `--onedir` |
|---|---|---|
| Output | One `.exe` | A folder (`.exe` + `_internal\`) |
| Startup | Self-extracts to a temp dir on **every** launch -- visibly slower, and **two processes** (a bootloader, then the real program as its child; see #11) | Instant -- nothing to extract, one process |
| Defender | Flagged most often (#13) | Seldom |
| Use when | Handing someone a single file matters more than anything else | Normally -- it is what the installer ships |

Both are built here: the one-file tasks, and the folder build (which the
installer wraps).

### 9. A `pip install openai` on the build machine adds ~32 MB to the server exe

`server/llm_client.py` imports `openai`/`httpx2` **lazily**, inside
`OpenAIClient.__init__`, specifically so a server whose config leaves
`use_openai_api` at its default (`false`) can run without either installed.
That laziness protects the *running* server, not the *build*: PyInstaller's
analyzer finds `import openai` by scanning the source with AST, not by
tracing which code paths actually execute, so if the package happens to be
importable in whichever environment runs PyInstaller, it gets bundled
whether or not anything in the config would ever reach it.

Measured on this repo: **8.4 MB without `openai` installed on the build
machine, 39.6 MB with it** — a real, non-obvious 4-5x jump depending purely on
what some earlier `pip install` left lying around in that Python environment,
not on anything in `server/config.json`. `packaging/build.py`'s
`build_server()` carries the fix for every build:

```
--exclude-module openai --exclude-module httpx2
```

Safe to leave in unconditionally -- harmless (PyInstaller has nothing to
exclude) when the package is not installed on the build machine, and it makes
the exe's size a property of `server/`'s actual code rather than an accident
of the build machine's site-packages. **Remove both flags only if you
deliberately want a self-contained exe that can do `use_openai_api: true`
without a separate Python + `pip install openai` on the machine it runs on**
-- that is a legitimate, different goal, just not the default one.

### 10. Running the wrong Python

If more than one Python install exists on a machine, `pip install <pkg>`
and `pyinstaller` on `PATH` can silently resolve to *different* interpreters
— a package installed for one is invisible to the other, and the build
succeeds anyway (PyInstaller just omits what it can't find, again only as a
warning). The build machine has three: 3.15 is `python` on PATH and has
**neither PyInstaller nor pywebview**; 3.14 has both. That is why every task
runs `py -3.14 packaging/build.py`, and `build.py` refuses to start
(`check_tools()`) in a Python that is missing either.

### 11. A one-file exe is two processes -- stop the tree, not the process

A `--onefile` BOBI-SERVER.exe is a bootloader whose **child** is the real
server: the heartbeat carries the child's pid, and ending the bootloader
alone leaves the child serving the queue. Found by packaging -- closing BOBI
"stopped" the server it had started and the server kept running.
`launcher.LlmServer.stop()` therefore lists the process's descendants first,
then `taskkill /F /T`, and clears the heartbeat if any of those pids wrote it
(`test_stop_ends_the_whole_tree_and_clears_the_childs_heartbeat`).

### 12. The regex search needs `freeze_support()`

Code mode's regex search runs in a `multiprocessing` "spawn" child so a
catastrophic pattern can be killed (`app/tools.py`). The tools run in the
APP (Task 23), so frozen, that child is `BOBI.exe` started again;
`multiprocessing.freeze_support()` at the top of `app/main.py`'s `__main__`
block is what makes it run the search instead of opening a second BOBI
window. (Before Task 23 the tools ran in the server, and the call was in
`server/main.py`; there it was verified in both build kinds -- a
backtracking pattern stopped after 10 s and the turn carried on. Re-check it
in a packaged app build.)

### 13. Windows Defender and `Bearfoos.B!ml`

Defender's machine-learning check quarantined a freshly built, unsigned
one-file `BOBI.exe` as `Trojan:Win32/Bearfoos.B!ml` (the build before it, of
nearly the same code, passed). It is a false positive on the one-file
format: a bootloader that unpacks a compressed program into Temp and runs it
looks like a dropper. The folder build was not flagged.

- Prefer the folder build or the installer.
- For other people's machines, **sign** both exes and `BOBI-Setup.exe`
  (`signtool`, with a certificate from IT, a commercial one, or Microsoft
  Trusted Signing). Nothing else reliably prevents it.
- A quarantined build: check `Get-MpThreatDetection`, then report it at
  microsoft.com/wdsi/filesubmission. Do not weaken Defender to get a build
  through.

### 14. NSIS installs per user, and never overwrites a config

`installer.nsi` installs to `%LOCALAPPDATA%\Programs\BOBI` with
`RequestExecutionLevel user`: BOBI writes beside itself, and Program Files is
read-only for a normal user. Each `config.json` is installed with
`SetOverwrite off`, so an upgrade keeps the user's `client_id`, model and
settings; `history\` is never in the payload. Test an installer with `/S
/D=<temp folder>` rather than installing over a real copy -- and back up
`HKCU\Software\BOBI` and the BOBI uninstall key first: a test install takes
them over, and its uninstall deletes them (and the Start menu / desktop
shortcuts) even if another copy is installed elsewhere.

---

## Debugging a build that fails silently

- `--windowed` builds have no console — a `sys.exit("message")` shows
  **nothing** on screen, just a window that never appears. This is why both
  `app/main.py` and `server/main.py` route every fatal startup error through
  `log_line()` first (writes `app.log` / `server.log` next to the exe) and,
  for the windowed app specifically, a native `MessageBoxW` (see
  `_fatal()` in `app/main.py`). If a built exe seems to do nothing at all,
  check `app.log` next to it before assuming the build itself is broken.
- Check `build/onefile/<app|server>/<name>/warn-<name>.txt` (or
  `build/onedir/...`) after any build for
  `missing module named ...` lines — most are genuinely optional
  (platform-specific stdlib branches never hit on Windows), but one naming a
  file that actually exists in this repo (`api`, `queue_io`, `context_store`,
  `agent`, `tools`, ...) means gotcha #3. The two `pycparser.lextab` /
  `yacctab` hidden-import warnings in the app build are pywebview's, and
  harmless.
- A build that finished but whose exe "disappeared" was probably quarantined:
  `Get-MpThreatDetection` (#13).
