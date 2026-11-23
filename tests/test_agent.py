"""Tests for the Code agent loop (server/agent.py, HANDOFF Task 20).

A scripted client stands in for the model; everything else is real: the
tools act on a temporary folder, the context store writes real files, and a
paused turn lives in a real checkpoint between requests.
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
import tools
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


class AgentTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.folder = os.path.join(self.tmpdir, "project")
        os.makedirs(self.folder)
        with open(os.path.join(self.folder, "app.py"), "w", encoding="utf-8", newline="") as f:
            f.write("print('hello')\n")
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
            "prompt": prompt, "agent": "code", "workspace": self.folder,
            "created_at": "2026-01-01T00:00:00Z",
        }
        request.update(extra)
        return request

    def handle(self, request, client):
        return server_main.handle_request(request, self.store, client, self.config,
                                          on_step=self.beat)

    def beat(self):
        self.beats += 1

    def resume(self, client, paused, decision, request_id="r2"):
        block = next(b for b in paused["blocks"] if b["type"] == "approval")
        return self.handle(
            self.request(prompt="", request_id=request_id, resume_of=block["resume_of"],
                         approval={"call_id": block["call_id"], "decision": decision}),
            client,
        )

    def stored(self):
        return [(m["role"], m["content"]) for m in self.store.load("s1")["messages"]]

    def read(self, name):
        with open(os.path.join(self.folder, name), encoding="utf-8") as f:
            return f.read()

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

    def test_the_model_gets_the_tools_and_the_folder(self):
        client = ScriptedClient(reply(text="ok"))
        self.handle(self.request(), client)
        sent = client.calls[0]
        self.assertEqual([t["function"]["name"] for t in sent["tools"]], list(tools.TOOLS))
        system = sent["messages"][0]
        self.assertEqual(system["role"], "system")
        self.assertIn(os.path.realpath(self.folder), system["content"])
        self.assertIn("approval", system["content"])

    def test_the_mode_picker_does_not_apply(self):
        client = ScriptedClient(reply(text="ok"))
        self.handle(self.request(mode="Default"), client)
        self.assertNotEqual(client.calls[0]["messages"][0]["content"], "You are helpful.")

    def test_the_model_choice_is_resolved_by_name(self):
        client = ScriptedClient(reply(text="ok"), reply(text="ok"))
        self.handle(self.request(model="m2"), client)
        self.handle(self.request(model="not-offered", request_id="r9"), client)
        self.assertEqual([c["model"] for c in client.calls], ["m2", None])

    def test_a_read_only_tool_runs_without_asking(self):
        client = ScriptedClient(reply(call("read_file", path="app.py")), reply(text="It prints hello."))
        result = self.handle(self.request(), client)

        self.assertEqual(result["status"], "ok")
        step = result["blocks"][0]
        self.assertEqual((step["type"], step["name"], step["ok"]), ("tool", "read_file", True))
        self.assertEqual(step["content"], "Read app.py")
        self.assertIn("print('hello')", step["output"])

        # The result went back to the model, answering the call by id.
        second = client.calls[1]["messages"]
        self.assertEqual(second[-2]["tool_calls"][0]["id"], "c1")
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-1]["tool_call_id"], "c1")
        self.assertIn("print('hello')", second[-1]["content"])

    def test_only_the_answer_and_a_tool_line_are_stored(self):
        client = ScriptedClient(reply(call("read_file", path="app.py")), reply(text="Done."))
        self.handle(self.request(), client)
        self.assertEqual(self.stored(), [
            ("user", "fix it"),
            ("assistant", "Done.\n\n[Tools used this turn: Read app.py]"),
        ])
        self.assertFalse(self.checkpoint())

    def test_text_alongside_tool_calls_is_shown(self):
        client = ScriptedClient(reply(call("list_dir"), text="Let me look."), reply(text="Found it."))
        result = self.handle(self.request(), client)
        texts = [b["content"] for b in result["blocks"] if b["type"] == "text"]
        self.assertEqual(texts, ["Let me look.", "Found it."])

    def test_the_heartbeat_keeps_beating(self):
        client = ScriptedClient(reply(call("list_dir")), reply(call("read_file", path="app.py")),
                                reply(text="ok"))
        self.handle(self.request(), client)
        self.assertEqual(self.beats, 3)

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


class TestApproval(AgentTestCase):
    def pause(self, client=None):
        client = client or ScriptedClient(
            reply(call("write_file", path="new.txt", content="hi\n")),
            reply(text="Created it."),
        )
        return client, self.handle(self.request(), client)

    def test_a_change_pauses_the_turn(self):
        client, result = self.pause()
        self.assertEqual(result["status"], "needs_approval")
        card = result["blocks"][-1]
        self.assertEqual(card["type"], "approval")
        self.assertEqual((card["kind"], card["content"]), ("diff", "Create new.txt"))
        self.assertIn("+hi", card["body"])
        self.assertEqual((card["call_id"], card["resume_of"]), ("c1", "r1"))
        # Nothing has happened yet.
        self.assertFalse(os.path.exists(os.path.join(self.folder, "new.txt")))
        self.assertTrue(self.checkpoint())
        self.assertEqual(self.stored(), [("user", "fix it")])

    def test_allow_runs_it_and_the_turn_carries_on(self):
        client, paused = self.pause()
        result = self.resume(client, paused, "allow")

        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.read("new.txt"), "hi\n")
        self.assertEqual(result["blocks"][0]["content"], "Created new.txt")
        self.assertEqual(result["blocks"][-1]["content"], "Created it.")
        self.assertEqual(self.stored()[-1],
                         ("assistant", "Created it.\n\n[Tools used this turn: Created new.txt]"))
        self.assertFalse(self.checkpoint())
        # The model saw its call answered.
        self.assertEqual(client.calls[1]["messages"][-1]["tool_call_id"], "c1")

    def test_deny_tells_the_model_and_changes_nothing(self):
        client, paused = self.pause(ScriptedClient(
            reply(call("write_file", path="new.txt", content="hi\n")),
            reply(text="Understood, I won't."),
        ))
        result = self.resume(client, paused, "deny")

        self.assertEqual(result["status"], "ok")
        self.assertFalse(os.path.exists(os.path.join(self.folder, "new.txt")))
        self.assertIn("denied", client.calls[1]["messages"][-1]["content"])
        self.assertEqual(result["blocks"][0]["content"], "Denied: Create new.txt")
        self.assertFalse(result["blocks"][0]["ok"])

    def test_a_stale_or_repeated_decision_does_nothing(self):
        client, paused = self.pause()
        block = paused["blocks"][-1]
        for resume_of, call_id, decision in (("old", "c1", "allow"), ("r1", "zz", "allow"),
                                             ("r1", "c1", "maybe")):
            result = self.handle(self.request(prompt="", request_id="rx", resume_of=resume_of,
                                              approval={"call_id": call_id, "decision": decision}),
                                 client)
            self.assertEqual(result["status"], "error", (resume_of, call_id, decision))
        self.assertFalse(os.path.exists(os.path.join(self.folder, "new.txt")))

        self.resume(client, paused, "allow")
        again = self.resume(client, paused, "allow", request_id="r3")
        self.assertEqual(again["status"], "error")
        self.assertIn("no longer waiting", again["blocks"][-1]["content"])

    def test_a_new_message_abandons_the_waiting_change(self):
        client, _ = self.pause(ScriptedClient(
            reply(call("write_file", path="new.txt", content="hi\n")),
            reply(text="Something else."),
        ))
        result = self.handle(self.request("never mind", request_id="r5"), client)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(os.path.exists(os.path.join(self.folder, "new.txt")))
        # The abandoned call never reaches the stored conversation.
        self.assertEqual(self.stored(), [("user", "fix it"), ("user", "never mind"),
                                         ("assistant", "Something else.")])

    def test_the_file_changing_while_paused_is_caught(self):
        client, paused = self.pause()
        with open(os.path.join(self.folder, "new.txt"), "w") as f:
            f.write("made by hand meanwhile")
        result = self.resume(client, paused, "allow")
        self.assertEqual(self.read("new.txt"), "made by hand meanwhile")
        self.assertFalse(result["blocks"][0]["ok"])
        self.assertIn("changed after", client.calls[1]["messages"][-1]["content"])

    def test_calls_after_the_paused_one_run_after_the_decision(self):
        client = ScriptedClient(
            reply(call("read_file", "a", path="app.py"),
                  call("edit_file", "b", path="app.py", old_text="hello", new_text="hi"),
                  call("read_file", "c", path="app.py")),
            reply(text="Changed the greeting."),
        )
        paused = self.handle(self.request(), client)
        self.assertEqual([b.get("name") for b in paused["blocks"]], ["read_file", None])
        self.assertEqual(paused["blocks"][-1]["call_id"], "b")

        result = self.resume(client, paused, "allow")
        self.assertEqual([b["content"] for b in result["blocks"][:2]], ["Edited app.py", "Read app.py"])
        self.assertIn("print('hi')", result["blocks"][1]["output"])
        ids = [m.get("tool_call_id") for m in client.calls[1]["messages"] if m["role"] == "tool"]
        self.assertEqual(ids, ["a", "b", "c"])

    def test_a_change_that_cannot_be_shown_is_not_asked_about(self):
        client = ScriptedClient(
            reply(call("edit_file", path="app.py", old_text="nowhere", new_text="x")),
            reply(text="Sorry."),
        )
        result = self.handle(self.request(), client)
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("approval", [b["type"] for b in result["blocks"]])
        self.assertIn("not found", client.calls[1]["messages"][-1]["content"])

    def test_the_checkpoint_survives_a_server_restart(self):
        client, paused = self.pause()
        self.store = ContextStore(self.store.context_dir, "You are helpful.", 16000, 1024)
        self.assertEqual(self.resume(client, paused, "allow")["status"], "ok")
        self.assertEqual(self.read("new.txt"), "hi\n")

    def test_a_second_change_pauses_again(self):
        client = ScriptedClient(
            reply(call("write_file", "w1", path="a.txt", content="a")),
            reply(call("run_command", "w2", command="echo hi")),
            reply(text="Both done."),
        )
        first = self.handle(self.request(), client)
        second = self.resume(client, first, "allow")
        self.assertEqual(second["status"], "needs_approval")
        self.assertEqual(second["blocks"][-1]["kind"], "command")
        self.assertEqual(second["blocks"][-1]["resume_of"], "r2")
        final = self.resume(client, second, "allow", request_id="r3")
        self.assertEqual(final["status"], "ok")
        self.assertIn("Ran `echo hi`", self.stored()[-1][1])


class TestFailures(AgentTestCase):
    def test_a_failed_call_stores_no_assistant_turn(self):
        client = ScriptedClient(reply(call("read_file", path="app.py")), LLMError("network", "down"))
        result = self.handle(self.request(), client)
        self.assertEqual(result["status"], "error")
        # What already happened is still shown, then the error.
        self.assertEqual(result["blocks"][0]["type"], "tool")
        self.assertEqual(result["blocks"][-1]["style"], "error")
        self.assertEqual(self.stored(), [("user", "fix it")])
        self.assertFalse(self.checkpoint())

    def test_the_step_limit(self):
        client = ScriptedClient(*[reply(call("list_dir", f"c{i}")) for i in range(10)])
        result = self.handle(self.request(), client)
        self.assertEqual(result["status"], "error")
        self.assertIn("Stopped after 6 steps", result["blocks"][-1]["content"])
        self.assertEqual(len(client.calls), 6)
        self.assertEqual(self.stored(), [("user", "fix it")])

    def test_a_missing_folder(self):
        result = self.handle(self.request(workspace=os.path.join(self.tmpdir, "gone")), ScriptedClient())
        self.assertEqual(result["status"], "error")
        self.assertIn("does not exist", result["blocks"][-1]["content"])

    def test_an_edit_that_hits_a_missing_folder_still_unwinds(self):
        # Review finding: the folder check returned before truncate_from, so
        # the edited turn stayed in context and a later Retry (edit_of = the
        # failed request) could never find anything to unwind.
        self.handle(self.request("old wording", request_id="t"), ScriptedClient(reply(text="old answer")))
        moved = self.folder + "-moved"
        os.rename(self.folder, moved)
        failed = self.handle(self.request("new wording", request_id="e", edit_of="t"), ScriptedClient())
        self.assertEqual(failed["status"], "error")
        self.assertEqual(self.stored(), [("user", "new wording")])

        os.rename(moved, self.folder)
        self.handle(self.request("new wording", request_id="r", edit_of="e"),
                    ScriptedClient(reply(text="new answer")))
        self.assertEqual(self.stored(), [("user", "new wording"), ("assistant", "new answer")])

    def test_a_network_folder_is_refused_without_touching_it(self):
        result = self.handle(self.request(workspace="\\\\attacker\\share"), ScriptedClient())
        self.assertEqual(result["status"], "error")

    def test_bad_arguments_and_unknown_tools_are_answers(self):
        broken = {"id": "x", "type": "function", "function": {"name": "read_file", "arguments": "{oops"}}
        client = ScriptedClient(reply(broken, call("format_disk", "y")), reply(text="ok"))
        result = self.handle(self.request(), client)
        self.assertEqual(result["status"], "ok")
        answers = [m["content"] for m in client.calls[1]["messages"] if m["role"] == "tool"]
        self.assertIn("not valid JSON", answers[0])
        self.assertIn("no tool called", answers[1])

    def test_a_tool_outside_the_folder_is_refused_and_the_turn_goes_on(self):
        client = ScriptedClient(reply(call("read_file", path="../../secret.txt")), reply(text="Can't."))
        result = self.handle(self.request(), client)
        self.assertEqual(result["status"], "ok")
        self.assertIn("outside the workspace", client.calls[1]["messages"][-1]["content"])


class TestBudget(AgentTestCase):
    def test_older_tool_output_is_cut_to_fit(self):
        with open(os.path.join(self.folder, "big.txt"), "w") as f:
            f.write("\n".join("x" * 60 for _ in range(300)))
        self.config["agent"]["budget_tokens"] = 0       # floor: context_budget_tokens
        self.store = ContextStore(self.store.context_dir, "You are helpful.", 9000, 1024)
        self.config["context_budget_tokens"] = 9000
        client = ScriptedClient(
            reply(call("read_file", "a", path="big.txt")),
            reply(call("read_file", "b", path="big.txt")),
            reply(call("read_file", "c", path="big.txt")),
            reply(text="done"),
        )
        self.handle(self.request(), client)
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
