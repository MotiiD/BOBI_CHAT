# Skill: Packaging

## When to load

Any task that touches building, distributing, or debugging a PyInstaller
build of `app/` or `server/`, or that edits `.vscode/tasks.json`.

---

## The two builds

```bash
python -m PyInstaller --name BOBI --onefile --windowed \
  --icon "<absolute-path-to-repo>/pic/logo-rounded.ico" \
  --paths app --paths contract \
  --add-data "<absolute-path-to-repo>/app/web;web" \
  --distpath dist/app --workpath build/app --specpath build/app \
  app/main.py

python -m PyInstaller --name BOBI-SERVER --onefile --console \
  --icon "<absolute-path-to-repo>/pic/logo-rounded.ico" \
  --exclude-module openai --exclude-module httpx2 \
  --paths server --paths contract \
  --distpath dist/server --workpath build/server --specpath build/server \
  server/main.py
```

Both are wired up as VS Code tasks in `.vscode/tasks.json`
(`PyInstaller: Build App` / `Build Server` / `Build All`). Prefer running
those over retyping the command -- they already avoid every gotcha below.

After each build, **copy the matching config in by hand** — it is
deliberately not part of either command:

```bash
cp app/config.json dist/app/config.json
cp server/config.json dist/server/config.json
```

---

## Gotchas, each one found the hard way

### 1. `config.json` must never be bundled with `--add-data`

If it were, PyInstaller would freeze a snapshot of it into the archive.
`config.json` has to stay a real, separately-editable file the user can
change, and it has to persist a generated `client_id` between runs (`app/`)
or survive edits without a rebuild (`server/`). Copy it in after the build,
every time — a stale copy left over from a previous build is a common way to
"fix" a config change and have it silently not apply.

### 2. Each exe needs its **own folder**

Both `app/main.py` and `server/main.py` look for a file literally named
`config.json` next to themselves. Two exes in the same folder means the
second build's config silently overwrites the first's. `dist/app/` and
`dist/server/` exist as separate folders for exactly this reason — do not
collapse them into one `dist/`.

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

In a `--onedir` build these two happen to be the same folder (nothing is
extracted to a temp dir), which is exactly the kind of coincidence that lets
a bug hide until someone switches build modes. Keep the two helpers separate
regardless of which mode is currently in use.

`server/main.py` only ever deals with `config.json`, so it has just the one
helper (`_base_dir()`, same logic as `_exe_dir()`).

### 6. Deployment depth: the built folder must sit where `app/`/`server/` sit now

`config.json`'s paths (`../queue/requests`, `../history`, etc.) are relative
to wherever it's placed. `dist/app/` and `dist/server/` are two levels under
the repo root; placed there as-is, `../queue` resolves to `dist/queue`, which
does not exist. Whoever deploys the built exe needs to move `dist/app/` (or
`dist/server/`) so it sits as a **sibling of `queue/` and `history/`** — the
same depth `app/` and `server/` occupy in the source tree — or edit the
copied `config.json`'s paths to match wherever it actually ends up.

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
exe = open("dist/app/BOBI.exe", "rb").read()
print(ico[-14597:][:100] in exe)      # the 256px entry's first bytes
```

The Win32 `EnumResourceNamesW` route is the "proper" check and crashes CPython
3.14 in a callback — do not spend time on it.

### 8. `--onefile` vs `--onedir`

| | `--onefile` | `--onedir` |
|---|---|---|
| Output | One `.exe` | A folder (`.exe` + DLLs + data) |
| Startup | Self-extracts to a temp dir on **every** launch — visibly slower, briefly shows two processes (a launcher stub, then the real one) | Instant — nothing to extract |
| Use when | Handing someone a single file matters more than startup time | Speed matters more, or you're iterating on a build |

Both are used here (`--onefile` for both current builds), but if a future
change trades one for the other, re-check gotcha #5 — `--onedir` built with
the default `--contents-directory` puts data files in an `_internal/`
subfolder rather than next to the exe, which changes what `_bundle_dir()`
needs to return.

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
not on anything in `server/config.json`. The build command's own
`.vscode/tasks.json` "PyInstaller: Build Server" task carries the fix:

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
warning). If a frozen exe raises `ModuleNotFoundError` for something you know
is installed, run the build via `python -m PyInstaller ...` rather than the
bare `pyinstaller` command — that guarantees the same interpreter that has
your packages is the one doing the freezing.

---

## Debugging a build that fails silently

- `--windowed` builds have no console — a `sys.exit("message")` shows
  **nothing** on screen, just a window that never appears. This is why both
  `app/main.py` and `server/main.py` route every fatal startup error through
  `log_line()` first (writes `app.log` / `server.log` next to the exe) and,
  for the windowed app specifically, a native `MessageBoxW` (see
  `_fatal()` in `app/main.py`). If a built exe seems to do nothing at all,
  check `app.log` next to it before assuming the build itself is broken.
- Check `build/<name>/warn-<name>.txt` after any build for
  `missing module named ...` lines — most are genuinely optional
  (platform-specific stdlib branches never hit on Windows), but one naming a
  file that actually exists in this repo (`api`, `queue_io`, `context_store`,
  ...) means gotcha #3.
