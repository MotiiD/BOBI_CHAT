"""Tests for the LLM HTTP client, against a real local HTTP server.

Mocking urlopen would prove nothing about the part that actually breaks --
timeouts, status handling, retry timing. So these spin up a stdlib
http.server that returns scripted responses.
"""

import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

from llm_client import LLMClient, LLMError, make_client


def ok_body(text="hello there"):
    return json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]})


class FakeLLM:
    """An HTTP server that replays a script of responses, one per request."""

    def __init__(self, script):
        self.script = list(script)
        self.received = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                server.received.append(
                    {"headers": dict(self.headers), "body": json.loads(raw or b"{}")}
                )

                step = server.script.pop(0) if server.script else (200, ok_body(), {})
                status, body, headers = step
                if callable(body):
                    body = body()

                encoded = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *args):
                pass  # keep the test output clean

        class QuietServer(HTTPServer):
            def handle_error(self, request, client_address):
                pass  # the timeout test hangs up mid-reply; that is the point

        self.httpd = QuietServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/v1/chat/completions"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class ClientTestCase(unittest.TestCase):
    """Shared setup: a scripted server and a client that never really sleeps."""

    def make(self, script, **overrides):
        self.server = FakeLLM(script)
        self.addCleanup(self.server.stop)

        settings = {
            "endpoint": self.server.url,
            "model": "test-model",
            "api_key": "secret-key-123",
            "max_retries": 3,
            "backoff_seconds": 0.01,
            "connect_timeout": 2,
            "read_timeout": 5,
        }
        settings.update(overrides)
        client = LLMClient(settings)

        self.slept = []
        client._sleep = self.slept.append
        return client


MESSAGES = [
    {"role": "system", "content": "You are helpful."},
    {"role": "user", "content": "hi"},
]


class TestHappyPath(ClientTestCase):
    def test_returns_reply_text(self):
        client = self.make([(200, ok_body("the answer"), {})])
        self.assertEqual(client.complete(MESSAGES), "the answer")

    def test_sends_the_context_window_verbatim(self):
        client = self.make([(200, ok_body(), {})])
        client.complete(MESSAGES)

        body = self.server.received[0]["body"]
        self.assertEqual(body["messages"], MESSAGES)
        self.assertEqual(body["model"], "test-model")
        self.assertIs(body["stream"], False)

    def test_sends_auth_header(self):
        client = self.make([(200, ok_body(), {})])
        client.complete(MESSAGES)
        headers = self.server.received[0]["headers"]
        self.assertEqual(headers["Authorization"], "Bearer secret-key-123")

    def test_non_ascii_survives_the_round_trip(self):
        client = self.make([(200, ok_body("שלום"), {})])
        self.assertEqual(client.complete([{"role": "user", "content": "שלום"}]), "שלום")
        self.assertEqual(self.server.received[0]["body"]["messages"][0]["content"], "שלום")


class TestRetry(ClientTestCase):
    def test_retries_on_500_then_succeeds(self):
        client = self.make(
            [(500, "boom", {}), (503, "still boom", {}), (200, ok_body("finally"), {})]
        )
        self.assertEqual(client.complete(MESSAGES), "finally")
        self.assertEqual(len(self.slept), 2)

    def test_backoff_is_exponential(self):
        client = self.make([(500, "x", {}), (500, "x", {}), (200, ok_body(), {})])
        client.complete(MESSAGES)
        self.assertLess(self.slept[0], self.slept[1])

    def test_retry_after_header_wins(self):
        client = self.make(
            [(429, "slow down", {"Retry-After": "7"}), (200, ok_body(), {})]
        )
        client.complete(MESSAGES)
        self.assertEqual(self.slept, [7.0])

    def test_absurd_retry_after_is_capped(self):
        # A ten-minute wait is not something a chat user will sit through.
        client = self.make(
            [(429, "slow down", {"Retry-After": "600"}), (200, ok_body(), {})]
        )
        client.complete(MESSAGES)
        self.assertLessEqual(self.slept[0], 30.0)

    def test_gives_up_after_max_retries(self):
        client = self.make([(500, "boom", {})] * 10, max_retries=2)
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "server")
        self.assertEqual(len(self.server.received), 3)  # first try + 2 retries

    def test_auth_failure_is_not_retried(self):
        client = self.make([(401, "bad key", {})] * 5)
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "auth")
        self.assertEqual(len(self.server.received), 1)

    def test_bad_request_is_not_retried(self):
        # A 400 means our payload shape is wrong. Retrying cannot fix that.
        client = self.make([(400, "unknown field", {})] * 5)
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "request")
        self.assertEqual(len(self.server.received), 1)


class TestBadResponses(ClientTestCase):
    def test_non_json_body(self):
        client = self.make([(200, "<html>gateway</html>", {})])
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "bad_response")

    def test_unexpected_shape(self):
        client = self.make([(200, json.dumps({"result": "hi"}), {})])
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "bad_response")

    def test_empty_content_is_an_error_not_an_empty_reply(self):
        # Returning "" here would store an empty assistant turn and quietly
        # corrupt the context for every later turn in the session.
        client = self.make([(200, ok_body("   "), {})])
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "bad_response")

    def test_legacy_completions_shape_still_reads(self):
        body = json.dumps({"choices": [{"text": "older style"}]})
        client = self.make([(200, body, {})])
        self.assertEqual(client.complete(MESSAGES), "older style")


class TestNetwork(unittest.TestCase):
    def test_unreachable_host_is_retried_then_reported(self):
        # Port 1 on loopback refuses instantly -- no waiting for a real timeout.
        client = LLMClient(
            {
                "endpoint": "http://127.0.0.1:1/v1/chat/completions",
                "max_retries": 2,
                "backoff_seconds": 0.01,
                "connect_timeout": 1,
            }
        )
        slept = []
        client._sleep = slept.append

        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "network")
        self.assertEqual(len(slept), 2)

    def test_slow_model_times_out_and_is_not_retried(self):
        def slow():
            time.sleep(1.5)
            return ok_body()

        server = FakeLLM([(200, slow, {})])
        self.addCleanup(server.stop)
        client = LLMClient(
            {"endpoint": server.url, "read_timeout": 0.3, "max_retries": 3}
        )
        slept = []
        client._sleep = slept.append

        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "timeout")
        self.assertEqual(slept, [], "retrying a slow model just doubles the wait")


class TestSecrets(ClientTestCase):
    def test_api_key_is_redacted_from_errors(self):
        # An endpoint that echoes the request back would otherwise leak the key
        # straight into the server log.
        client = self.make([(500, "rejected key secret-key-123", {})], max_retries=0)
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertNotIn("secret-key-123", str(caught.exception))
        self.assertIn("***", str(caught.exception))

    def test_user_message_never_leaks_internals(self):
        client = self.make([(500, "http://internal-host/v1 exploded", {})], max_retries=0)
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertNotIn("internal-host", caught.exception.user_message())


class TestMakeClient(unittest.TestCase):
    """A fresh clone with no credentials must still run, on the stub."""

    def test_disabled_returns_none(self):
        config = {"llm": {"enabled": False, "endpoint": "http://x/v1"}}
        self.assertIsNone(make_client(config))

    def test_missing_endpoint_returns_none(self):
        self.assertIsNone(make_client({"llm": {"enabled": True, "endpoint": "  "}}))

    def test_missing_llm_section_returns_none(self):
        self.assertIsNone(make_client({}))

    def test_enabled_builds_a_client(self):
        config = {"llm": {"enabled": True, "endpoint": "http://x:9/v1", "model": "m"}}
        client = make_client(config)
        self.assertIsInstance(client, LLMClient)
        self.assertEqual(client.model, "m")

    def test_api_key_comes_from_the_environment(self):
        # Keeping the key out of config.json is the point -- config.json is the
        # file most likely to end up in version control.
        config = {
            "llm": {
                "enabled": True,
                "endpoint": "http://x:9/v1",
                "api_key_env": "TEST_LLM_KEY",
            }
        }
        client = make_client(config, environ={"TEST_LLM_KEY": "from-env"})
        self.assertEqual(client.api_key, "from-env")

    def test_explicit_key_beats_the_environment(self):
        config = {
            "llm": {
                "enabled": True,
                "endpoint": "http://x:9/v1",
                "api_key": "inline",
                "api_key_env": "TEST_LLM_KEY",
            }
        }
        client = make_client(config, environ={"TEST_LLM_KEY": "from-env"})
        self.assertEqual(client.api_key, "inline")

    def test_bad_scheme_is_rejected_loudly(self):
        config = {"llm": {"enabled": True, "endpoint": "ftp://x/v1"}}
        with self.assertRaises(LLMError) as caught:
            make_client(config)
        self.assertEqual(caught.exception.kind, "config")


if __name__ == "__main__":
    unittest.main()
