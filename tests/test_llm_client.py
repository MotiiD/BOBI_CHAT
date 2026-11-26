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
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

from llm_client import (
    LLMClient,
    LLMError,
    OpenAIClient,
    make_client,
    parse_reply,
    tool_result_message,
)

try:
    import openai as _openai_probe  # noqa: F401

    HAVE_OPENAI = True
except ImportError:
    HAVE_OPENAI = False


def ok_body(text="hello there"):
    return json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]})


def models_body(*ids):
    """A GET /v1/models reply in the shape OpenAI-compatible providers send."""
    return json.dumps(
        {
            "object": "list",
            "data": [
                {"id": i, "object": "model", "created": 12456446, "owned_by": "llm_some"}
                for i in ids
            ],
        }
    )


class FakeLLM:
    """An HTTP server that replays a script of responses, one per request."""

    def __init__(self, script):
        self.script = list(script)
        self.received = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                server.received.append(
                    {"headers": dict(self.headers), "body": None, "path": self.path,
                     "method": "GET"}
                )
                self._reply()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                server.received.append(
                    {
                        "headers": dict(self.headers),
                        "body": json.loads(raw or b"{}"),
                        "path": self.path,
                        "method": "POST",
                    }
                )
                self._reply()

            def _reply(self):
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

    def test_default_is_the_hand_rolled_client(self):
        # use_openai_api absent must mean LLMClient -- a fresh clone can run
        # this path with nothing beyond pywebview installed.
        config = {"llm": {"enabled": True, "endpoint": "http://x:9/v1", "use_openai_api": False}}
        self.assertIsInstance(make_client(config), LLMClient)

    def test_non_boolean_use_openai_api_is_rejected_loudly(self):
        # The dangerous case: the STRING "false" is truthy in Python, so a
        # stray pair of quotes would silently switch transport.
        for value in ("false", "true", 1, None, "yes"):
            config = {"llm": {"enabled": True, "endpoint": "http://x:9/v1", "use_openai_api": value}}
            with self.assertRaises(LLMError, msg=repr(value)) as caught:
                make_client(config)
            self.assertEqual(caught.exception.kind, "config")


class TestListModels(ClientTestCase):
    def test_returns_the_ids_in_order(self):
        client = self.make([(200, models_body("gpt", "llama-3"), {})])
        self.assertEqual(client.list_models(), ["gpt", "llama-3"])

    def test_gets_v1_models_next_to_the_chat_endpoint(self):
        client = self.make([(200, models_body("gpt"), {})])
        client.list_models()
        sent = self.server.received[0]
        self.assertEqual(sent["method"], "GET")
        self.assertEqual(sent["path"], "/v1/models")

    def test_sends_auth_header(self):
        client = self.make([(200, models_body("gpt"), {})])
        client.list_models()
        self.assertEqual(
            _header(self.server.received[0]["headers"], "Authorization"),
            "Bearer secret-key-123",
        )

    def test_models_endpoint_overrides_the_derived_url(self):
        self.make([(200, models_body("gpt"), {})])
        host, port = self.server.httpd.server_address[:2]
        client = LLMClient(
            {
                "endpoint": self.server.url,
                "models_endpoint": f"http://{host}:{port}/custom/list",
            }
        )
        client.list_models()
        self.assertEqual(self.server.received[0]["path"], "/custom/list")

    def test_skips_entries_without_an_id_and_duplicates(self):
        body = json.dumps({"data": [{"id": "a"}, {"object": "model"}, {"id": "a"}, "x", {"id": "b"}]})
        client = self.make([(200, body, {})])
        self.assertEqual(client.list_models(), ["a", "b"])

    def test_not_a_list_is_bad_response(self):
        client = self.make([(200, json.dumps({"object": "list"}), {})])
        with self.assertRaises(LLMError) as caught:
            client.list_models()
        self.assertEqual(caught.exception.kind, "bad_response")

    def test_http_error_is_classified_and_not_retried(self):
        client = self.make([(401, "nope", {}), (200, models_body("gpt"), {})])
        with self.assertRaises(LLMError) as caught:
            client.list_models()
        self.assertEqual(caught.exception.kind, "auth")
        self.assertEqual(len(self.server.received), 1)


class TestModelsUrl(unittest.TestCase):
    def test_derived_from_the_chat_endpoint(self):
        client = LLMClient({"endpoint": "https://llm.example/v1/chat/completions"})
        self.assertEqual(client.models_endpoint, "https://llm.example/v1/models")


def _header(headers, name):
    """Case-insensitive header lookup.

    LLMClient sends the exact case build_headers() writes ("Authorization");
    the openai SDK's own transport sends lowercase ("authorization"). Both are
    the same header per the HTTP spec, so the tests that cover both clients
    read it the same way rather than pinning either transport's casing.
    """
    wanted = name.lower()
    return next((v for k, v in headers.items() if k.lower() == wanted), None)


@unittest.skipUnless(HAVE_OPENAI, "pip install openai to run these")
class OpenAIClientTestCase(unittest.TestCase):
    """Shared setup for OpenAIClient, mirroring ClientTestCase above."""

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
        client = OpenAIClient(settings)

        self.slept = []
        client._sleep = self.slept.append
        return client


class TestOpenAIClientHappyPath(OpenAIClientTestCase):
    def test_returns_reply_text(self):
        client = self.make([(200, ok_body("the answer"), {})])
        self.assertEqual(client.complete(MESSAGES), "the answer")

    def test_sends_the_context_window_verbatim(self):
        client = self.make([(200, ok_body(), {})])
        client.complete(MESSAGES)

        body = self.server.received[0]["body"]
        self.assertEqual(body["messages"], MESSAGES)
        self.assertEqual(body["model"], "test-model")

    def test_sends_auth_header(self):
        client = self.make([(200, ok_body(), {})])
        client.complete(MESSAGES)
        headers = self.server.received[0]["headers"]
        self.assertEqual(_header(headers, "Authorization"), "Bearer secret-key-123")

    def test_non_ascii_survives_the_round_trip(self):
        client = self.make([(200, ok_body("שלום"), {})])
        self.assertEqual(client.complete([{"role": "user", "content": "שלום"}]), "שלום")
        self.assertEqual(self.server.received[0]["body"]["messages"][0]["content"], "שלום")

    def test_per_request_model_override_reaches_the_wire(self):
        client = self.make([(200, ok_body(), {})])
        client.complete(MESSAGES, model="a-different-model")
        self.assertEqual(self.server.received[0]["body"]["model"], "a-different-model")


class TestOpenAIClientListModels(OpenAIClientTestCase):
    def test_returns_the_ids_from_v1_models(self):
        client = self.make([(200, models_body("gpt", "llama-3"), {})])
        self.assertEqual(client.list_models(), ["gpt", "llama-3"])
        self.assertEqual(self.server.received[0]["path"], "/v1/models")

    def test_http_error_is_classified(self):
        client = self.make([(401, json.dumps({"error": "nope"}), {})])
        with self.assertRaises(LLMError) as caught:
            client.list_models()
        self.assertEqual(caught.exception.kind, "auth")


class TestOpenAIClientRetry(OpenAIClientTestCase):
    def test_retries_on_500_then_succeeds(self):
        client = self.make(
            [(500, "boom", {}), (503, "still boom", {}), (200, ok_body("finally"), {})]
        )
        self.assertEqual(client.complete(MESSAGES), "finally")
        self.assertEqual(len(self.slept), 2)

    def test_retry_after_header_wins(self):
        client = self.make([(429, "slow down", {"Retry-After": "7"}), (200, ok_body(), {})])
        client.complete(MESSAGES)
        self.assertEqual(self.slept, [7.0])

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
        client = self.make([(400, "unknown field", {})] * 5)
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "request")
        self.assertEqual(len(self.server.received), 1)


class TestOpenAIClientBadResponses(OpenAIClientTestCase):
    def test_unexpected_shape(self):
        client = self.make([(200, json.dumps({"result": "hi"}), {})])
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "bad_response")

    def test_empty_content_is_an_error_not_an_empty_reply(self):
        client = self.make([(200, ok_body("   "), {})])
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "bad_response")


@unittest.skipUnless(HAVE_OPENAI, "pip install openai to run these")
class TestOpenAIClientNetwork(unittest.TestCase):
    """The phase distinction OpenAIClient reconstructs from httpx's own
    exception names -- see OpenAIClient._phase()'s docstring for why this is
    not guesswork: it was verified against a real local server for both
    phases before being relied on here."""

    def test_connection_refused_is_network_and_is_retried(self):
        # Port 1 on loopback refuses instantly -- no waiting for a real
        # timeout. A generous connect_timeout keeps the refusal from racing
        # the timeout clock and being misread as a connect timeout instead
        # (both are "network" here regardless, but this keeps the test
        # unambiguous about which path it is exercising).
        client = OpenAIClient(
            {
                "endpoint": "http://127.0.0.1:1/v1",
                "api_key": "k",
                "max_retries": 2,
                "backoff_seconds": 0.01,
                "connect_timeout": 30,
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
        client = OpenAIClient(
            {
                "endpoint": server.url,
                "api_key": "k",
                "read_timeout": 0.3,
                "connect_timeout": 2,
                "max_retries": 3,
            }
        )
        slept = []
        client._sleep = slept.append

        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertEqual(caught.exception.kind, "timeout")
        self.assertEqual(slept, [], "retrying a slow model just doubles the wait")


class TestOpenAIClientSecrets(OpenAIClientTestCase):
    def test_api_key_is_redacted_from_errors(self):
        client = self.make([(500, "rejected key secret-key-123", {})], max_retries=0)
        with self.assertRaises(LLMError) as caught:
            client.complete(MESSAGES)
        self.assertNotIn("secret-key-123", str(caught.exception))
        self.assertIn("***", str(caught.exception))


class TestOpenAIClientConstruction(unittest.TestCase):
    """These do not need the package installed: every case here raises
    before OpenAIClient reaches _import_openai_sdk()."""

    def test_missing_endpoint_is_a_config_error(self):
        with self.assertRaises(LLMError) as caught:
            OpenAIClient({"api_key": "k"})
        self.assertEqual(caught.exception.kind, "config")

    def test_missing_api_key_is_a_config_error_not_an_sdk_crash(self):
        # LLMClient tolerates an empty key (it just omits the Authorization
        # header); the SDK refuses to construct without one. This has to be a
        # clear message pointing at config.json, not the SDK's own generic
        # "missing credentials" exception leaking out uncaught.
        with self.assertRaises(LLMError) as caught:
            OpenAIClient({"endpoint": "http://x/v1", "api_key": ""})
        self.assertEqual(caught.exception.kind, "config")
        self.assertIn("api_key", str(caught.exception))

    def test_missing_package_is_a_clear_config_error(self):
        # Forces `import openai` to fail regardless of whether it is actually
        # installed in this environment, so this test means the same thing on
        # every machine that runs the suite.
        with mock.patch.dict(sys.modules, {"openai": None}):
            with self.assertRaises(LLMError) as caught:
                OpenAIClient({"endpoint": "http://x/v1", "api_key": "k"})
        self.assertEqual(caught.exception.kind, "config")
        self.assertIn("pip install openai", str(caught.exception))


@unittest.skipUnless(HAVE_OPENAI, "pip install openai to run these")
class TestOpenAIClientEndpointTrimming(unittest.TestCase):
    """_base_url_from_endpoint(): llm.endpoint is documented everywhere as the
    FULL url including the path, but the SDK re-appends '/chat/completions'
    itself -- so a configured endpoint ending in that suffix must not get it
    twice on the wire."""

    def test_chat_completions_suffix_is_not_doubled(self):
        server = FakeLLM([(200, ok_body("ok"), {})])
        self.addCleanup(server.stop)
        client = OpenAIClient({"endpoint": server.url, "api_key": "k"})
        client.complete(MESSAGES)
        self.assertEqual(server.received[0]["path"], "/v1/chat/completions")


class TestMakeClientOpenAIWiring(unittest.TestCase):
    """make_client()'s choice of class -- the tests that need the real
    package to actually complete a call live in OpenAIClientTestCase above."""

    def test_use_openai_api_false_or_absent_builds_llmclient(self):
        for llm in ({"enabled": True, "endpoint": "http://x:9/v1"},
                    {"enabled": True, "endpoint": "http://x:9/v1", "use_openai_api": False}):
            self.assertIsInstance(make_client({"llm": llm}), LLMClient)

    @unittest.skipUnless(HAVE_OPENAI, "pip install openai to run these")
    def test_use_openai_api_true_builds_openai_client(self):
        config = {
            "llm": {
                "enabled": True,
                "endpoint": "http://x:9/v1",
                "use_openai_api": True,
                "api_key": "k",
                "model": "m",
            }
        }
        client = make_client(config)
        self.assertIsInstance(client, OpenAIClient)
        self.assertEqual(client.model, "m")


# -- Tool calls (HANDOFF Task 18) --

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    }
]


def tool_call(call_id="call_1", name="read_file", arguments='{"path": "a.py"}', **extra):
    call = {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}
    call.update(extra)
    return call


def tool_body(calls, content=None):
    return json.dumps({
        "choices": [{
            "message": {"role": "assistant", "content": content, "tool_calls": calls},
            "finish_reason": "tool_calls",
        }]
    })


class ToolCallTests:
    """Run against both clients: server/main.py must not care which it holds."""

    def test_the_tools_reach_the_wire(self):
        client = self.make([(200, ok_body(), {})])
        client.complete_with_tools(MESSAGES, TOOLS)
        body = self.server.received[0]["body"]
        self.assertEqual(body["tools"], TOOLS)
        self.assertEqual(body["tool_choice"], "auto")
        self.assertEqual(body["messages"], MESSAGES)

    def test_a_plain_chat_turn_offers_no_tools(self):
        client = self.make([(200, ok_body(), {})])
        client.complete(MESSAGES)
        body = self.server.received[0]["body"]
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)

    def test_a_tool_call_is_read(self):
        client = self.make([(200, tool_body([tool_call()]), {})])
        reply = client.complete_with_tools(MESSAGES, TOOLS)
        self.assertEqual(reply["text"], "")
        self.assertEqual(len(reply["tool_calls"]), 1)
        call = reply["tool_calls"][0]
        self.assertEqual((call["id"], call["name"]), ("call_1", "read_file"))
        self.assertEqual(call["arguments"], {"path": "a.py"})

    def test_several_calls_and_some_text(self):
        calls = [tool_call("c1", arguments='{"path": "a.py"}'),
                 tool_call("c2", arguments='{"path": "b.py"}')]
        client = self.make([(200, tool_body(calls, content="Reading both."), {})])
        reply = client.complete_with_tools(MESSAGES, TOOLS)
        self.assertEqual(reply["text"], "Reading both.")
        self.assertEqual([c["id"] for c in reply["tool_calls"]], ["c1", "c2"])

    def test_an_answer_without_calls_is_just_text(self):
        client = self.make([(200, ok_body("All done."), {})])
        reply = client.complete_with_tools(MESSAGES, TOOLS)
        self.assertEqual((reply["text"], reply["tool_calls"]), ("All done.", []))
        self.assertNotIn("tool_calls", reply["assistant_message"])

    def test_bad_json_arguments_do_not_fail_the_call(self):
        # The model wrote broken JSON; the agent tells it so in the result.
        client = self.make([(200, tool_body([tool_call(arguments='{"path": ')]), {})])
        call = client.complete_with_tools(MESSAGES, TOOLS)["tool_calls"][0]
        self.assertIsNone(call["arguments"])
        self.assertEqual(call["raw_arguments"], '{"path": ')

    def test_empty_arguments_are_an_empty_object(self):
        client = self.make([(200, tool_body([tool_call(arguments="")]), {})])
        self.assertEqual(client.complete_with_tools(MESSAGES, TOOLS)["tool_calls"][0]["arguments"], {})

    def test_neither_text_nor_calls_is_an_error(self):
        # Its own kind, so the agent loop can ask again once (thinking models
        # send this when their reasoning used up max_tokens).
        client = self.make([(200, tool_body([], content="  "), {})])
        with self.assertRaises(LLMError) as caught:
            client.complete_with_tools(MESSAGES, TOOLS)
        self.assertEqual(caught.exception.kind, "empty_reply")

    def test_the_same_retry_policy_applies(self):
        client = self.make([(503, "busy", {}), (200, tool_body([tool_call()]), {})])
        reply = client.complete_with_tools(MESSAGES, TOOLS)
        self.assertEqual(len(reply["tool_calls"]), 1)
        self.assertEqual(len(self.slept), 1)

    def test_a_round_trip_sends_the_call_and_its_result_back(self):
        # Gemini attaches a thought signature to each call and rejects the
        # next request if it does not come back exactly as sent.
        signed = tool_call(extra_content={"google": {"thought_signature": "c2ln"}})
        client = self.make([(200, tool_body([signed]), {}), (200, ok_body("It defines x."), {})])

        reply = client.complete_with_tools(MESSAGES, TOOLS)
        follow_up = MESSAGES + [reply["assistant_message"]] + [
            client.tool_result_message(call, "x = 1") for call in reply["tool_calls"]
        ]
        final = client.complete_with_tools(follow_up, TOOLS)

        self.assertEqual(final["text"], "It defines x.")
        sent = self.server.received[1]["body"]["messages"]
        self.assertEqual(sent[-2]["role"], "assistant")
        self.assertEqual(
            sent[-2]["tool_calls"][0]["extra_content"], {"google": {"thought_signature": "c2ln"}}
        )
        self.assertEqual(sent[-1], {"role": "tool", "tool_call_id": "call_1", "content": "x = 1"})


class TestToolCalls(ToolCallTests, ClientTestCase):
    def test_arguments_sent_as_an_object_are_accepted(self):
        # Some OpenAI-compatible servers send the object, not a JSON string.
        client = self.make([(200, tool_body([tool_call(arguments={"path": "a.py"})]), {})])
        call = client.complete_with_tools(MESSAGES, TOOLS)["tool_calls"][0]
        self.assertEqual(call["arguments"], {"path": "a.py"})


class TestOpenAIClientToolCalls(ToolCallTests, OpenAIClientTestCase):
    pass


class TestParseReply(unittest.TestCase):
    def test_a_missing_id_is_filled_in_on_both_sides(self):
        call = tool_call()
        del call["id"]
        reply = parse_reply({"role": "assistant", "content": None, "tool_calls": [call]})
        self.assertEqual(reply["tool_calls"][0]["id"], "call_0")
        self.assertEqual(reply["assistant_message"]["tool_calls"][0]["id"], "call_0")

    def test_content_given_as_parts(self):
        reply = parse_reply({"role": "assistant",
                             "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]})
        self.assertEqual(reply["text"], "ab")

    def test_a_call_with_no_name_is_kept_for_the_agent_to_answer(self):
        reply = parse_reply({"role": "assistant", "tool_calls": [{"id": "x", "function": {}}]})
        self.assertEqual(reply["tool_calls"][0]["name"], "")

    def test_garbage_is_a_bad_response(self):
        for message in (None, "text", {"tool_calls": "nope"}, {"tool_calls": ["nope"]}):
            with self.assertRaises(LLMError, msg=repr(message)) as caught:
                parse_reply(message)
            self.assertEqual(caught.exception.kind, "bad_response")
        with self.assertRaises(LLMError) as caught:
            parse_reply({})
        self.assertEqual(caught.exception.kind, "empty_reply")

    def test_only_known_fields_go_back_at_the_top_level(self):
        reply = parse_reply({"role": "assistant", "content": "hi", "refusal": None,
                             "annotations": [], "audio": None})
        self.assertEqual(reply["assistant_message"], {"role": "assistant", "content": "hi"})

    def test_the_tool_result_shape(self):
        self.assertEqual(
            tool_result_message({"id": "c9"}, 42),
            {"role": "tool", "tool_call_id": "c9", "content": "42"},
        )


if __name__ == "__main__":
    unittest.main()
