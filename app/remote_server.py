"""The HTTP server behind web mode: the chat UI in a browser, on the LAN.

pywebview's own built-in file server (webview.http.BottleServer) exists only
to satisfy WebView2's requirement that local resources be loaded over HTTP.
Its host is hardcoded to 127.0.0.1 *inside the library* -- not something
create_window() exposes -- and its js_api bridge only exists inside that one
native window; a browser tab pointed at it would have no window.pywebview at
all.

This is an independent server: standard-library http.server, bound to whatever
host the config's `web` block says, serving the same web/ assets, and exposing
Api's methods as JSON endpoints instead of through the js_api bridge. app.js
picks its transport from the URL scheme -- see the top of app.js.

Two things differ from the desktop window, and both follow from "anyone on the
network can open this":

  * No auth. Any host that can reach the port can use it.
  * Profiles. Every API call carries an `X-Profile-Id` header naming whose
    history it acts on; calls without one are refused with 409 so the UI knows
    to ask. See profiles.py.
"""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

# Every Api method the front end may call remotely. An explicit allowlist,
# not "every public method" -- adding a method to Api must not silently
# expand what a browser on the LAN can reach.
ALLOWED_METHODS = {
    "get_sessions",
    "new_session",
    "load_session",
    "rename_session",
    "delete_session",
    "get_status",
    "send_prompt",
    "edit_prompt",
    "retry",
    "cancel",
    "poll_response",
    "stage_attachment",
    "unstage_attachment",
    # Answers {"code_mode": false} here. The folder methods -- choose_folder,
    # set_workspace, get_recent_folders -- are deliberately NOT listed: Code
    # mode works on this machine's folders and is the desktop window's alone.
    "get_features",
}

# The largest request body accepted, by method. A file upload is at most
# 10 MB (api.MAX_ATTACHMENT_BYTES), which is 13.4 MB as base64 inside JSON;
# nothing else comes near that, and a long pasted prompt fits in the small
# cap. The cap is chosen from the URL before a byte of the body is read:
# anyone who can reach the port can claim any Content-Length.
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_SMALL_BODY_BYTES = 2 * 1024 * 1024
LARGE_BODY_METHODS = {"stage_attachment"}

# At most this many large bodies are being received at once; the rest are
# told to try again (503) instead of each holding 16 MB of buffer.
MAX_CONCURRENT_UPLOADS = 4

# A connection that goes quiet this long is dropped, so a client that sends
# headers and then nothing cannot hold a thread and a buffer forever.
SOCKET_TIMEOUT_SECONDS = 30
# And a whole body must arrive within this, so one that trickles a byte just
# inside the timeout each time cannot hold an upload slot forever either.
# 16 MB in two minutes is ~140 KB/s -- slow Wi-Fi, not a stalled client.
BODY_DEADLINE_SECONDS = 120
READ_CHUNK = 64 * 1024

# Handled by the server itself rather than by an Api, because they are what the
# caller uses to find out which Api it should be talking to. These are the only
# endpoints reachable without a profile.
PROFILE_METHODS = {"list_profiles", "create_profile"}

PROFILE_HEADER = "X-Profile-Id"

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    # Without these the fallback is application/octet-stream. A browser will
    # still sniff an <img>, but a favicon served as a binary blob is ignored,
    # which is a confusing thing to debug for something that "should just work".
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}


def _make_handler(profiles, web_dir, log):
    # One lock shared by every request this server handles. Api was written
    # assuming a single caller at a time (pywebview's own js_api dispatch);
    # ThreadingHTTPServer hands each request its own thread, so without this,
    # two remote clients acting at the same moment could interleave mutations
    # of the same session's message list. Profiles narrow the blast radius --
    # two people usually hold different Apis -- but they do not remove it: the
    # profile registry itself is shared, and one profile open in two tabs is
    # the same Api twice.
    lock = threading.Lock()
    uploads = threading.BoundedSemaphore(MAX_CONCURRENT_UPLOADS)
    web_dir_norm = os.path.normpath(web_dir)

    class Handler(BaseHTTPRequestHandler):
        # StreamRequestHandler applies this to the socket: reads that stall
        # raise instead of waiting forever.
        timeout = SOCKET_TIMEOUT_SECONDS

        def log_message(self, fmt, *args):
            log(f"web: {self.address_string()} {fmt % args}")

        def _send_json(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            # Static assets only (index.html/app.js/style.css).
            path = urlsplit(self.path).path
            if path == "/":
                path = "/index.html"

            # The transport marker, generated rather than read: the copy on
            # disk says false, and it is what the desktop window gets from
            # pywebview's own file server. Anyone reaching this server is by
            # definition a browser on the network. See app/web/transport.js.
            if path == "/transport.js":
                # The generated opposite of the copy on disk. It carries
                # the data-transport stamp too: CSS cannot read
                # window.BOBI_REMOTE, and web mode renders at 110%.
                # See app/web/transport.js.
                body = (
                    b"window.BOBI_REMOTE = true;\n"
                    b'document.documentElement.dataset.transport = "web";\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", _CONTENT_TYPES[".js"])
                self.send_header("Content-Length", str(len(body)))
                # Never cached: a stale `false` here would silently turn a
                # browser tab into a window that cannot talk to anything.
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            target = os.path.normpath(os.path.join(web_dir, path.lstrip("/")))
            if not target.startswith(web_dir_norm) or not os.path.isfile(target):
                self.send_response(404)
                self.end_headers()
                return
            content_type = _CONTENT_TYPES.get(
                os.path.splitext(target)[1], "application/octet-stream"
            )
            with open(target, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self.path.startswith("/api/"):
                self._discard_body()
                self._send_json(404, {"error": "not found"})
                return

            # The one check that survives having no auth at all. A page on
            # another site can make your browser POST here without asking you,
            # but only as a "simple request" -- form encodings and text/plain,
            # never application/json, which would need a CORS preflight this
            # server does not answer. Requiring JSON therefore costs the real
            # UI nothing (it always sends it) and closes the only door a
            # tokenless server would otherwise leave open to any site you
            # happen to be visiting.
            content_type = (self.headers.get("Content-Type") or "").split(";")[0]
            if content_type.strip().lower() != "application/json":
                self._discard_body()
                self._send_json(415, {"error": "expected application/json"})
                return

            method = self.path[len("/api/") :]
            args = self._read_args(method)
            if args is None:
                return

            if method in PROFILE_METHODS:
                with lock:
                    self._dispatch_profile(method, args)
                return

            if method not in ALLOWED_METHODS:
                self._send_json(404, {"error": "unknown method"})
                return

            profile_id = (self.headers.get(PROFILE_HEADER) or "").strip()
            api = profiles.api_for(profile_id) if profile_id else None
            if api is None:
                # 409, not 401: nothing is being refused for lack of a secret.
                # The caller has to pick a profile first, and the UI turns this
                # into the picker rather than into an error.
                self._send_json(409, {"error": "no such profile"})
                return

            try:
                with lock:
                    result = getattr(api, method)(*args)
            except Exception as exc:
                # Never a raw traceback to a network caller.
                log(f"web API call {method!r} failed: {exc}")
                self._send_json(500, {"error": "internal error"})
                return
            self._send_json(200, result)

        def _refuse(self, status, message):
            # Refused unread: the connection is closed after this reply, so
            # an unread body cannot be mistaken for the next request.
            self.close_connection = True
            self._send_json(status, {"error": message})

        def _discard_body(self):
            """Read and drop a small body before refusing a request.

            Closing a socket with unread bytes in it makes Windows reset the
            connection, and a reset can overtake the reply: the caller sees
            "connection aborted" instead of the status explaining why. A body
            too big to be worth reading is left, and the connection closed.
            """
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                length = -1
            if 0 < length <= MAX_SMALL_BODY_BYTES:
                try:
                    self._read_body(length)
                except OSError:
                    pass
            elif length:
                self.close_connection = True

        def _read_body(self, length):
            """Read exactly `length` bytes, growing only as they arrive.

            rfile.read(n) would reserve all n bytes up front, before the
            client has sent any of them.
            """
            body = bytearray()
            deadline = time.monotonic() + BODY_DEADLINE_SECONDS
            while len(body) < length:
                if time.monotonic() > deadline:
                    return None
                chunk = self.rfile.read(min(READ_CHUNK, length - len(body)))
                if not chunk:
                    return None
                body += chunk
            return bytes(body)

        def _read_args(self, method):
            """The positional arguments for this call, or None after replying."""
            large = method in LARGE_BODY_METHODS
            limit = MAX_BODY_BYTES if large else MAX_SMALL_BODY_BYTES
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                length = -1
            if length < 0 or length > limit:
                self._refuse(413, "request too large")
                return None

            busy = large and length > MAX_SMALL_BODY_BYTES
            if busy and not uploads.acquire(blocking=False):
                self._refuse(503, "busy, try again")
                return None
            try:
                raw = self._read_body(length) if length else b"[]"
            except OSError:
                # Includes the socket timeout. Nobody is left to answer.
                self.close_connection = True
                return None
            finally:
                if busy:
                    uploads.release()
            if raw is None:
                self.close_connection = True
                return None
            try:
                # Decoded explicitly: json.loads() on BYTES raises
                # UnicodeDecodeError for anything that is not valid UTF-8, and
                # that is not a JSONDecodeError. Catching only the latter let a
                # body of arbitrary bytes kill the handler thread and hang up
                # on the caller with no reply at all -- reachable by anyone who
                # can open the port, which in web mode is everyone.
                args = json.loads(raw.decode("utf-8")) if raw.strip() else []
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "malformed request body"})
                return None
            return args if isinstance(args, list) else [args]

        def _dispatch_profile(self, method, args):
            if method == "list_profiles":
                self._send_json(200, profiles.list())
                return
            created = profiles.create(args[0] if args else "")
            if created is None:
                self._send_json(400, {"error": "a profile needs a name"})
                return
            log(f"web: created profile {created['name']!r}")
            self._send_json(200, created)

    return Handler


def create(config, profiles, web_dir, log):
    """Build the web server described by config, without serving yet.

    Returns (server, host, port). The port comes back from the socket, not
    from the config: asking for port 0 (which the tests do) gets an
    OS-assigned one, and the caller needs the real number to print a URL.
    """
    settings = config.get("web") or {}
    host = (settings.get("host") or "127.0.0.1").strip()
    # `settings.get("port") or 8765` would be wrong: 0 is a legitimate port
    # value (the OS picks a free one) but is falsy, so `or` would silently
    # override it with the default instead of honouring it.
    port = settings.get("port")
    port = 8765 if port is None else int(port)

    handler = _make_handler(profiles, web_dir, log)
    server = ThreadingHTTPServer((host, port), handler)
    return server, host, server.server_port


def serve_forever(server, log):
    """Run the server in this thread until interrupted.

    Web mode has no window and nothing else to do, so the server owns the main
    thread -- there is no daemon thread to outlive. Ctrl+C in its console
    window is how it stops.
    """
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("web: stopped")
    finally:
        server.server_close()
