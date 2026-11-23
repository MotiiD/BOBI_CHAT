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
        # A Code turn with no LLM endpoint: the server answers with its stub,
        # from the folder's name alone -- it never needs the path.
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


class ScriptedModel:
    """A tiny OpenAI-compatible endpoint: GET /v1/models, and POST
    /v1/chat/completions answered from a script. Records every request."""

    def __init__(self, script):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        self.script = list(script)
        self.received = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._send({"object": "list", "data": [{"id": "fake-model", "object": "model"}]})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                outer.received.append(json.loads(self.rfile.read(length)))
                message = outer.script.pop(0) if outer.script else {"role": "assistant", "content": "(end)"}
                self._send({"choices": [{"message": message}]})

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1/chat/completions"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestCodeEndToEnd(unittest.TestCase):
    """A Code turn through the real server process, a model on the wire, the
    real tools, and the app's Allow -- the whole of HANDOFF Task 20."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp()
        cls.requests_dir = os.path.join(cls.tmpdir, "queue", "requests")
        cls.responses_dir = os.path.join(cls.tmpdir, "queue", "responses")
        cls.status_path = os.path.join(cls.tmpdir, "queue", "server.status.json")
        cls.history_dir = os.path.join(cls.tmpdir, "history")
        cls.project = os.path.join(cls.tmpdir, "project")
        os.makedirs(cls.requests_dir)
        os.makedirs(cls.responses_dir)
        os.makedirs(cls.project)
        with open(os.path.join(cls.project, "README.md"), "w", encoding="utf-8") as f:
            f.write("# Demo\n")

        def tool_call(call_id, name, **arguments):
            return {"id": call_id, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)}}

        cls.model = ScriptedModel([
            {"role": "assistant", "content": None, "tool_calls": [
                tool_call("t1", "read_file", path="README.md"),
                tool_call("t2", "write_file", path="hello.txt", content="hello from BOBI\n"),
            ]},
            {"role": "assistant", "content": "Read the README and created hello.txt."},
        ])

        config_path = os.path.join(cls.tmpdir, "config.json")
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump({
                "requests_dir": "queue/requests",
                "responses_dir": "queue/responses",
                "context_dir": "context",
                "context_budget_tokens": 16000,
                "reserve_output_tokens": 1024,
                "llm": {"enabled": True, "endpoint": cls.model.url, "api_key": "k",
                        "model": "fake-model", "models": ["fake-model"], "max_retries": 0},
            }, f)
        cls.server = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "server", "main.py"), config_path],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        try:
            cls.server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.server.kill()
        cls.model.stop()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def wait_for_reply(self, api):
        deadline = time.time() + DEADLINE
        while time.time() < deadline:
            if self.server.poll() is not None:
                self.fail(f"server exited early:\n{self.server.stdout.read()}")
            responses = api.poll_response()
            if responses:
                return responses[0]
            time.sleep(0.2)
        self.fail("no response within the deadline")

    def wait_for(self, api, wanted):
        """Poll until a result matching `wanted` arrives; returns it."""
        deadline = time.time() + DEADLINE
        while time.time() < deadline:
            if self.server.poll() is not None:
                self.fail(f"server exited early:\n{self.server.stdout.read()}")
            for result in api.poll_response():
                if wanted(result):
                    return result
            time.sleep(0.2)
        self.fail("no response within the deadline")

    def test_a_change_waits_for_allow_then_happens(self):
        api = Api(self.requests_dir, self.responses_dir, "client-code", self.history_dir,
                  status_path=self.status_path, request_timeout=DEADLINE, code_mode=True)
        api.new_session("code")
        api.set_workspace(self.project)
        sent = api.send_prompt("Say hello in a file")

        # The server relays the model's calls; the app runs them.
        relayed = self.wait_for(api, lambda r: not r.get("update"))
        self.assertEqual(relayed["status"], "tool_calls", relayed)
        self.assertEqual(relayed["pending_request_id"], sent["request_id"])
        paused = self.wait_for(api, lambda r: r.get("update")
                               and r["message"]["status"] == "needs_approval")
        kinds = [b["type"] for b in paused["message"]["blocks"]]
        self.assertEqual(kinds, ["tool", "approval"])
        self.assertIn("# Demo", paused["message"]["blocks"][0]["output"])
        self.assertIn("+hello from BOBI", paused["message"]["blocks"][1]["body"])
        self.assertFalse(os.path.exists(os.path.join(self.project, "hello.txt")))

        api.approve(sent["request_id"], "allow")
        final = self.wait_for(api, lambda r: not r.get("update"))
        self.assertEqual(final["status"], "ok", final)
        self.assertEqual(final["blocks"][-1]["content"], "Read the README and created hello.txt.")
        with open(os.path.join(self.project, "hello.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "hello from BOBI\n")

        # The model was offered the tools, and saw both calls answered.
        first, second = self.model.received
        self.assertIn("write_file", [t["function"]["name"] for t in first["tools"]])
        answered = [m["tool_call_id"] for m in second["messages"] if m["role"] == "tool"]
        self.assertEqual(answered, ["t1", "t2"])
        self.assertIn("# Demo", second["messages"][-2]["content"])
        # It was told the folder's name -- and the path never left the app.
        self.assertIn('"project"', first["messages"][0]["content"])
        for sent_to_model in self.model.received:
            self.assertNotIn(self.tmpdir, json.dumps(sent_to_model))
            self.assertNotIn(json.dumps(self.tmpdir)[1:-1], json.dumps(sent_to_model))

        # Context window 2: the question and the final answer, nothing between.
        with open(os.path.join(self.tmpdir, "context", sent["session_id"] + ".json"),
                  encoding="utf-8") as f:
            stored = json.load(f)["messages"]
        self.assertEqual([m["role"] for m in stored], ["user", "assistant"])
        self.assertIn("[Tools used this turn:", stored[1]["content"])
        self.assertFalse(os.path.exists(
            os.path.join(self.tmpdir, "context", sent["session_id"] + ".agent.json")))

        # And the transcript holds the whole turn in order.
        transcript = api.load_session(sent["session_id"])["messages"]
        self.assertEqual([m["role"] for m in transcript], ["user", "bot", "bot"])
        self.assertEqual(transcript[1]["status"], "tools_done")
        self.assertEqual(transcript[1]["blocks"][1]["decision"], "allow")
        self.assertEqual(transcript[1]["blocks"][-1]["content"], "Created hello.txt")
        self.assertEqual(transcript[2]["turn_of"], sent["request_id"])


if __name__ == "__main__":
    unittest.main()
