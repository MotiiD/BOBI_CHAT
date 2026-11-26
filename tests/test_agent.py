"""Tests for the Code agent loop, server side (server/agent.py, Tasks 20, 23).

The server never runs a tool: it relays the model's calls to the app
(status "tool_calls") and continues when the app sends the results back (a
resume request). A scripted client stands in for the model; the context
store and the checkpoint are real files.

What the tools do is tested in test_tools.py; the app running them in
test_code_runner.py.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "server"))

import agent
import main as server_main
import tool_specs
from context_store import ContextStore
from llm_client import LLMError, parse_reply, tool_result_message


def call(name, call_id="c1", **arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def reply(*calls, text=None):
    """One model reply, in the shape the provider sends."""
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = list(calls)
    return message


class ScriptedClient:
    """complete_with_tools() replays a script and records what it was sent."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    def complete_with_tools(self, messages, tools_, model=None):
        self.calls.append({"messages": json.loads(json.dumps(messages)), "tools": tools_, "model": model})
        step = self.script.pop(0) if self.script else reply(text="(script ran out)")
        if isinstance(step, Exception):
            raise step
        return parse_reply(step)

    def tool_result_message(self, call_, content):
        return tool_result_message(call_, content)

    def complete(self, messages, model=None):
        raise AssertionError("a Code turn must not use complete()")


ENV = {"folder": "project", "os": "Windows 11", "shell": "PowerShell"}


class AgentTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.store = ContextStore(os.path.join(self.tmpdir, "context"), "You are helpful.", 16000, 1024)
        self.config = {
            "system_prompt": "You are helpful.",
            "modes": [{"name": "Default", "system_prompt": "You are helpful."}],
            "context_budget_tokens": 16000,
            "llm": {"model": "m", "models": ["m", "m2"], "api_key_env": "LLM_API_KEY"},
            "agent": {"max_steps": 6},
        }
        self.beats = 0

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def request(self, prompt="fix it", request_id="r1", **extra):
        request = {
            "request_id": request_id, "client_id": "c", "session_id": "s1",
            "prompt": prompt, "agent": "code", "environment": dict(ENV),
            "created_at": "2026-01-01T00:00:00Z",
        }
        request.update(extra)
        return request

    def handle(self, request, client):
        return server_main.handle_request(request, self.store, client, self.config,
                                          on_step=self.beat)

    def beat(self):
        self.beats += 1

    def results(self, client, paused, outputs, request_id="r2"):
        """Answer a tool_calls response: `outputs` maps call id -> output."""
        return self.handle(
            self.request(prompt="", request_id=request_id, resume_of=paused["request_id"],
                         tool_results=[{"call_id": cid, "ok": True, "output": out,
                                        "summary": f"did {cid}"}
                                       for cid, out in outputs.items()]),
            client,
        )

    def ask(self, client, request=None):
        """handle() plus the request_id the app would see on the response."""
        request = request or self.request()
        result = self.handle(request, client)
        return {**result, "request_id": request["request_id"]}

    def stored(self):
        return [(m["role"], m["content"]) for m in self.store.load("s1")["messages"]]

    def checkpoint(self):
        return os.path.exists(agent.checkpoint_path(self.store, "s1"))


class TestSimpleTurns(AgentTestCase):
    def test_an_answer_without_tools(self):
        client = ScriptedClient(reply(text="It prints hello."))
        result = self.handle(self.request("what does app.py do?"), client)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["blocks"], [{"type": "text", "content": "It prints hello."}])
        self.assertEqual(self.stored(), [("user", "what does app.py do?"),
                                         ("assistant", "It prints hello.")])

    def test_the_model_gets_the_tools_and_the_environment(self):
        client = ScriptedClient(reply(text="ok"))
        self.handle(self.request(), client)
        sent = client.calls[0]
        self.assertEqual(sent["tools"], tool_specs.definitions())
        system = sent["messages"][0]
        self.assertEqual(system["role"], "system")
        for value in ENV.values():
            self.assertIn(value, system["content"])
        # The app asks on its card; the model must not ask in words first
        # (that made the user approve every command twice).
        self.assertIn("never ask for permission", system["content"])
        # Each model call is slow on some setups: the prompt asks for few
        # rounds -- independent tool calls together, commands chained.
        self.assertIn("ONE reply", system["content"])
        self.assertIn("&&", system["content"])
        for spec in sent["tools"]:
            if spec["function"]["name"] in ("write_file", "edit_file", "run_command"):
                self.assertIn("do not ask in your reply", spec["function"]["description"])

    def test_the_environment_is_cleaned_and_has_fallbacks(self):
        client = ScriptedClient(reply(text="ok"), reply(text="ok"))
        self.handle(self.request(environment={"folder": "x\x1b[31m\n" + "y" * 500, "os": 7}), client)
        system = client.calls[0]["messages"][0]["content"]
        self.assertNotIn("\x1b", system)
        self.assertNotIn("y" * 200, system)
        self.assertIn("unknown", system)                   # os: not a string
        self.assertIn("the system shell", system)          # shell: missing

        self.handle(self.request(request_id="r9", environment="nonsense"), client)
        self.assertIn("the chosen folder", client.calls[1]["messages"][0]["content"])

    def test_a_folder_path_is_never_needed(self):
        # The server may be on another computer: an old-style request with a
        # path in `workspace` is answered the same, and the path is unused.
        client = ScriptedClient(reply(text="ok"))
        result = self.handle(self.request(workspace="C:\\nowhere\\at\\all"), client)
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("nowhere", client.calls[0]["messages"][0]["content"])

    def test_the_mode_picker_does_not_apply(self):
        client = ScriptedClient(reply(text="ok"))
        self.handle(self.request(mode="Default"), client)
        self.assertNotEqual(client.calls[0]["messages"][0]["content"], "You are helpful.")

    def test_the_model_choice_is_resolved_by_name(self):
        client = ScriptedClient(reply(text="ok"), reply(text="ok"))
        self.handle(self.request(model="m2"), client)
        self.handle(self.request(model="not-offered", request_id="r9"), client)
        self.assertEqual([c["model"] for c in client.calls], ["m2", None])

    def test_without_a_model_the_stub_answers(self):
        result = self.handle(self.request(), None)
        self.assertEqual(result["status"], "ok")
        self.assertIn("stub", result["blocks"][0]["content"])

    def test_without_a_config_it_is_a_chat(self):
        class Chat:
            def complete(self, messages, model=None):
                return "chat answer"

        result = server_main.handle_request(self.request(), self.store, Chat())
        self.assertEqual(result["blocks"][0]["content"], "chat answer")


class TestToolCalls(AgentTestCase):
    def test_tool_calls_are_relayed_not_run(self):
        client = ScriptedClient(reply(call("read_file", path="app.py"), call("write_file", "c2",
                                      path="new.txt", content="hi"), text="Let me look."))
        paused = self.ask(client)
        self.assertEqual(paused["status"], "tool_calls")
        self.assertEqual(paused["tool_calls"], [
            {"id": "c1", "name": "read_file", "arguments": {"path": "app.py"}},
            {"id": "c2", "name": "write_file", "arguments": {"path": "new.txt", "content": "hi"}},
        ])
        self.assertEqual(paused["blocks"], [{"type": "text", "content": "Let me look."}])
        self.assertTrue(self.checkpoint())
        self.assertEqual(self.stored(), [("user", "fix it")])

    def test_bad_json_arguments_are_relayed_as_none(self):
        broken = {"id": "x", "type": "function", "function": {"name": "read_file", "arguments": "{oops"}}
        paused = self.ask(ScriptedClient(reply(broken)))
        self.assertEqual(paused["tool_calls"], [{"id": "x", "name": "read_file", "arguments": None}])

    def test_results_go_back_to_the_model_in_its_order(self):
        client = ScriptedClient(
            reply(call("read_file", "a", path="x"), call("list_dir", "b"), call("search", "c", pattern="p")),
            reply(text="Done."),
        )
        paused = self.ask(client)
        # Sent back in a different order: answered in the model's order.
        result = self.results(client, paused, {"c": "C!", "a": "A!", "b": "B!"})
        self.assertEqual(result["status"], "ok")
        tool_messages = [m for m in client.calls[1]["messages"] if m["role"] == "tool"]
        self.assertEqual([(m["tool_call_id"], m["content"]) for m in tool_messages],
                         [("a", "A!"), ("b", "B!"), ("c", "C!")])

    def test_only_the_answer_and_a_tool_line_are_stored(self):
        client = ScriptedClient(reply(call("read_file", path="app.py")), reply(text="Done."))
        paused = self.ask(client)
        self.results(client, paused, {"c1": "print('hello')"})
        self.assertEqual(self.stored(), [
            ("user", "fix it"),
            ("assistant", "Done.\n\n[Tools used this turn: did c1]"),
        ])
        self.assertFalse(self.checkpoint())

    def test_a_second_round_pauses_again(self):
        client = ScriptedClient(reply(call("list_dir", "a")), reply(call("read_file", "b", path="x")),
                                reply(text="ok"))
        first = self.ask(client)
        second = {**self.results(client, first, {"a": "files"}), "request_id": "r2"}
        self.assertEqual(second["status"], "tool_calls")
        self.assertEqual([c["id"] for c in second["tool_calls"]], ["b"])
        final = self.results(client, second, {"b": "text"}, request_id="r3")
        self.assertEqual(final["status"], "ok")
        self.assertEqual(self.beats, 3)

    def test_stale_partial_or_repeated_results_do_nothing(self):
        client = ScriptedClient(reply(call("list_dir", "a"), call("list_dir", "b")), reply(text="ok"))
        paused = self.ask(client)
        bad = [
            ("old", [{"call_id": "a", "output": ""}, {"call_id": "b", "output": ""}]),   # wrong turn
            ("r1", [{"call_id": "a", "output": ""}]),                                     # one missing
            ("r1", [{"call_id": "a", "output": ""}, {"call_id": "b", "output": ""},
                    {"call_id": "z", "output": ""}]),                                     # one extra
            ("r1", "not a list"),
            ("r1", [{"output": "no id"}]),
        ]
        for resume_of, results in bad:
            result = self.handle(self.request(prompt="", request_id="rx", resume_of=resume_of,
                                              tool_results=results), client)
            self.assertEqual(result["status"], "error", resume_of)
            self.assertIn("no longer waiting", result["blocks"][-1]["content"])
        self.assertEqual(len(client.calls), 1)
        self.assertTrue(self.checkpoint())                 # still waiting for the real ones

        self.assertEqual(self.results(client, paused, {"a": "", "b": ""})["status"], "ok")
        again = self.results(client, paused, {"a": "", "b": ""}, request_id="r3")
        self.assertEqual(again["status"], "error")

    def test_results_are_capped(self):
        client = ScriptedClient(reply(call("read_file", path="x")), reply(text="ok"))
        paused = self.ask(client)
        self.handle(self.request(prompt="", request_id="r2", resume_of="r1", tool_results=[
            {"call_id": "c1", "output": "x" * 100_000, "summary": "s" * 1000},
        ]), client)
        sent = client.calls[1]["messages"][-1]["content"]
        self.assertLessEqual(len(sent), agent.MAX_RESULT_CHARS)
        self.assertLessEqual(len(self.stored()[-1][1]), 400)
        self.assertIsNotNone(paused)

    def test_a_new_message_abandons_the_waiting_calls(self):
        client = ScriptedClient(reply(call("write_file", path="new.txt", content="hi\n")),
                                reply(text="Something else."))
        self.ask(client)
        result = self.handle(self.request("never mind", request_id="r5"), client)
        self.assertEqual(result["status"], "ok")
        # The abandoned calls never reach the stored conversation -- but the
        # fact that the turn was stopped does, so the model does not pick
        # the old question up again under the new one.
        stored = self.stored()
        self.assertEqual([r for r, _ in stored], ["user", "assistant", "user", "assistant"])
        self.assertEqual(stored[0], ("user", "fix it"))
        self.assertIn("Stopped by the user", stored[1][1])
        self.assertNotIn("Tools that had already run", stored[1][1])
        self.assertEqual(stored[2:], [("user", "never mind"), ("assistant", "Something else.")])
        # The model saw it closed, right before the new question.
        sent = client.calls[1]["messages"]
        self.assertIn("Stopped by the user", sent[-2]["content"])
        self.assertEqual(sent[-1]["content"], "never mind")
        # The app's late results for the abandoned turn are refused.
        late = self.handle(self.request(prompt="", request_id="r6", resume_of="r1",
                                        tool_results=[{"call_id": "c1", "output": "ok"}]), client)
        self.assertEqual(late["status"], "error")

    def test_a_stopped_turn_says_what_had_already_run(self):
        client = ScriptedClient(reply(call("list_dir", "a")),
                                reply(call("write_file", "b", path="x", content="1")),
                                reply(text="ok"))
        first = self.ask(client)
        self.results(client, first, {"a": "files"})          # list_dir ran; now waiting on b
        self.handle(self.request("stop that", request_id="r9"), client)
        note = self.stored()[1][1]
        self.assertIn("Tools that had already run: did a.", note)

    def test_editing_the_stopped_turn_removes_the_note_too(self):
        client = ScriptedClient(reply(call("list_dir")), reply(text="new answer"))
        self.ask(client)
        self.handle(self.request("better wording", request_id="r2", edit_of="r1"), client)
        self.assertEqual(self.stored(), [("user", "better wording"), ("assistant", "new answer")])

    def test_a_finished_turn_gets_no_note(self):
        client = ScriptedClient(reply(text="done"), reply(text="next"))
        self.handle(self.request(), client)
        self.handle(self.request("again", request_id="r2"), client)
        self.assertNotIn("Stopped", json.dumps(self.stored()))

    def test_the_checkpoint_survives_a_server_restart(self):
        client = ScriptedClient(reply(call("list_dir")), reply(text="ok"))
        paused = self.ask(client)
        self.store = ContextStore(self.store.context_dir, "You are helpful.", 16000, 1024)
        self.assertEqual(self.results(client, paused, {"c1": "files"})["status"], "ok")

    def test_the_response_carries_the_calls_on_the_wire(self):
        client = ScriptedClient(reply(call("list_dir")))
        request = self.request()
        response = server_main.build_response(request, self.handle(request, client))
        self.assertEqual(response["status"], "tool_calls")
        self.assertEqual(response["tool_calls"][0]["name"], "list_dir")
        self.assertEqual(response["request_id"], "r1")


class TestFailures(AgentTestCase):
    def test_a_failed_call_stores_no_assistant_turn(self):
        client = ScriptedClient(LLMError("network", "down"))
        result = self.handle(self.request(), client)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["blocks"][-1]["style"], "error")
        self.assertEqual(self.stored(), [("user", "fix it")])
        self.assertFalse(self.checkpoint())

    def test_a_failure_after_tools_ran_records_what_they_did(self):
        # Review of the owner's report: after an error mid-turn, the next
        # turn's model knew nothing of the files it had already changed.
        client = ScriptedClient(reply(call("read_file", path="app.py")), LLMError("network", "down"))
        paused = self.ask(client)
        result = self.results(client, paused, {"c1": "text"})
        self.assertEqual(result["status"], "error")
        stored = self.stored()
        self.assertEqual([r for r, _ in stored], ["user", "assistant"])
        self.assertIn("stopped with an error", stored[1][1])
        self.assertIn("did c1", stored[1][1])
        self.assertFalse(self.checkpoint())
        # Retry (edit_of the failed turn) removes the note with the turn.
        self.handle(self.request("fix it", request_id="r3", edit_of="r1"),
                    ScriptedClient(reply(text="done")))
        self.assertEqual(self.stored(), [("user", "fix it"), ("assistant", "done")])

    def test_failures_are_logged_to_the_server_log(self):
        self.config["log_path"] = os.path.join(self.tmpdir, "server.log")
        self.handle(self.request(), ScriptedClient(LLMError("auth", "bad key")))
        with open(self.config["log_path"], encoding="utf-8") as f:
            self.assertIn("[auth]", f.read())

    def test_an_empty_reply_is_asked_again_once(self):
        client = ScriptedClient(reply(), reply(text="Here it is."))
        result = self.handle(self.request(), client)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["blocks"][0]["content"], "Here it is.")
        self.assertIn("last reply was empty", client.calls[1]["messages"][-1]["content"])

    def test_two_empty_replies_are_an_error(self):
        result = self.handle(self.request(), ScriptedClient(reply(), reply()))
        self.assertEqual(result["status"], "error")
        self.assertIn("empty reply", result["blocks"][-1]["content"])

    def test_the_step_limit_ends_with_a_summary(self):
        script = [reply(call("list_dir", f"c{i}")) for i in range(6)]
        script.append(reply(text="Listed things; the rest is left."))
        client = ScriptedClient(*script)
        result = self.ask(client)
        for i in range(10):
            if result["status"] != "tool_calls":
                break
            result = {**self.results(client, result, {f"c{i}": ""}, request_id=f"n{i}"),
                      "request_id": f"n{i}"}
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(client.calls), 7)
        last = client.calls[-1]["messages"][-1]
        self.assertEqual(last["role"], "user")
        self.assertIn("Step limit reached", last["content"])
        text = result["blocks"][0]["content"]
        self.assertIn("Listed things", text)
        # It is stored, so the next turn knows how far this one got.
        self.assertIn("step limit", self.stored()[-1][1])
        self.assertFalse(self.checkpoint())

    def test_an_edit_unwinds_like_chat(self):
        self.handle(self.request("old wording", request_id="t"), ScriptedClient(reply(text="old answer")))
        self.handle(self.request("new wording", request_id="e", edit_of="t"),
                    ScriptedClient(reply(text="new answer")))
        self.assertEqual(self.stored(), [("user", "new wording"), ("assistant", "new answer")])


class TestBudget(AgentTestCase):
    def test_older_tool_output_is_cut_to_fit(self):
        big = "\n".join("x" * 60 for _ in range(300))
        self.config["agent"]["budget_tokens"] = 0       # floor: context_budget_tokens
        self.store = ContextStore(self.store.context_dir, "You are helpful.", 9000, 1024)
        self.config["context_budget_tokens"] = 9000
        client = ScriptedClient(
            reply(call("read_file", "a", path="big.txt")),
            reply(call("read_file", "b", path="big.txt")),
            reply(call("read_file", "c", path="big.txt")),
            reply(text="done"),
        )
        step = self.ask(client)
        for n, cid in enumerate("abc"):
            step = {**self.results(client, step, {cid: big}, request_id=f"n{n}"), "request_id": f"n{n}"}
        last = [m for m in client.calls[-1]["messages"] if m["role"] == "tool"]
        self.assertIn("earlier output removed", last[0]["content"])
        self.assertNotIn("earlier output removed", last[-1]["content"])

    def test_settings_defaults(self):
        self.assertEqual(agent.settings({})["max_steps"], agent.DEFAULT_MAX_STEPS)
        self.assertEqual(agent.settings({"agent": {"max_steps": "x"}})["max_steps"], agent.DEFAULT_MAX_STEPS)
        self.assertEqual(agent.settings({"agent": {"system_prompt": "Mine {folder}"}})["system_prompt"],
                         "Mine {folder}")


if __name__ == "__main__":
    unittest.main()
