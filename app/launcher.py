"""The startup launcher: how should BOBI run this time?

A small window, shown before anything else, with two choices that may both be
ticked:

  * Local agent -- the chat window on this PC (the old `"web_mode": false`).
  * Web server  -- the chat UI for browsers on the network (the old
                   `"web_mode": true`), served from a background thread.

It also makes sure the LLM server (server/main.py, or BOBI-SERVER.exe) is
running, and starts it if its heartbeat has gone quiet. A server this process
started is stopped again when the process exits; one that was already
running is left alone, because somebody else owns it.

Everything here is plain Python with the window actions injected, so it is
tested without pywebview. app/main.py does the wiring.
"""

import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "contract")
)
from queue_io import atomic_write_json, read_json

# Same number api.py uses to call the server online. The launcher asks the
# same question ("is anyone answering the queue?"), so it must give the same
# answer, or it would start a second server next to a slow-but-alive one.
from api import HEARTBEAT_GOOD_WITHIN

# The launcher's own memory of the last choice, beside config.json. Kept out
# of config.json on purpose: that file is the owner's, and rewriting it on
# every launch would reorder and reformat it.
CHOICE_FILE = "launcher.json"

SERVER_EXE = "BOBI-SERVER.exe"

# How long a freshly started server is watched for an immediate crash (a bad
# config.json, a missing queue folder). Not how long it takes to come up: the
# server refreshes its model list from the provider before its first
# heartbeat, which can take a while, and the chat UI already shows "server
# offline" until it does.
EARLY_EXIT_WINDOW = 0.6

# Windows: start the server without a console window of its own. It logs to
# server.log beside its config.json.
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_CONSOLE = 0x00000010


def heartbeat_is_fresh(status_path, now=None):
    """True if the LLM server stamped its status file recently.

    Either clock counts: the stamp inside the file, or the file's mtime. The
    stamp can disagree with this machine's clock; the mtime cannot.
    """
    data = read_json(status_path)
    if not data or data.get("status", "online") != "online":
        return False

    now = now if now is not None else time.time()
    try:
        stamped = datetime.strptime(
            data.get("updated_at", ""), "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=timezone.utc)
        if now - stamped.timestamp() <= HEARTBEAT_GOOD_WITHIN:
            return True
    except ValueError:
        pass

    try:
        return now - os.path.getmtime(status_path) <= HEARTBEAT_GOOD_WITHIN
    except OSError:
        return False


def server_command(config, app_dir, frozen=None, exists=os.path.isfile):
    """The command that starts the LLM server, or None if there is none.

    `llm_server.path` in app/config.json wins, resolved against the app's own
    folder. Otherwise the server is looked for where this repository and the
    packaged build each put it: `../server/` beside `app/`. The two builds sit
    in separate folders on purpose -- both read a file called config.json from
    beside themselves.

    A packaged app with no server beside it is an app-only install (the
    installer's "BOBI app" without "LLM server"): the server runs on another
    computer, so there is nothing here to start -- None, not an error. An
    explicit path that is missing is still an error, from ensure_running().
    """
    if frozen is None:
        frozen = getattr(sys, "frozen", False)

    explicit = str((config.get("llm_server") or {}).get("path") or "").strip()
    if explicit:
        target = os.path.normpath(os.path.join(app_dir, explicit))
    elif frozen:
        target = os.path.normpath(os.path.join(app_dir, "..", "server", SERVER_EXE))
        if not exists(target):
            return None
    else:
        target = os.path.normpath(os.path.join(app_dir, "..", "server", "main.py"))

    if target.lower().endswith(".py"):
        # A frozen BOBI.exe is not a Python interpreter, so a script needs a
        # real one from PATH.
        interpreter = "python" if frozen else sys.executable
        return [interpreter, target]
    return [target]


def lan_address():
    """This machine's address on the local network, or None.

    Connecting a UDP socket sends nothing; it only asks the OS which
    interface it would route through.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))
        address = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return None if address.startswith("127.") else address


def load_choice(path):
    """The last choice made in the launcher. The first run defaults to the
    local window alone -- never to serving the network."""
    data = read_json(path) or {}
    return {
        "web": data.get("web") is True,
        "local": data.get("local", True) is True,
    }


def save_choice(path, web, local):
    atomic_write_json(path, {"web": bool(web), "local": bool(local)})


class LlmServer:
    """The LLM server process, from the app's side of the queue."""

    def __init__(
        self,
        status_path,
        command,
        popen=subprocess.Popen,
        sleep=time.sleep,
        show_console=False,
        log=None,
        run=subprocess.run,
    ):
        self.status_path = status_path
        self.command = command
        self._popen = popen
        self._sleep = sleep
        self._run = run
        self._show_console = show_console
        self._log = log or (lambda message: None)
        self._proc = None

    def started_by_us(self):
        return self._proc is not None and self._proc.poll() is None

    def status(self):
        """"running", "starting" (ours, no heartbeat yet) or "stopped"."""
        if heartbeat_is_fresh(self.status_path):
            return "running"
        if self.started_by_us():
            return "starting"
        return "stopped"

    def ensure_running(self):
        """Start the server unless one is already answering.

        Returns {"ok": True, "started": bool} or {"ok": False, "error": str}.
        Never raises: this is called straight from the launcher's JS bridge.
        """
        if heartbeat_is_fresh(self.status_path) or self.started_by_us():
            return {"ok": True, "started": False}

        if not self.command:
            return {"ok": False, "error": "No LLM server is configured to start."}
        target = self.command[-1]
        if not os.path.isfile(target):
            return {"ok": False, "error": f"LLM server not found at {target}"}

        flags = 0
        if sys.platform == "win32":
            flags = CREATE_NEW_CONSOLE if self._show_console else CREATE_NO_WINDOW
        quiet = None if self._show_console else subprocess.DEVNULL
        try:
            self._proc = self._popen(
                self.command,
                cwd=os.path.dirname(target),
                stdin=subprocess.DEVNULL,
                stdout=quiet,
                stderr=quiet,
                creationflags=flags,
            )
        except OSError as exc:
            self._proc = None
            self._log(f"Could not start the LLM server ({self.command}): {exc}")
            return {"ok": False, "error": f"Could not start the LLM server: {exc}"}

        self._sleep(EARLY_EXIT_WINDOW)
        code = self._proc.poll()
        if code is not None:
            self._proc = None
            self._log(f"LLM server exited at once with code {code}: {self.command}")
            return {
                "ok": False,
                "error": f"The LLM server stopped straight away (exit code {code}). "
                "See server.log beside its config.json.",
            }

        self._log(f"Started the LLM server: {self.command}")
        return {"ok": True, "started": True}

    def stop(self):
        """Stop the server, but only if this process started it.

        The whole process tree, not just the process Popen returned: a
        PyInstaller --onefile BOBI-SERVER.exe is a small bootloader that
        unpacks and runs the real server as its CHILD. Ending the bootloader
        alone leaves that child serving the queue, heartbeat and all, after
        BOBI has said it stopped it.
        """
        if not self.started_by_us():
            return False
        proc = self._proc
        self._proc = None
        tree = {proc.pid} | set(self._children(proc.pid))
        self._kill_tree(proc)

        # A killed server never reaches its own cleanup, so the heartbeat it
        # left would read as "online" for another fifteen seconds. Remove it
        # -- but only if one of the processes just stopped wrote it.
        data = read_json(self.status_path)
        if data and data.get("pid") in tree:
            try:
                os.remove(self.status_path)
            except OSError:
                pass
        self._log("Stopped the LLM server this app started.")
        return True

    def _kill_tree(self, proc):
        if sys.platform == "win32":
            try:
                self._run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW, timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass

    def _children(self, pid):
        """The pids of `pid`'s descendants, read before anything is stopped
        (afterwards there is nothing left to ask). Windows only; elsewhere
        the server is a plain process."""
        if sys.platform != "win32":
            return []
        try:
            out = self._run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId) $($_.ParentProcessId)\" }"],
                capture_output=True, text=True, creationflags=CREATE_NO_WINDOW, timeout=15,
            ).stdout
        except (OSError, subprocess.SubprocessError, AttributeError):
            return []
        parents = {}
        for line in (out or "").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                parents[int(parts[0])] = int(parts[1])
        found, frontier = [], [pid]
        while frontier:
            current = frontier.pop()
            for child, parent in parents.items():
                if parent == current and child not in found and child != pid:
                    found.append(child)
                    frontier.append(child)
        return found


class LauncherApi:
    """The launcher window's js_api.

    Every attribute is private: pywebview exposes a js_api object's public
    attributes to the page, and nothing here but the methods should be.
    """

    def __init__(
        self,
        config,
        server,
        choice_path,
        start_web,
        open_local,
        close_launcher,
        open_url=webbrowser.open,
        log=None,
    ):
        self._config = config
        self._server = server
        self._choice_path = choice_path
        self._start_web = start_web
        self._open_local = open_local
        self._close_launcher = close_launcher
        self._open_url = open_url
        self._log = log or (lambda message: None)
        self._lock = threading.Lock()
        self._web = None       # {"host", "port", "stop"} while serving
        self._local_open = False

    def _server_here(self):
        """False on an app-only install: the server is on another computer."""
        return bool(self._server.command)

    def _auto_start(self):
        return (self._server_here()
                and (self._config.get("llm_server") or {}).get("auto_start", True) is not False)

    def _web_settings(self):
        settings = self._config.get("web") or {}
        host = str(settings.get("host") or "127.0.0.1").strip()
        port = settings.get("port")
        return host, (8765 if port is None else int(port))

    def _web_info(self, host, port):
        everywhere = host in ("0.0.0.0", "::")
        local_host = "127.0.0.1" if everywhere else host
        info = {
            "running": self._web is not None,
            "host": host,
            "port": port,
            "url": f"http://{local_host}:{port}/",
            "lan_url": None,
        }
        if everywhere:
            address = lan_address()
            if address:
                info["lan_url"] = f"http://{address}:{port}/"
        return info

    def get_state(self):
        if self._web:
            web = self._web_info(self._web["host"], self._web["port"])
        else:
            web = self._web_info(*self._web_settings())
        return {
            "choice": load_choice(self._choice_path),
            "llm_server": self._server.status(),
            "auto_start": self._auto_start(),
            "server_here": self._server_here(),
            "web": web,
        }

    def start(self, web=False, local=False, skip_server=False):
        """Start whatever was ticked. Returns {"ok": bool, ...}."""
        web, local = web is True, local is True
        if not web and not local:
            return {"ok": False, "error": "Pick at least one way to run BOBI."}

        with self._lock:
            try:
                save_choice(self._choice_path, web, local)
            except OSError as exc:
                self._log(f"Could not save the launcher choice: {exc}")

            if self._auto_start() and not skip_server:
                started = self._server.ensure_running()
                if not started["ok"]:
                    return {"ok": False, "error": started["error"], "server_error": True}

            if web and self._web is None:
                try:
                    self._web = self._start_web()
                except OSError as exc:
                    host, port = self._web_settings()
                    self._log(f"Could not start the web server on {host}:{port}: {exc}")
                    return {
                        "ok": False,
                        "error": f"Could not start the web server on {host}:{port} -- "
                        f"{exc}. Is another copy of BOBI already running?",
                    }
                self._log(f"BOBI web mode: http://{self._web['host']}:{self._web['port']}/")

            if local and not self._local_open:
                self._local_open = True
                self._open_local()
                self._close_launcher()

            return {"ok": True, "local": local, "web": self.get_state()["web"]}

    def open_browser(self):
        if self._web:
            self._open_url(self._web_info(self._web["host"], self._web["port"])["url"])
            return True
        return False

    def stop_web(self):
        with self._lock:
            if self._web:
                self._web["stop"]()
                self._web = None
                self._log("web: stopped from the launcher")
        return self.get_state()

    def shutdown(self):
        """Called once the last window has closed."""
        self.stop_web()
        self._server.stop()
