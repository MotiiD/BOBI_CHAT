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


class ModelListClient:
    """A client whose list_models() replays one outcome."""

    def __init__(self, outcome, model="model-a"):
        self.outcome = outcome
        self.model = model

    def list_models(self):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class TestRefreshModels(ServerTestCase):
    """Startup GET /v1/models: what the provider has replaces llm.models."""

    def make_config(self, **llm):
        path = os.path.join(self.tmpdir, "config.json")
        on_disk = {
            "requests_dir": "../queue/requests",
            "llm": {"enabled": True, "model": "model-a",
                    "models": ["model-a", "model-b"], "api_key": "", **llm},
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(on_disk, f)

        config = self.config()
        config["llm"].update(llm)
        config["config_path"] = path
        config["log_path"] = os.path.join(self.tmpdir, "server.log")
        # A derived, resolved value that must never be written back.
        config["requests_dir"] = "C:/absolute/queue/requests"
        return config

    def on_disk(self, config):
        with open(config["config_path"], encoding="utf-8") as f:
            return json.load(f)

    def test_available_models_replace_the_configured_list(self):
        config = self.make_config()
        client = ModelListClient(["model-a", "model-c"])

        self.assertTrue(server_main.refresh_models(config, client))
        self.assertEqual(config["llm"]["models"], ["model-a", "model-c"])
        self.assertEqual(config["llm"]["model"], "model-a")

    def test_config_json_is_updated_and_nothing_else_changes(self):
        config = self.make_config()
        server_main.refresh_models(config, ModelListClient(["model-a", "model-c"]))

        saved = self.on_disk(config)
        self.assertEqual(saved["llm"]["models"], ["model-a", "model-c"])
        self.assertEqual(saved["requests_dir"], "../queue/requests")
        self.assertEqual(saved["llm"]["api_key"], "")

    def test_unavailable_default_moves_to_the_first_available(self):
        config = self.make_config()
        client = ModelListClient(["model-x", "model-y"])

        server_main.refresh_models(config, client)
        self.assertEqual(config["llm"]["model"], "model-x")
        self.assertEqual(client.model, "model-x")
        self.assertEqual(self.on_disk(config)["llm"]["model"], "model-x")

    def test_heartbeat_advertises_the_new_list(self):
        config = self.make_config()
        config["status_path"] = os.path.join(self.tmpdir, "server.status.json")
        server_main.refresh_models(config, ModelListClient(["model-z"]))
        server_main.write_heartbeat(config, object())

        with open(config["status_path"], encoding="utf-8") as f:
            status = json.load(f)
        self.assertEqual(status["models"], ["model-z"])
        self.assertEqual(status["default_model"], "model-z")

    def test_failure_keeps_the_configured_list(self):
        config = self.make_config()
        client = ModelListClient(LLMError("network", "down"))

        self.assertFalse(server_main.refresh_models(config, client))
        self.assertEqual(config["llm"]["models"], ["model-a", "model-b"])
        self.assertEqual(self.on_disk(config)["llm"]["models"], ["model-a", "model-b"])

    def test_an_empty_list_keeps_the_configured_list(self):
        config = self.make_config()
        self.assertFalse(server_main.refresh_models(config, ModelListClient([])))
        self.assertEqual(config["llm"]["models"], ["model-a", "model-b"])

    def test_stub_mode_does_not_ask(self):
        config = self.make_config()
        self.assertFalse(server_main.refresh_models(config, None))

    def test_discover_models_false_opts_out(self):
        config = self.make_config(discover_models=False)
        client = ModelListClient(["model-z"])
        self.assertFalse(server_main.refresh_models(config, client))
        self.assertEqual(config["llm"]["models"], ["model-a", "model-b"])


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


class TestEditedTurn(ServerTestCase):
    """`edit_of` unwinds context window 2 to the turn being replaced.

    The app throws away the same stretch of its own transcript. If these two
    disagreed, the user would be reading one conversation while the model was
    answering a different one.
    """

    def _turn(self, client, request_id, prompt, edit_of=None):
        request = self.request(prompt=prompt)
        request["request_id"] = request_id
        if edit_of is not None:
            request["edit_of"] = edit_of
        return server_main.handle_request(request, self.store, client)

    def _conversation(self, client):
        self._turn(client, "req-1", "question 1")
        self._turn(client, "req-2", "question 2")
        self._turn(client, "req-3", "question 3")

    def test_context_messages_carry_their_request_id(self):
        client = FakeClient("a", "b", "c")
        self._conversation(client)

        context = self.store.load("sess-1")
        self.assertEqual(
            [m["request_id"] for m in context["messages"]],
            ["req-1", "req-1", "req-2", "req-2", "req-3", "req-3"],
        )

    def test_the_replaced_turn_and_everything_after_it_are_dropped(self):
        client = FakeClient("a", "b", "c", "d")
        self._conversation(client)
        self._turn(client, "req-4", "question 2, reworded", edit_of="req-2")

        context = self.store.load("sess-1")
        self.assertEqual(
            [(m["role"], m["content"]) for m in context["messages"]],
            [
                ("user", "question 1"),
                ("assistant", "a"),
                ("user", "question 2, reworded"),
                ("assistant", "d"),
            ],
        )

    def test_the_model_never_sees_the_wording_that_was_replaced(self):
        client = FakeClient("a", "b", "c", "d")
        self._conversation(client)
        self._turn(client, "req-4", "question 2, reworded", edit_of="req-2")

        sent = [m["content"] for m in client.calls[-1]]
        self.assertIn("question 2, reworded", sent)
        self.assertNotIn("question 2", sent)
        self.assertNotIn("question 3", sent)
        self.assertNotIn("b", sent)
        self.assertNotIn("c", sent)

    def test_an_ordinary_turn_unwinds_nothing(self):
        client = FakeClient("a", "b", "c", "d")
        self._conversation(client)
        self._turn(client, "req-4", "question 4")

        context = self.store.load("sess-1")
        self.assertEqual(len(context["messages"]), 8)

    def test_an_empty_edit_of_unwinds_nothing(self):
        # What the app sends on every ordinary turn.
        client = FakeClient("a", "b", "c", "d")
        self._conversation(client)
        self._turn(client, "req-4", "question 4", edit_of="")

        context = self.store.load("sess-1")
        self.assertEqual(len(context["messages"]), 8)

    def test_an_unknown_edit_of_still_answers(self):
        # The named turn may have been evicted into the summary long ago.
        # Nothing downstream of it is in the window either, so the edit must
        # go through rather than fail.
        client = FakeClient("a", "b")
        self._turn(client, "req-1", "question 1")
        result = self._turn(client, "req-2", "reworded", edit_of="req-gone")

        self.assertEqual(result["status"], "ok")
        context = self.store.load("sess-1")
        self.assertEqual(len(context["messages"]), 4)

    def test_a_retried_turn_is_not_asked_twice(self):
        # A failed call keeps the user turn on purpose, so the question is not
        # lost. Resending it under `edit_of` is what stops it being appended a
        # second time and shown to the model as two identical turns in a row.
        client = FakeClient(LLMError("network", "down"), "the reply")
        self._turn(client, "req-1", "ask me")

        context = self.store.load("sess-1")
        self.assertEqual([m["role"] for m in context["messages"]], ["user"])

        self._turn(client, "req-2", "ask me", edit_of="req-1")

        context = self.store.load("sess-1")
        self.assertEqual(
            [(m["role"], m["content"]) for m in context["messages"]],
            [("user", "ask me"), ("assistant", "the reply")],
        )

    def test_editing_the_first_turn_leaves_one_exchange(self):
        client = FakeClient("a", "b", "c", "d")
        self._conversation(client)
        self._turn(client, "req-4", "a different opening", edit_of="req-1")

        context = self.store.load("sess-1")
        self.assertEqual(
            [m["content"] for m in context["messages"]], ["a different opening", "d"]
        )

    def test_other_sessions_are_untouched(self):
        client = FakeClient("a", "b", "c")
        self._turn(client, "req-1", "question 1")

        other = self.request(prompt="elsewhere", session_id="sess-2")
        other["request_id"] = "req-2"
        server_main.handle_request(other, self.store, client)

        self._turn(client, "req-3", "reworded", edit_of="req-1")

        self.assertEqual(len(self.store.load("sess-2")["messages"]), 2)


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


class TestAttachments(ServerTestCase):
    """This turn's files join its user message; see server/attachments.py."""

    def with_files(self, *files, prompt="what is in it?"):
        request = self.request(prompt=prompt)
        request["attachments"] = list(files)
        return request

    def test_the_model_sees_the_file_after_the_prompt(self):
        client = FakeClient("it sets x")
        server_main.handle_request(
            self.with_files({"name": "a.py", "size": 5, "text": "x = 1"}), self.store, client
        )
        user = client.calls[0][-1]
        self.assertEqual(user["role"], "user")
        self.assertTrue(user["content"].startswith("what is in it?"))
        self.assertIn('<file name="a.py">\nx = 1\n</file>', user["content"])

    def test_the_file_stays_in_the_context_for_later_turns(self):
        server_main.handle_request(
            self.with_files({"name": "a.py", "text": "x = 1"}), self.store, FakeClient("ok")
        )
        context = self.store.load("sess-1")
        self.assertIn("x = 1", context["messages"][0]["content"])

    def test_a_request_without_the_field_is_unchanged(self):
        # Written by an app from before attachments existed.
        client = FakeClient("ok")
        server_main.handle_request(self.request(prompt="hello"), self.store, client)
        self.assertEqual(client.calls[0][-1]["content"], "hello")

    def test_a_cut_file_is_admitted_to_under_the_answer(self):
        result = server_main.handle_request(
            self.with_files({"name": "huge.log", "text": "z" * 200000}),
            self.store, FakeClient("partial answer"),
        )
        self.assertEqual(result["status"], "ok")
        note = result["blocks"][-1]
        self.assertEqual((note["type"], note["style"]), ("box", "info"))
        self.assertIn("huge.log", note["content"])

    def test_the_whole_turn_still_fits_the_budget(self):
        server_main.handle_request(
            self.with_files({"name": "huge.log", "text": "z" * 200000}),
            self.store, FakeClient("ok"),
        )
        context = self.store.load("sess-1")
        self.assertLessEqual(
            self.store.count_tokens(context) + self.store.reserve_output_tokens,
            self.store.budget_tokens,
        )

    def test_a_failed_call_still_stores_no_assistant_turn(self):
        result = server_main.handle_request(
            self.with_files({"name": "a.py", "text": "x = 1"}),
            self.store, FakeClient(LLMError("network", "down")),
        )
        self.assertEqual(result["status"], "error")
        roles = [m["role"] for m in self.store.load("sess-1")["messages"]]
        self.assertEqual(roles, ["user"])

    def test_garbage_in_the_field_is_ignored_not_fatal(self):
        request = self.request(prompt="hello")
        request["attachments"] = "not a list"
        client = FakeClient("ok")
        result = server_main.handle_request(request, self.store, client)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(client.calls[0][-1]["content"], "hello")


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
