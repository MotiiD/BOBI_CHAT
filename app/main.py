import ctypes
import json
import os
import sys
import traceback
import uuid
from datetime import datetime, timezone

import webview

from api import Api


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
    try:
        with open(_log_path(), "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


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

    if not raw_config.get("client_id", "").strip():
        client_id = str(uuid.uuid4())
        config["client_id"] = client_id
        raw_config["client_id"] = client_id
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(raw_config, f, indent=2)
        print(f"Generated client_id: {client_id}")

    return config


def main():
    config = load_config()
    api = Api(
        config["requests_dir"],
        config["responses_dir"],
        config["client_id"],
        config["history_dir"],
        request_timeout=config["request_timeout_seconds"],
        log=log_line,
    )
    web_dir = os.path.join(_bundle_dir(), "web")
    webview.create_window(
        "BOBI",
        url=os.path.join(web_dir, "index.html"),
        js_api=api,
        width=1040,
        height=760,
        min_size=(720, 520),
        background_color="#111318",
    )
    webview.start(debug=False)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Anything not already handled by _fatal(): a --windowed build would
        # otherwise just vanish with zero indication anything went wrong.
        _fatal(
            "BOBI crashed unexpectedly. Details were written to app.log.\n\n"
            + traceback.format_exc()
        )
