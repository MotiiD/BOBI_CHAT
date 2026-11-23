import ctypes
import json
import multiprocessing
import os
import sys
import threading
import traceback
import uuid
from datetime import datetime, timezone

import webview

import launcher
import profiles as profiles_module
import remote_server
from api import Api

# How this executable runs.
#
# "launcher": true -- a small window asks each time: Local agent, Web server,
#                     or both, and starts the LLM server if it is not running.
#                     See launcher.py. "web_mode" is not read.
#
# Otherwise "web_mode" decides, with no questions asked:
#   false -- a desktop window on this PC, over the js_api bridge, one history
#   true  -- an HTTP server on web.host:web.port, no window, profiles enabled,
#            a console window showing the log
#
# Serving the LAN is only ever the result of an explicit choice: ticking the
# box, or writing `true`. A second copy that tries to serve the same port gets
# a bind error, reported in the launcher rather than fought over.
WEB_MODE_KEY = "web_mode"
LAUNCHER_KEY = "launcher"


def _exe_dir():
    """Where config.json lives: always beside the real, persistent executable.

    A normal run resolves this next to main.py. Frozen, __file__ is
    meaningless -- the real anchor is the executable itself. This must be
    sys.executable (not sys._MEIPASS) even in a --onefile build, where
    _MEIPASS is a temp folder recreated on every launch: config.json needs
    to survive between runs (it persists client_id), so it has to sit next
    to the .exe, not inside the disposable extraction.
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _bundle_dir():
    """Where bundled read-only assets (web/) live.

    In a --onedir build (with --contents-directory .) this is the same
    folder as the executable. In a --onefile build it is _MEIPASS, the temp
    folder PyInstaller extracts data files into for that run -- different
    from _exe_dir(), and gone once the process exits.
    """
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _log_path():
    return os.path.join(_exe_dir(), "app.log")


def log_line(message):
    """Append a timestamped line to app.log, next to the exe.

    A --windowed build has no console -- print() goes nowhere anyone will
    ever see it. This is the only way problems (a broken config, a queue
    folder that vanished mid-session) leave any trace at all.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[{stamp}] {message}"
    try:
        with open(_log_path(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    # Mirror to the console when there is one (web mode allocates its own;
    # see _attach_console). Guarded because a --windowed build's stdout is
    # None until then, and print() on it raises.
    if _console_attached:
        try:
            print(line, flush=True)
        except (OSError, ValueError):
            pass


_console_attached = False


def _attach_console():
    """Give this process a console window, so web mode is visible.

    BOBI.exe is built --windowed: no console, and stdout/stderr are None.
    That is right for the desktop window and wrong for web mode, where the
    server is the whole program -- with nothing on screen it ran as an
    invisible background process, with no log to watch and no Ctrl+C to stop
    it. AllocConsole gives it a cmd window in the taskbar like any server.

    Running from a terminal (python main.py, or a --console build) already
    has one; AllocConsole fails harmlessly then and stdout is left as is.
    """
    global _console_attached
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        try:
            if ctypes.windll.kernel32.AllocConsole():
                ctypes.windll.kernel32.SetConsoleTitleW("BOBI web mode")
                sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
                sys.stderr = sys.stdout
                sys.stdin = open("CONIN$", "r", encoding="utf-8")
        except OSError:
            return  # no console; app.log still gets everything
    _console_attached = sys.stdout is not None


def _fatal(message):
    """Report a startup failure and exit.

    print()/sys.exit(message) is invisible in a --windowed build -- the
    window just never appears, which reads as a crash. This logs to a file
    and, when frozen on Windows, pops a real message box so the failure is
    never silent.
    """
    log_line(f"FATAL: {message}")
    print(message)
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(0, message, "BOBI", 0x10)  # MB_ICONERROR
        except OSError:
            pass
    sys.exit(1)


def load_config():
    config_path = os.path.join(_exe_dir(), "config.json")
    if not os.path.exists(config_path):
        _fatal(f"Error: config.json not found at {config_path}")

    try:
        with open(config_path, encoding="utf-8") as f:
            raw_config = json.load(f)
    except json.JSONDecodeError as exc:
        _fatal(f"Error: config.json is not valid JSON -- {exc}")
    except OSError as exc:
        _fatal(f"Error: could not read config.json -- {exc}")

    # `config` accumulates resolved (absolute) values for runtime use.
    # `raw_config` keeps whatever the file originally had (relative paths,
    # missing client_id, etc.) so we never write resolved absolute paths
    # back to disk and clobber a portable config.
    config = dict(raw_config)
    base_dir = os.path.dirname(config_path)

    for key in ("requests_dir", "responses_dir"):
        raw = config.get(key, "").strip()
        if not raw:
            _fatal(f"Error: '{key}' is missing or empty in config.json")
        resolved = os.path.normpath(os.path.join(base_dir, raw))
        if not os.path.isdir(resolved):
            _fatal(f"Error: '{key}' path does not exist: {resolved}")
        test_file = os.path.join(resolved, ".write_test")
        try:
            with open(test_file, "w") as tf:
                tf.write("")
            os.remove(test_file)
        except OSError:
            _fatal(f"Error: '{key}' path is not writable: {resolved}")
        config[key] = resolved

    history_raw = config.get("history_dir", "./history")
    config["history_dir"] = os.path.normpath(os.path.join(base_dir, history_raw))
    os.makedirs(config["history_dir"], exist_ok=True)

    config.setdefault("request_timeout_seconds", 180)

    # A config still carrying the old string key would otherwise start silently
    # in the wrong mode -- "mode": "web" reads as "web_mode absent, so False".
    # Say so instead.
    if "mode" in raw_config:
        _fatal(
            'Error: config.json uses the old \'"mode": "app"/"web"\' setting. '
            'Replace it with \'"web_mode": true\' (an HTTP server) or '
            '\'"web_mode": false\' (a desktop window).'
        )

    # Only real booleans. A string "false" is true in Python, and silently
    # serving the network because of a pair of quotes is not a failure anyone
    # would think to look for. An absent key is false for both.
    for key in (WEB_MODE_KEY, LAUNCHER_KEY):
        value = config.get(key, False)
        if not isinstance(value, bool):
            _fatal(f"Error: '{key}' must be true or false in config.json, not {value!r}")
        config[key] = value

    if not raw_config.get("client_id", "").strip():
        client_id = str(uuid.uuid4())
        config["client_id"] = client_id
        raw_config["client_id"] = client_id
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(raw_config, f, indent=2)
        print(f"Generated client_id: {client_id}")

    return config


def _registry(config):
    """The profile registry over this install's history folder."""
    return profiles_module.Profiles(
        config["history_dir"],
        make_api=profiles_module.api_factory(
            config["requests_dir"],
            config["responses_dir"],
            config["history_dir"],
            config["request_timeout_seconds"],
            log_line,
        ),
        log=log_line,
    )


def run_app_mode(config, web_dir):
    """A desktop window on this machine. One user, one history, no server.

    Profiles are web mode's, and only web mode's. The window reads the history
    folder directly, keyed by the client_id in config.json -- the behaviour it
    has always had.
    """
    _open_chat_window(config, web_dir)
    webview.start(debug=False)


def _open_chat_window(config, web_dir):
    """Create the chat window. Shown once webview.start() runs, or at once if
    it is already running (the launcher's case)."""
    window = {}

    def pick_folder(start):
        # Called from the page's thread; pywebview runs the dialog on the GUI
        # thread itself and waits for it.
        dialogs = getattr(webview, "FileDialog", None)
        folder_type = getattr(dialogs, "FOLDER", None) or webview.FOLDER_DIALOG
        chosen = window["handle"].create_file_dialog(folder_type, directory=start or "")
        return chosen[0] if chosen else None

    api = Api(
        config["requests_dir"],
        config["responses_dir"],
        config["client_id"],
        config["history_dir"],
        request_timeout=config["request_timeout_seconds"],
        log=log_line,
        # The desktop window is the only place Code mode exists: its folders
        # are this machine's, chosen by whoever is sitting at it.
        code_mode=True,
        pick_folder=pick_folder,
        code_request_timeout=config.get("code_request_timeout_seconds", 900),
    )

    window["handle"] = webview.create_window(
        "BOBI",
        url=os.path.join(web_dir, "index.html"),
        js_api=api,
        width=1040,
        height=760,
        min_size=(720, 520),
        background_color="#111318",
        # pywebview defaults this to False. Without it the window renders
        # normally but no click-drag selection or Ctrl+C ever works on any
        # text in it -- there is no CSS or JS involved, this is the one flag.
        text_select=True,
    )
    return window["handle"]


def _start_web_in_background(config, web_dir):
    """Serve web mode from a daemon thread, for the launcher.

    Raises OSError if the port cannot be bound, which the launcher reports
    instead of exiting -- the user is looking at a window, not a console.
    """
    server, host, port = remote_server.create(
        config, _registry(config), web_dir, log_line
    )
    thread = threading.Thread(
        target=remote_server.serve_forever,
        args=(server, log_line),
        name="bobi-web",
        daemon=True,
    )
    thread.start()
    # shutdown() waits for serve_forever() to return; serve_forever() closes
    # the socket on its way out.
    return {"host": host, "port": port, "stop": server.shutdown}


def run_launcher(config, web_dir):
    """Ask how to run, then run it. See launcher.py."""
    settings = config.get("llm_server") or {}
    server = launcher.LlmServer(
        os.path.join(os.path.dirname(config["requests_dir"]), "server.status.json"),
        launcher.server_command(config, _exe_dir()),
        show_console=settings.get("show_console") is True,
        log=log_line,
    )

    windows = {}

    def close_launcher():
        # After a beat, so the JS call that asked for this gets its answer
        # before the window it is running in goes away. The chat window is
        # already open by then, so the app does not exit with it.
        window = windows.get("launcher")
        if window is not None:
            threading.Timer(0.3, window.destroy).start()

    api = launcher.LauncherApi(
        config,
        server,
        os.path.join(_exe_dir(), launcher.CHOICE_FILE),
        start_web=lambda: _start_web_in_background(config, web_dir),
        open_local=lambda: _open_chat_window(config, web_dir),
        close_launcher=close_launcher,
        log=log_line,
    )

    windows["launcher"] = webview.create_window(
        "BOBI",
        url=os.path.join(web_dir, "launcher.html"),
        js_api=api,
        width=460,
        height=600,
        resizable=False,
        background_color="#111318",
    )
    try:
        webview.start(debug=False)
    finally:
        # The last window is gone: stop the web server, and the LLM server
        # too if this process is the one that started it.
        api.shutdown()


def run_web_mode(config, web_dir):
    """An HTTP server for browsers on the network. Many users, one per profile.

    No app window is opened: this is a background service, and the console it
    prints to is the only thing it owns. The executable is built --windowed,
    which has no console, so one is allocated here -- otherwise web mode was
    a process in Task Manager and nothing else, with no log to look at and no
    Ctrl+C to stop it.
    """
    _attach_console()
    registry = _registry(config)

    try:
        server, host, port = remote_server.create(config, registry, web_dir, log_line)
    except OSError as exc:
        # Almost always "port already in use" -- a second copy of BOBI, or
        # something else on 8765. Worth saying plainly; the traceback is not.
        _fatal(f"Error: could not bind {config.get('web', {})} -- {exc}")

    banner = f"BOBI web mode: http://{host}:{port}/"
    if host in ("0.0.0.0", "::"):
        banner += "  (reachable from other devices on this network)"
    print(banner)
    print("Press Ctrl+C to stop.")
    log_line(banner)

    remote_server.serve_forever(server, log_line)


def main():
    config = load_config()
    web_dir = os.path.join(_bundle_dir(), "web")

    if config[LAUNCHER_KEY]:
        run_launcher(config, web_dir)
    elif config[WEB_MODE_KEY]:
        run_web_mode(config, web_dir)
    else:
        run_app_mode(config, web_dir)


if __name__ == "__main__":
    # First thing: the Code tools' regex search runs in a "spawn" child
    # (tools._regex_in_child). In a PyInstaller build that child is this
    # same exe, and without this call it would open a second BOBI window.
    multiprocessing.freeze_support()
    try:
        main()
    except Exception:
        # Anything not already handled by _fatal(): a --windowed build would
        # otherwise just vanish with zero indication anything went wrong.
        _fatal(
            "BOBI crashed unexpectedly. Details were written to app.log.\n\n"
            + traceback.format_exc()
        )
