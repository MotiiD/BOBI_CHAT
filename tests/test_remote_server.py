"""Tests for web mode's HTTP server (app/remote_server.py), which serves the
chat UI to browsers instead of to the pywebview window.

Runs a real server on 127.0.0.1 with an OS-assigned port (port 0) and drives
it with real HTTP requests -- the same reasoning as test_llm_client.py's
FakeLLM: the thing worth pinning is how the server behaves as a server, not
how its internals happen to be organised.
"""

import base64
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import profiles as profiles_module
import remote_server

# The real app/web/, as opposed to the throwaway fixture directory each
# test serves from. Used by the tests that assert on what actually ships.
REAL_WEB_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "app", "web"
)


class RemoteServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.requests_dir = os.path.join(self.tmpdir, "requests")
        self.responses_dir = os.path.join(self.tmpdir, "responses")
        self.history_dir = os.path.join(self.tmpdir, "history")
        self.web_dir = os.path.join(self.tmpdir, "web")
        os.makedirs(self.requests_dir)
        os.makedirs(self.responses_dir)
        os.makedirs(self.web_dir)
        with open(os.path.join(self.web_dir, "index.html"), "w") as f:
            f.write("<html>hi</html>")
        with open(os.path.join(self.web_dir, "app.js"), "w") as f:
            f.write("// app")

        self.logged = []
        self.profiles = profiles_module.Profiles(
            self.history_dir,
            make_api=profiles_module.api_factory(
                self.requests_dir, self.responses_dir, self.history_dir,
                180, self.logged.append,
            ),
            log=self.logged.append,
        )
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def start(self, host="127.0.0.1", port=0):
        config = {"web": {"host": host, "port": port}}
        server, host, port = remote_server.create(
            config, self.profiles, self.web_dir, self.logged.append
        )
        self.servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return host, port

    def serve(self, **kwargs):
        host, port = self.start(**kwargs)
        self.base = f"http://{host}:{port}"
        return self.base

    def make_profile(self, name="Tester"):
        return self.profiles.create(name)["id"]

    def get(self, path):
        with urllib.request.urlopen(f"{self.base}{path}", timeout=5) as resp:
            return resp.status, resp.read()

    def post(self, path, args=None, profile=None, content_type="application/json"):
        body = json.dumps(args if args is not None else []).encode("utf-8")
        headers = {"Content-Type": content_type}
        if profile:
            headers["X-Profile-Id"] = profile
        req = urllib.request.Request(
            f"{self.base}{path}", data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())


class TestBinding(RemoteServerTestCase):
    def test_any_host_binds_without_a_secret(self):
        # Web mode is open by design: no token, any host. The previous
        # fail-closed rule (non-loopback required a token) is deliberately
        # gone.
        host, port = self.start(host="0.0.0.0")
        self.assertEqual(host, "0.0.0.0")
        self.assertGreater(port, 0)

    def test_port_zero_reports_the_port_actually_bound(self):
        # A config asking for 0 gets an OS-assigned port, and the caller needs
        # the real number to print a usable URL.
        host, port = self.start(port=0)
        self.assertGreater(port, 0)


class TestStaticFiles(RemoteServerTestCase):
    def setUp(self):
        super().setUp()
        self.serve()

    def test_index_served_at_root(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"hi", body)

    def test_named_file_served(self):
        status, body = self.get("/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"app", body)

    def test_missing_file_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/nope.js")
        self.assertEqual(ctx.exception.code, 404)

    def test_path_escape_is_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/../main.py")
        self.assertEqual(ctx.exception.code, 404)

    def test_static_files_need_no_profile(self):
        # The page has to load before it can ask who you are.
        status, _ = self.get("/")
        self.assertEqual(status, 200)


class TestTransportMarker(RemoteServerTestCase):
    """How the front end knows which transport is serving it.

    Both inferences that were tried instead failed silently: looking for
    `window.pywebview` (absent at parse time inside the app) and looking at
    `location.protocol` (pywebview serves local files over http:// from its
    own BottleServer, so the desktop window is not on file:// either). The
    marker is served by whoever is actually serving the page, so neither
    mistake is reachable.
    """

    def setUp(self):
        super().setUp()
        self.serve()
        # What the desktop window would load: the real file, straight off disk.
        with open(os.path.join(self.web_dir, "transport.js"), "w") as f:
            f.write("window.BOBI_REMOTE = false;\n")

    def test_this_server_answers_true(self):
        status, body = self.get("/transport.js")
        self.assertEqual(status, 200)
        self.assertIn(b"window.BOBI_REMOTE = true", body)

    def test_the_file_on_disk_is_never_served_by_this_server(self):
        # Serving the on-disk copy would tell a browser it has a native
        # bridge, and every call would then wait for one that never arrives.
        status, body = self.get("/transport.js")
        self.assertNotIn(b"false", body)

    def test_the_marker_stamps_web_mode_on_the_document(self):
        # CSS cannot read window.BOBI_REMOTE, and web mode renders at 110%.
        # The stamp rides on the same generated file so the two answers can
        # never disagree about which transport served the page.
        status, body = self.get("/transport.js")
        self.assertEqual(status, 200)
        self.assertIn(b'dataset.transport = "web"', body)

    def test_the_stamp_is_set_before_app_js_runs(self):
        # index.html loads transport.js first on purpose. If the stamp moved
        # into app.js it would land a script later, after the shell has
        # already been painted at 100%.
        with open(os.path.join(REAL_WEB_DIR, "index.html"), encoding="utf-8") as f:
            page = f.read()
        # The script TAGS, not the first mention: the comment above them
        # names app.js first, which is not what is being asserted.
        self.assertLess(
            page.index('src="transport.js"'), page.index('src="app.js"')
        )

    def test_the_file_on_disk_stamps_the_window_instead(self):
        with open(os.path.join(REAL_WEB_DIR, "transport.js"), encoding="utf-8") as f:
            shipped = f.read()
        self.assertIn('dataset.transport = "window"', shipped)
        self.assertNotIn('"web"', shipped)

    def test_the_marker_is_javascript(self):
        with urllib.request.urlopen(f"{self.base}/transport.js", timeout=5) as resp:
            self.assertIn("javascript", resp.headers["Content-Type"])

    def test_the_marker_is_not_cached(self):
        # A stale `false` cached in a browser would leave the tab talking to a
        # bridge it does not have.
        with urllib.request.urlopen(f"{self.base}/transport.js", timeout=5) as resp:
            self.assertEqual(resp.headers["Cache-Control"], "no-store")


class TestApiDispatch(RemoteServerTestCase):
    def setUp(self):
        super().setUp()
        self.serve()
        self.profile = self.make_profile()
        self.api = self.profiles.api_for(self.profile)

    def test_allowed_method_dispatches_to_the_real_api(self):
        status, body = self.post("/api/new_session", profile=self.profile)
        self.assertEqual(status, 200)
        self.assertIn("session_id", body)

    def test_result_matches_calling_the_api_directly(self):
        status, body = self.post("/api/get_sessions", profile=self.profile)
        self.assertEqual(status, 200)
        self.assertEqual(body, self.api.get_sessions())

    def test_arguments_are_passed_through_positionally(self):
        status, sent = self.post(
            "/api/send_prompt", ["hello there"], profile=self.profile
        )
        self.assertEqual(status, 200)
        self.assertEqual(sent["session_id"], self.api.get_sessions()[0]["session_id"])

    def test_editing_a_prompt_is_reachable_over_the_network(self):
        # Web mode is the whole UI for anyone not sitting at the machine, so a
        # feature missing from this allowlist simply does not exist for them.
        sent = self.api.send_prompt("first wording")
        status, body = self.post(
            "/api/edit_prompt",
            [sent["request_id"], "second wording"],
            profile=self.profile,
        )
        self.assertEqual(status, 200)
        self.assertNotEqual(body["request_id"], sent["request_id"])

        messages = self.api.load_session(body["session_id"])["messages"]
        self.assertEqual([m["text"] for m in messages], ["second wording"])

    def test_disallowed_method_is_refused_even_if_it_exists(self):
        # _session_for_request is a real method on Api, deliberately not on
        # the allowlist. Must not be reachable just because it exists.
        status, body = self.post("/api/_session_for_request", ["x"], profile=self.profile)
        self.assertEqual(status, 404)

    def test_unknown_method_is_404(self):
        status, body = self.post("/api/not_a_real_method", profile=self.profile)
        self.assertEqual(status, 404)

    def test_a_method_that_raises_is_never_a_raw_traceback(self):
        # send_prompt with the wrong argument shape blows up inside Api;
        # the network caller must see a clean 500, not internals.
        status, body = self.post(
            "/api/send_prompt", [{"not": "a string"}], profile=self.profile
        )
        self.assertEqual(status, 500)
        self.assertEqual(set(body), {"error"})
        self.assertNotIn("Traceback", body["error"])

    def test_files_can_be_attached_over_the_network(self):
        status, staged = self.post(
            "/api/stage_attachment",
            ["notes.txt", base64.b64encode(b"remote file").decode("ascii")],
            profile=self.profile,
        )
        self.assertEqual(status, 200)
        self.assertEqual(staged["name"], "notes.txt")

        status, sent = self.post(
            "/api/send_prompt", ["read it", "", "", "", [staged["id"]]],
            profile=self.profile,
        )
        self.assertEqual(status, 200)
        self.assertEqual(sent["attachments"], [{"name": "notes.txt", "size": 11}])

    def test_unstaging_is_reachable_too(self):
        status, body = self.post("/api/unstage_attachment", ["nope"], profile=self.profile)
        self.assertEqual((status, body), (200, {"removed": False}))

    def test_code_mode_is_off_over_the_network(self):
        status, body = self.post("/api/get_features", profile=self.profile)
        self.assertEqual((status, body), (200, {"code_mode": False}))
        status, created = self.post("/api/new_session", ["code"], profile=self.profile)
        self.assertEqual(created["kind"], "chat")

    def test_the_folder_calls_are_not_reachable(self):
        # Even existing on Api, they are the desktop window's alone: a browser
        # on the LAN must never pick a folder on this machine -- nor approve or
        # stop what runs in it.
        for method in ("choose_folder", "set_workspace", "get_recent_folders",
                       "approve", "stop_command"):
            status, _ = self.post(f"/api/{method}", ["C:\\"], profile=self.profile)
            self.assertEqual(status, 404, method)


class TestBodyLimit(RemoteServerTestCase):
    """Anyone who can reach the port can claim any Content-Length."""

    def setUp(self):
        super().setUp()
        self.serve()

    def raw_post(self, length_header, body=b"", path="/api/list_profiles"):
        host, port = self.base[len("http://"):].split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=5)
        try:
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", length_header)
            conn.endheaders()
            if body:
                conn.send(body)
            return conn.getresponse().status
        finally:
            conn.close()

    def test_an_oversized_body_is_refused_unread(self):
        # Claimed, never sent: had the server tried to read it, this would
        # hang until the timeout instead of answering at once.
        self.assertEqual(
            self.raw_post(str(remote_server.MAX_BODY_BYTES + 1), path="/api/stage_attachment"),
            413,
        )

    def test_only_an_upload_may_be_large(self):
        # Chosen from the URL before reading: every other call is small.
        just_over = str(remote_server.MAX_SMALL_BODY_BYTES + 1)
        self.assertEqual(self.raw_post(just_over, path="/api/send_prompt"), 413)
        self.assertEqual(self.raw_post(just_over, path="/api/anything"), 413)

    def test_a_nonsense_length_is_refused(self):
        self.assertEqual(self.raw_post("-5"), 413)
        self.assertEqual(self.raw_post("lots"), 413)

    def test_the_cap_fits_the_largest_attachment(self):
        import api as api_module

        encoded = (api_module.MAX_ATTACHMENT_BYTES + 2) // 3 * 4
        self.assertGreater(remote_server.MAX_BODY_BYTES, encoded + 1024)

    def test_the_server_still_answers_afterwards(self):
        self.raw_post(str(remote_server.MAX_BODY_BYTES + 1))
        self.assertEqual(self.post("/api/list_profiles")[0], 200)


class TestUploadPressure(RemoteServerTestCase):
    def test_too_many_large_uploads_at_once_are_told_to_wait(self):
        with mock.patch.object(remote_server, "MAX_CONCURRENT_UPLOADS", 0):
            self.serve()
        host, port = self.base[len("http://"):].split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=5)
        try:
            conn.putrequest("POST", "/api/stage_attachment")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(remote_server.MAX_SMALL_BODY_BYTES + 1))
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 503)
        finally:
            conn.close()

    def test_a_trickled_body_is_cut_off(self):
        # Each byte arrives well inside the socket timeout, so only an overall
        # deadline stops this from holding the slot forever.
        with mock.patch.object(remote_server, "BODY_DEADLINE_SECONDS", 0.3), \
             mock.patch.object(remote_server, "READ_CHUNK", 1):
            self.serve()
            host, port = self.base[len("http://"):].split(":")
            sock = socket.create_connection((host, int(port)), timeout=5)
            try:
                sock.sendall(
                    b"POST /api/list_profiles HTTP/1.1\r\nHost: x\r\n"
                    b"Content-Type: application/json\r\nContent-Length: 50\r\n\r\n"
                )
                closed = False
                for _ in range(40):
                    try:
                        sock.sendall(b" ")
                    except OSError:
                        closed = True
                        break
                    time.sleep(0.05)
                if not closed:
                    sock.settimeout(2)
                    closed = sock.recv(1024) == b""
                self.assertTrue(closed)
            finally:
                sock.close()

    def test_a_silent_client_is_dropped(self):
        # Headers, a promised body, then nothing: without a socket timeout
        # this held a thread and its buffer for as long as the client liked.
        with mock.patch.object(remote_server, "SOCKET_TIMEOUT_SECONDS", 0.5):
            self.serve()
        host, port = self.base[len("http://"):].split(":")
        sock = socket.create_connection((host, int(port)), timeout=5)
        try:
            sock.sendall(
                b"POST /api/list_profiles HTTP/1.1\r\nHost: x\r\n"
                b"Content-Type: application/json\r\nContent-Length: 10\r\n\r\n"
            )
            # The server gives up and closes: recv returns b"" well inside 5s.
            self.assertEqual(sock.recv(1024), b"")
        finally:
            sock.close()


class TestNoAuth(RemoteServerTestCase):
    """Web mode is open: the only thing a caller needs is a profile."""

    def setUp(self):
        super().setUp()
        self.serve()

    def test_any_caller_with_a_profile_is_served(self):
        status, _ = self.post("/api/get_sessions", profile=self.make_profile())
        self.assertEqual(status, 200)

    def test_a_body_of_arbitrary_bytes_is_a_clean_400(self):
        # Not valid UTF-8. json.loads() on bytes raises UnicodeDecodeError,
        # which is not a JSONDecodeError -- this used to kill the handler
        # thread and hang up with no reply, from any caller on the network.
        req = urllib.request.Request(
            f"{self.base}/api/list_profiles",
            data=b"\xe3\x28\xa1\xff",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

    def test_the_server_still_answers_after_a_bad_body(self):
        try:
            self.post("/api/list_profiles")
        except Exception:
            pass
        status, _ = self.post("/api/list_profiles")
        self.assertEqual(status, 200)

    def test_utf8_names_survive_the_round_trip(self):
        status, created = self.post("/api/create_profile", ["דנה"])
        self.assertEqual(status, 200)
        self.assertEqual(created["name"], "דנה")
        self.assertEqual(self.post("/api/list_profiles")[1][0]["name"], "דנה")

    def test_non_json_content_type_is_refused(self):
        # The one door left to close without a token: a page on another site
        # can make the browser POST here, but only as a "simple request" --
        # never application/json, which needs a preflight this server does not
        # answer. Requiring JSON costs the real UI nothing.
        status, _ = self.post(
            "/api/new_session",
            profile=self.make_profile(),
            content_type="text/plain",
        )
        self.assertEqual(status, 415)


class TestProfileEndpoints(RemoteServerTestCase):
    def setUp(self):
        super().setUp()
        self.serve()

    def test_list_is_empty_before_anyone_creates_one(self):
        status, body = self.post("/api/list_profiles")
        self.assertEqual(status, 200)
        self.assertEqual(body, [])

    def test_create_then_list(self):
        status, created = self.post("/api/create_profile", ["Matvey"])
        self.assertEqual(status, 200)
        self.assertEqual(created["name"], "Matvey")

        status, listed = self.post("/api/list_profiles")
        self.assertEqual([p["id"] for p in listed], [created["id"]])

    def test_profile_endpoints_need_no_profile_header(self):
        # They are how a caller finds out which profile to send, so requiring
        # one would be a closed loop with no way in.
        status, _ = self.post("/api/list_profiles")
        self.assertEqual(status, 200)

    def test_nameless_profile_is_refused(self):
        status, body = self.post("/api/create_profile", ["   "])
        self.assertEqual(status, 400)

    def test_session_count_is_reported_for_the_picker(self):
        profile = self.post("/api/create_profile", ["Dana"])[1]
        self.post("/api/new_session", profile=profile["id"])
        listed = self.post("/api/list_profiles")[1]
        self.assertEqual(listed[0]["session_count"], 1)


class TestProfileRouting(RemoteServerTestCase):
    def setUp(self):
        super().setUp()
        self.serve()
        self.alice = self.post("/api/create_profile", ["Alice"])[1]["id"]
        self.bob = self.post("/api/create_profile", ["Bob"])[1]["id"]

    def test_a_call_without_a_profile_is_refused(self):
        status, body = self.post("/api/get_sessions")
        self.assertEqual(status, 409)

    def test_an_unknown_profile_is_refused(self):
        status, body = self.post("/api/get_sessions", profile="not-a-profile")
        self.assertEqual(status, 409)

    def test_two_profiles_do_not_see_each_others_chats(self):
        self.post("/api/send_prompt", ["alice's secret"], profile=self.alice)

        status, bobs = self.post("/api/get_sessions", profile=self.bob)
        self.assertEqual(bobs, [])
        status, hers = self.post("/api/get_sessions", profile=self.alice)
        self.assertEqual(len(hers), 1)

    def test_each_profile_gets_its_own_history_folder(self):
        self.post("/api/send_prompt", ["hello"], profile=self.alice)
        stored = os.listdir(os.path.join(self.history_dir, self.alice))
        self.assertTrue(any(name.endswith(".json") for name in stored))
        self.assertFalse(os.path.isdir(os.path.join(self.history_dir, self.bob))
                         and os.listdir(os.path.join(self.history_dir, self.bob)))

    def test_queue_requests_carry_the_profile_as_client_id(self):
        # This is the whole routing mechanism: the server echoes client_id back
        # on the response, and each profile's Api ignores anything that is not
        # its own. Profiles ride the contract that already existed for
        # multiple app installs.
        self.post("/api/send_prompt", ["hello"], profile=self.alice)
        written = [f for f in os.listdir(self.requests_dir) if f.endswith(".json")]
        with open(os.path.join(self.requests_dir, written[0]), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["client_id"], self.alice)

    def test_the_same_profile_keeps_one_api_across_calls(self):
        # A fresh Api per request would drop the in-flight request set, so
        # every answer would look unsolicited when it came back.
        first = self.profiles.api_for(self.alice)
        self.post("/api/get_sessions", profile=self.alice)
        self.assertIs(self.profiles.api_for(self.alice), first)


if __name__ == "__main__":
    unittest.main()
