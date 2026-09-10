"""End-to-end test of routing and session history without opening a PyWebview window."""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from api import Api


class TestRouting(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.requests_dir = os.path.join(self.tmpdir, "requests")
        self.responses_dir = os.path.join(self.tmpdir, "responses")
        self.history_dir = os.path.join(self.tmpdir, "history")
        os.makedirs(self.requests_dir)
        os.makedirs(self.responses_dir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _make_api(self, client_id="client-AAA"):
        return Api(self.requests_dir, self.responses_dir, client_id, self.history_dir)

    def _simulate_server(self):
        for fname in os.listdir(self.requests_dir):
            if not fname.endswith(".json"):
                continue
            path = os.path.join(self.requests_dir, fname)
            with open(path) as f:
                request = json.load(f)
            os.remove(path)
            response = {
                "request_id": request["request_id"],
                "client_id": request["client_id"],
                "session_id": request.get("session_id", ""),
                "status": "ok",
                "blocks": [{"type": "text", "content": f"You said: {request['prompt']}"}],
                "created_at": "2024-01-01T00:00:00Z",
            }
            resp_path = os.path.join(self.responses_dir, f"{response['request_id']}.json")
            tmp_path = resp_path + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(response, f)
            os.replace(tmp_path, resp_path)

    # ── Routing ──

    def test_send_and_receive_correct_response(self):
        api = self._make_api()
        result = api.send_prompt("Hello world")
        request_id = result["request_id"]

        self.assertTrue(os.path.exists(
            os.path.join(self.requests_dir, f"{request_id}.json")))

        self._simulate_server()

        responses = api.poll_response()
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["request_id"], request_id)
        self.assertEqual(responses[0]["client_id"], "client-AAA")
        self.assertEqual(responses[0]["blocks"][0]["content"], "You said: Hello world")

        self.assertFalse(os.path.exists(
            os.path.join(self.responses_dir, f"{request_id}.json")))

    def test_ignores_response_for_different_client(self):
        api = self._make_api()
        result = api.send_prompt("Test")

        foreign_response = {
            "request_id": "foreign-req-id",
            "client_id": "client-BBB",
            "session_id": "foreign-session",
            "status": "ok",
            "blocks": [{"type": "text", "content": "Not for you"}],
            "created_at": "2024-01-01T00:00:00Z",
        }
        foreign_path = os.path.join(self.responses_dir, "foreign-req-id.json")
        with open(foreign_path, "w") as f:
            json.dump(foreign_response, f)

        responses = api.poll_response()
        self.assertEqual(len(responses), 0)
        self.assertTrue(os.path.exists(foreign_path))

        self._simulate_server()
        responses = api.poll_response()
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["request_id"], result["request_id"])

    def test_ignores_tmp_and_gitkeep(self):
        api = self._make_api()
        api.send_prompt("Ignored")
        for name in [".gitkeep", "something.json.tmp", "notes.txt"]:
            with open(os.path.join(self.responses_dir, name), "w") as f:
                f.write("{}")
        responses = api.poll_response()
        self.assertEqual(len(responses), 0)

    # ── Sessions ──

    def test_send_prompt_auto_creates_session(self):
        api = self._make_api()
        self.assertEqual(len(api.get_sessions()), 0)

        result = api.send_prompt("First message")
        self.assertIn("session_id", result)
        self.assertEqual(len(api.get_sessions()), 1)
        self.assertEqual(api.get_sessions()[0]["title"], "First message")

    def test_request_json_includes_session_id(self):
        api = self._make_api()
        result = api.send_prompt("Check JSON")
        request_id = result["request_id"]

        with open(os.path.join(self.requests_dir, f"{request_id}.json")) as f:
            request = json.load(f)

        self.assertEqual(request["session_id"], result["session_id"])
        self.assertEqual(request["client_id"], "client-AAA")

    def test_session_history_persists_across_restart(self):
        api = self._make_api()
        result = api.send_prompt("Hello")
        session_id = result["session_id"]
        self._simulate_server()
        api.poll_response()

        api2 = self._make_api()
        sessions = api2.get_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], session_id)

        loaded = api2.load_session(session_id)
        self.assertEqual(len(loaded["messages"]), 2)
        self.assertEqual(loaded["messages"][0]["role"], "user")
        self.assertEqual(loaded["messages"][0]["text"], "Hello")
        self.assertEqual(loaded["messages"][1]["role"], "bot")
        # Bot turns keep their blocks, so a reloaded session re-renders exactly
        # as it first appeared -- code blocks stay code, boxes stay boxes.
        self.assertEqual(
            loaded["messages"][1]["blocks"][0]["content"], "You said: Hello"
        )

    def test_multiple_sessions_stay_separate(self):
        api = self._make_api()

        r1 = api.send_prompt("Session one")
        sid1 = r1["session_id"]
        self._simulate_server()
        api.poll_response()

        api.new_session()
        r2 = api.send_prompt("Session two")
        sid2 = r2["session_id"]
        self._simulate_server()
        api.poll_response()

        self.assertNotEqual(sid1, sid2)
        self.assertEqual(len(api.get_sessions()), 2)

        s1 = api.load_session(sid1)
        self.assertEqual(len(s1["messages"]), 2)
        self.assertEqual(s1["messages"][0]["text"], "Session one")

        s2 = api.load_session(sid2)
        self.assertEqual(len(s2["messages"]), 2)
        self.assertEqual(s2["messages"][0]["text"], "Session two")

    def test_different_clients_dont_see_each_others_sessions(self):
        api_a = self._make_api("client-AAA")
        api_a.send_prompt("AAA message")
        self._simulate_server()
        api_a.poll_response()

        api_b = self._make_api("client-BBB")
        self.assertEqual(len(api_b.get_sessions()), 0)


if __name__ == "__main__":
    unittest.main()
