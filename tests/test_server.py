"""Tests for the server's request handling, especially the failure path.

The rule being protected here: a failed LLM call must not leave anything in
context window 2 that looks like something the model said.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import main as server_main
from context_store import ContextStore
from llm_client import LLMError


class FakeClient:
    """Stands in for LLMClient. Records calls, replays a scripted outcome."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.models = []

    def complete(self, messages, model=None):
        self.calls.append(messages)
        self.models.append(model)
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.store = ContextStore(
            os.path.join(self.tmpdir, "context"), "You are helpful.", 8000, 1024
        )

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def request(self, prompt="hello", session_id="sess-1", model=None, mode=None):
        request = {
            "request_id": "req-1",
            "client_id": "client-1",
            "session_id": session_id,
            "prompt": prompt,
            "created_at": "2024-01-01T00:00:00Z",
        }
        if model is not None:
            request["model"] = model
        if mode is not None:
            request["mode"] = mode
        return request

    def config(self):
        """A config shaped the way load_config() leaves it."""
        return {
            "system_prompt": "You are helpful.",
            "modes": [
                {"name": "Default", "system_prompt": "You are helpful."},
                {"name": "Code", "system_prompt": "You write code."},
            ],
            "llm": {"model": "model-a", "models": ["model-a", "model-b"]},
        }


class TestSuccessPath(ServerTestCase):
    def test_reply_is_parsed_into_blocks(self):
        client = FakeClient("## Title\n\nbody text")
        result = server_main.handle_request(self.request(), self.store, client)

        self.assertEqual(result["status"], "ok")
        self.assertEqual([b["type"] for b in result["blocks"]], ["heading", "text"])

    def test_context_gets_both_turns(self):
        client = FakeClient("the reply")
        server_main.handle_request(self.request(), self.store, client)

        context = self.store.load("sess-1")
        self.assertEqual(
            [(m["role"], m["content"]) for m in context["messages"]],
            [("user", "hello"), ("assistant", "the reply")],
        )

    def test_client_receives_the_system_prompt_first(self):
        client = FakeClient("ok")
        server_main.handle_request(self.request(), self.store, client)

        sent = client.calls[0]
        self.assertEqual(sent[0]["role"], "system")
        self.assertIn("You are helpful.", sent[0]["content"])

    def test_usage_is_reported_for_the_ui(self):
        client = FakeClient("ok")
        result = server_main.handle_request(self.request(), self.store, client)

        usage = result["usage"]
        self.assertEqual(usage["budget_tokens"], 8000)
        self.assertGreater(usage["context_tokens"], 0)
        self.assertEqual(usage["turns"], 1)

    def test_stub_answers_when_no_client_is_configured(self):
        result = server_main.handle_request(self.request(), self.store, None)
        self.assertEqual(result["status"], "ok")
        self.assertIn("hello", result["blocks"][0]["content"])


class TestModelSelection(ServerTestCase):
    def test_requested_model_reaches_the_client(self):
        client = FakeClient("ok")
        server_main.handle_request(
            self.request(model="model-b"), self.store, client, self.config()
        )
        self.assertEqual(client.models[0], "model-b")

    def test_unknown_model_falls_back_to_the_client_default(self):
        # Forwarding a model the config does not list turns into a provider
        # 404 the user can do nothing about, so it must never be sent.
        client = FakeClient("ok")
        server_main.handle_request(
            self.request(model="model-nope"), self.store, client, self.config()
        )
        self.assertIsNone(client.models[0])

    def test_no_config_leaves_the_model_alone(self):
        client = FakeClient("ok")
        server_main.handle_request(self.request(model="model-b"), self.store, client)
        self.assertIsNone(client.models[0])


class TestModeSelection(ServerTestCase):
    def test_mode_supplies_the_system_prompt(self):
        client = FakeClient("ok")
        server_main.handle_request(
            self.request(mode="Code"), self.store, client, self.config()
        )
        self.assertIn("You write code.", client.calls[0][0]["content"])

    def test_unknown_mode_falls_back_to_the_first(self):
        client = FakeClient("ok")
        server_main.handle_request(
            self.request(mode="Nonexistent"), self.store, client, self.config()
        )
        self.assertIn("You are helpful.", client.calls[0][0]["content"])

    def test_mode_persists_on_the_session_context(self):
        # The system prompt is part of context window 2, so a mode switch has
        # to stick for later turns rather than applying to one call.
        client = FakeClient("ok", "ok")
        server_main.handle_request(
            self.request(mode="Code"), self.store, client, self.config()
        )
        self.assertEqual(self.store.load("sess-1")["system_prompt"], "You write code.")

    def test_switching_mode_mid_session_changes_later_turns(self):
        client = FakeClient("ok", "ok")
        config = self.config()
        server_main.handle_request(self.request(mode="Default"), self.store, client, config)
        server_main.handle_request(self.request(mode="Code"), self.store, client, config)
        self.assertIn("You write code.", client.calls[1][0]["content"])


class TestModeNormalisation(unittest.TestCase):
    def test_missing_modes_yield_one_built_from_the_system_prompt(self):
        modes = server_main._normalise_modes({"system_prompt": "Be brief."})
        self.assertEqual(modes, [{"name": "Default", "system_prompt": "Be brief."}])

    def test_incomplete_entries_are_dropped(self):
        modes = server_main._normalise_modes(
            {
                "system_prompt": "fallback",
                "modes": [
                    {"name": "Good", "system_prompt": "yes"},
                    {"name": "No prompt"},
                    {"system_prompt": "no name"},
                    "not a dict",
                ],
            }
        )
        self.assertEqual([m["name"] for m in modes], ["Good"])


class TestFailurePath(ServerTestCase):
    def test_failure_returns_an_error_box(self):
        client = FakeClient(LLMError("timeout", "took too long"))
        result = server_main.handle_request(self.request(), self.store, client)

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["blocks"][0]["style"], "error")

    def test_failure_does_not_poison_the_context(self):
        # The whole point: an error string stored as the assistant's reply
        # would be replayed to the model on every later turn in this session.
        client = FakeClient(LLMError("server", "boom"))
        server_main.handle_request(self.request(), self.store, client)

        context = self.store.load("sess-1")
        roles = [m["role"] for m in context["messages"]]
        self.assertEqual(roles, ["user"], "the failed turn must not be stored")

    def test_user_turn_survives_so_a_retry_has_context(self):
        client = FakeClient(LLMError("network", "down"), "recovered")
        server_main.handle_request(self.request(), self.store, client)
        server_main.handle_request(
            self.request(prompt="are you there?"), self.store, client
        )

        context = self.store.load("sess-1")
        self.assertEqual(
            [m["content"] for m in context["messages"]],
            ["hello", "are you there?", "recovered"],
        )

    def test_error_text_is_user_safe(self):
        client = FakeClient(LLMError("auth", "bearer sk-internal-9 rejected"))
        result = server_main.handle_request(self.request(), self.store, client)
        self.assertNotIn("sk-internal-9", result["blocks"][0]["content"])


class TestResponseEnvelope(ServerTestCase):
    def test_routing_fields_are_copied_from_the_request(self):
        result = server_main.handle_request(self.request(), self.store, None)
        response = server_main.build_response(self.request(), result)

        self.assertEqual(response["client_id"], "client-1")
        self.assertEqual(response["request_id"], "req-1")
        self.assertEqual(response["session_id"], "sess-1")
        self.assertIn("created_at", response)


if __name__ == "__main__":
    unittest.main()


class TestOrphanRecovery(unittest.TestCase):
    """A hard kill between the claim and the response must still be answered.

    The claim is a rename into processing/, so a request that was in flight
    when the process died is sitting there with nobody waiting to finish it.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.processing_dir = os.path.join(self.tmpdir, "processing")
        self.responses_dir = os.path.join(self.tmpdir, "responses")
        os.makedirs(self.processing_dir)
        os.makedirs(self.responses_dir)
        self.config = {
            "processing_dir": self.processing_dir,
            "responses_dir": self.responses_dir,
            "stale_processing_seconds": 300.0,
        }

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def orphan(self, request_id="req-orphan", age_seconds=0):
        path = os.path.join(self.processing_dir, request_id + ".json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "request_id": request_id,
                    "client_id": "client-1",
                    "session_id": "sess-1",
                    "prompt": "interrupted",
                    "created_at": "2024-01-01T00:00:00Z",
                },
                handle,
            )
        if age_seconds:
            old = time.time() - age_seconds
            os.utime(path, (old, old))
        return path

    def responses(self):
        return [f for f in os.listdir(self.responses_dir) if f.endswith(".json")]

    def test_an_abandoned_request_gets_an_error_response(self):
        path = self.orphan(age_seconds=1000)

        self.assertEqual(server_main.recover_orphans(self.config), 1)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.responses(), ["req-orphan.json"])

        with open(
            os.path.join(self.responses_dir, "req-orphan.json"), encoding="utf-8"
        ) as handle:
            response = json.load(handle)
        self.assertEqual(response["status"], "error")
        # The routing fields have to survive, or the reply reaches nobody.
        self.assertEqual(response["client_id"], "client-1")
        self.assertEqual(response["session_id"], "sess-1")
        self.assertTrue(response["blocks"])

    def test_a_request_still_in_flight_is_left_alone(self):
        # Another instance may be working on it right now. Age is the only
        # thing that distinguishes abandoned from busy.
        path = self.orphan(age_seconds=0)
        self.assertEqual(server_main.recover_orphans(self.config), 0)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(self.responses(), [])

    def test_recovery_does_not_requeue(self):
        # Requeueing a request that crashes the server on every attempt loops
        # forever. It gets answered once and removed.
        self.orphan(age_seconds=1000)
        server_main.recover_orphans(self.config)
        self.assertEqual(server_main.recover_orphans(self.config), 0)
        self.assertEqual(len(self.responses()), 1)

    def test_an_unreadable_orphan_is_cleared_without_a_response(self):
        path = os.path.join(self.processing_dir, "broken.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        old = time.time() - 1000
        os.utime(path, (old, old))

        self.assertEqual(server_main.recover_orphans(self.config), 0)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.responses(), [])

    def test_an_empty_processing_folder_is_a_no_op(self):
        self.assertEqual(server_main.recover_orphans(self.config), 0)
