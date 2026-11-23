"""Runs the real server process against a temporary queue.

Every other test imports the pieces directly. This one starts server/main.py
the way a user does, so it catches the failures unit tests structurally cannot:
a config key that is read but never written, an import that only resolves when
the module is imported from the right directory, a heartbeat that is never
stamped. If this passes, a fresh clone works.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from api import Api

# Generous: the server polls twice a second and the machine may be loaded.
DEADLINE = 25.0


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp()
        cls.requests_dir = os.path.join(cls.tmpdir, "queue", "requests")
        cls.responses_dir = os.path.join(cls.tmpdir, "queue", "responses")
        cls.context_dir = os.path.join(cls.tmpdir, "context")
        cls.history_dir = os.path.join(cls.tmpdir, "history")
        cls.status_path = os.path.join(cls.tmpdir, "queue", "server.status.json")
        os.makedirs(cls.requests_dir)
        os.makedirs(cls.responses_dir)

        cls.config_path = os.path.join(cls.tmpdir, "config.json")
        with open(cls.config_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "requests_dir": "queue/requests",
                    "responses_dir": "queue/responses",
                    "context_dir": "context",
                    "system_prompt": "You are a helpful assistant.",
                    "context_budget_tokens": 8000,
                    "reserve_output_tokens": 1024,
                    "llm": {"enabled": False, "endpoint": ""},
                },
                handle,
            )

        cls.server = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "server", "main.py"), cls.config_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        try:
            cls.server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.server.kill()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def make_api(self):
        return Api(
            self.requests_dir,
            self.responses_dir,
            "client-e2e",
            self.history_dir,
            status_path=self.status_path,
            request_timeout=DEADLINE,
        )

    def check_alive(self):
        if self.server.poll() is not None:
            self.fail(f"server exited early:\n{self.server.stdout.read()}")

    def wait_for_reply(self, api):
        deadline = time.time() + DEADLINE
        while time.time() < deadline:
            self.check_alive()
            responses = api.poll_response()
            if responses:
                return responses[0]
            time.sleep(0.2)
        self.fail("no response within the deadline")

    def test_a_server_stamps_a_heartbeat(self):
        # Named to run first: the status file is what the UI keys its online
        # indicator off, and every later test depends on the process being up.
        deadline = time.time() + DEADLINE
        api = self.make_api()
        while time.time() < deadline:
            self.check_alive()
            status = api.get_status()
            if status["online"]:
                self.assertEqual(status["llm"], "stub")
                return
            time.sleep(0.2)
        self.fail("server never stamped a heartbeat")

    def test_b_prompt_round_trips_through_the_real_process(self):
        api = self.make_api()
        sent = api.send_prompt("Hello from the end-to-end test")
        response = self.wait_for_reply(api)

        self.assertEqual(response["request_id"], sent["request_id"])
        self.assertEqual(response["client_id"], "client-e2e")
        self.assertEqual(response["session_id"], sent["session_id"])
        self.assertEqual(response["status"], "ok")

        # The server parses text into typed blocks, so the front end never has
        # to parse markdown itself.
        kinds = [b["type"] for b in response["blocks"]]
        self.assertIn("text", kinds)
        self.assertIn("box", kinds)
        self.assertIn(
            "Hello from the end-to-end test", response["blocks"][0]["content"]
        )
        self.assertGreater(response["usage"]["context_tokens"], 0)

    def test_c_context_window_two_lives_on_the_server(self):
        api = self.make_api()
        sent = api.send_prompt("First turn")
        self.wait_for_reply(api)
        api.send_prompt("Second turn")
        self.wait_for_reply(api)

        session_id = sent["session_id"]
        with open(
            os.path.join(self.context_dir, session_id + ".json"), encoding="utf-8"
        ) as handle:
            context = json.load(handle)

        # Two exchanges, and the system prompt is NOT in the messages array --
        # it is prepended at send time so it can never be evicted.
        self.assertEqual(len(context["messages"]), 4)
        self.assertEqual(context["messages"][0]["content"], "First turn")
        self.assertEqual(context["messages"][2]["content"], "Second turn")
        self.assertNotIn("system", [m["role"] for m in context["messages"]])

        # The app's own transcript is separate and holds the same exchange.
        history = api.load_session(session_id)
        self.assertEqual(len(history["messages"]), 4)

    def test_d_processing_folder_is_left_clean(self):
        api = self.make_api()
        api.send_prompt("Cleanup check")
        self.wait_for_reply(api)

        processing = os.path.join(self.tmpdir, "queue", "processing")
        self.assertTrue(os.path.isdir(processing))
        leftovers = [f for f in os.listdir(processing) if f.endswith(".json")]
        self.assertEqual(leftovers, [])
        self.assertEqual(
            [f for f in os.listdir(self.requests_dir) if f.endswith(".json")], []
        )

    def test_e_an_attached_file_reaches_the_model(self):
        # The stub echoes the whole user message, so a file that made it into
        # context window 2 comes back in the reply.
        api = self.make_api()
        staged = api.stage_attachment("notes.txt", "dGhlIGZpbGUgYm9keQ==")  # "the file body"
        sent = api.send_prompt("what is in the file?", attachment_ids=[staged["id"]])
        response = self.wait_for_reply(api)

        self.assertEqual(response["request_id"], sent["request_id"])
        self.assertEqual(response["status"], "ok")
        echoed = " ".join(b.get("content", "") for b in response["blocks"])
        self.assertIn("the file body", echoed)
        self.assertIn("notes.txt", echoed)

    def test_f_a_code_turn_is_answered(self):
        # agent/workspace are on the wire from Task 17; the server must answer
        # them whether or not it acts on them yet.
        api = Api(
            self.requests_dir, self.responses_dir, "client-e2e", self.history_dir,
            status_path=self.status_path, request_timeout=DEADLINE, code_mode=True,
        )
        api.new_session("code")
        api.set_workspace(self.tmpdir)
        sent = api.send_prompt("look at this project")
        response = self.wait_for_reply(api)
        self.assertEqual(response["request_id"], sent["request_id"])
        self.assertEqual(response["status"], "ok")


if __name__ == "__main__":
    unittest.main()
