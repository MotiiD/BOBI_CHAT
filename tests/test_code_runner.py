"""Tests for running a Code turn's tool calls in the app (app/code_runner.py
and its wiring in app/api.py, HANDOFF Task 23).

The server only relays the model's calls (test_agent.py); the app runs them
on the computer whose folder they act on, asks before any change, and sends
the results back as a resume request. Here the "server" is the test: it
writes `tool_calls` responses into the queue and reads the requests the app
sends back. The tools and the folder are real.
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import code_runner
import tools
from api import Api


def _server_tool_specs():
    # Loaded by path: putting server/ on sys.path would shadow app modules.
    spec = importlib.util.spec_from_file_location(
        "server_tool_specs", os.path.join(HERE, "..", "server", "tool_specs.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(name, call_id="c1", **arguments):
    return {"id": call_id, "name": name, "arguments": arguments}


class RunnerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.requests_dir = os.path.join(self.tmpdir, "requests")
        self.responses_dir = os.path.join(self.tmpdir, "responses")
        self.history_dir = os.path.join(self.tmpdir, "history")
        self.project = os.path.join(self.tmpdir, "my-project")
        for folder in (self.requests_dir, self.responses_dir, self.project):
            os.makedirs(folder)
        self.write("app.py", "print('hello')\n")
        self.apis = []

    def tearDown(self):
        for api in self.apis:
            if api._runner:
                api._runner.wait(10)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # -- helpers --

    def make_api(self, code_mode=True):
        api = Api(self.requests_dir, self.responses_dir, "client-A", self.history_dir,
                  code_mode=code_mode)
        self.apis.append(api)
        return api

    def write(self, name, text):
        with open(os.path.join(self.project, name), "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def read(self, name):
        with open(os.path.join(self.project, name), encoding="utf-8") as f:
            return f.read()

    def requests(self):
        found = []
        for name in sorted(os.listdir(self.requests_dir)):
            with open(os.path.join(self.requests_dir, name), encoding="utf-8") as f:
                found.append(json.load(f))
        return found

    def take_requests(self):
        """The requests the app sent, removed from the queue as a server would."""
        found = self.requests()
        for request in found:
            os.remove(os.path.join(self.requests_dir, request["request_id"] + ".json"))
        return found

    def reply(self, request_id, session_id, status="ok", blocks=None, **extra):
        response = {"request_id": request_id, "client_id": "client-A", "session_id": session_id,
                    "status": status, "blocks": blocks or [], "usage": {},
                    "created_at": "2026-01-01T00:00:00Z", **extra}
        with open(os.path.join(self.responses_dir, request_id + ".json"), "w", encoding="utf-8") as f:
            json.dump(response, f)

    def start(self, api, *calls, text=None):
        """A Code turn whose first reply asks for `calls`. Returns (sent,
        what poll_response returned), with the worker finished."""
        if not api._sessions:
            api.new_session("code")
            api.set_workspace(self.project)
        sent = api.send_prompt("do it")
        self.take_requests()
        blocks = [{"type": "text", "content": text}] if text else []
        self.reply(sent["request_id"], sent["session_id"], "tool_calls", blocks,
                   tool_calls=list(calls))
        polled = api.poll_response()
        api._runner.wait()
        return sent, polled + api.poll_response()

    def message(self, api, sent, request_id=None):
        messages = api.load_session(sent["session_id"])["messages"]
        return next(m for m in messages
                    if m["role"] == "bot" and m["request_id"] == (request_id or sent["request_id"]))

    def stored(self, sent):
        with open(os.path.join(self.history_dir, sent["session_id"] + ".json"), encoding="utf-8") as f:
            data = json.load(f)
        return next(m for m in data["messages"]
                    if m["role"] == "bot" and m["request_id"] == sent["request_id"])

    def results_sent(self):
        found = self.take_requests()
        self.assertEqual(len(found), 1, found)
        return found[0]


class TestReadOnlyCalls(RunnerTestCase):
    def test_read_only_calls_run_here_and_the_results_go_back(self):
        api = self.make_api()
        sent, _ = self.start(api, call("read_file", "a", path="app.py"), call("list_dir", "b"))

        request = self.results_sent()
        self.assertEqual(request["resume_of"], sent["request_id"])
        self.assertEqual((request["agent"], request["prompt"], request["session_id"]),
                         ("code", "", sent["session_id"]))
        self.assertEqual([r["call_id"] for r in request["tool_results"]], ["a", "b"])
        self.assertTrue(all(r["ok"] for r in request["tool_results"]))
        self.assertIn("print('hello')", request["tool_results"][0]["output"])
        self.assertEqual(request["tool_results"][0]["summary"], "Read app.py")
        self.assertNotIn("workspace", request)
        self.assertNotIn(self.tmpdir, json.dumps(request))

        message = self.message(api, sent)
        self.assertEqual(message["status"], "tools_done")
        self.assertEqual(message["resume_request_id"], request["request_id"])
        self.assertEqual([b["name"] for b in message["blocks"]], ["read_file", "list_dir"])

    def test_the_page_stays_busy_and_gets_each_step(self):
        api = self.make_api()
        sent, polled = self.start(api, call("read_file", "a", path="app.py"), call("list_dir", "b"),
                                  text="Let me look.")
        first = polled[0]
        self.assertEqual(first["status"], "tool_calls")
        self.assertEqual(first["pending_request_id"], sent["request_id"])
        self.assertNotIn("tool_calls", first)
        self.assertEqual(first["blocks"], [{"type": "text", "content": "Let me look."}])

        updates = [p for p in polled if p.get("update")]
        self.assertEqual(len(updates), 3)          # two steps, then the results sent
        self.assertEqual([u["pending_request_id"] for u in updates[:2]], [sent["request_id"]] * 2)
        resume_id = self.results_sent()["request_id"]
        self.assertEqual(updates[-1]["pending_request_id"], resume_id)
        self.assertEqual(updates[-1]["message"]["status"], "tools_done")
        for update in updates:
            self.assertEqual(update["request_id"], sent["request_id"])
            for field in ("tool_calls", "tool_results", "pending_card"):
                self.assertNotIn(field, update["message"])

    def test_the_answer_after_the_results_is_the_same_turn(self):
        api = self.make_api()
        sent, _ = self.start(api, call("list_dir"))
        resume = self.results_sent()
        self.reply(resume["request_id"], sent["session_id"], "ok",
                   [{"type": "text", "content": "Done."}])
        [answer] = api.poll_response()
        self.assertEqual(answer["blocks"], [{"type": "text", "content": "Done."}])
        last = api.load_session(sent["session_id"])["messages"][-1]
        self.assertEqual(last["turn_of"], sent["request_id"])

        # Retry on a failed continuation retries the whole question.
        api.load_session(sent["session_id"])["messages"]
        self.reply_error_and_retry(api, sent)

    def reply_error_and_retry(self, api, sent):
        sent2, _ = self.start(api, call("list_dir", "z"))
        resume = self.results_sent()
        self.reply(resume["request_id"], sent2["session_id"], "error",
                   [{"type": "box", "style": "error", "content": "LLM down"}])
        api.poll_response()
        self.assertIsNotNone(api.retry(resume["request_id"]))
        [request] = self.take_requests()
        self.assertEqual((request["prompt"], request["edit_of"]), ("do it", sent2["request_id"]))

    def test_an_answer_arriving_after_a_restart_is_kept(self):
        api = self.make_api()
        sent, _ = self.start(api, call("list_dir"))
        resume = self.results_sent()
        reopened = self.make_api()
        self.reply(resume["request_id"], sent["session_id"], "ok",
                   [{"type": "text", "content": "Done."}])
        reopened.poll_response()
        last = reopened.load_session(sent["session_id"])["messages"][-1]
        self.assertEqual(last["blocks"], [{"type": "text", "content": "Done."}])

    def test_tool_errors_are_results_too(self):
        api = self.make_api()
        self.start(api, call("read_file", "a", path="../../outside.txt"),
                   {"id": "b", "name": "read_file", "arguments": None},
                   call("format_disk", "c"))
        results = self.results_sent()["tool_results"]
        self.assertEqual([r["ok"] for r in results], [False, False, False])
        self.assertIn("outside the workspace", results[0]["output"])
        self.assertIn("not valid JSON", results[1]["output"])
        self.assertIn("no tool called", results[2]["output"])

    def test_a_folder_that_vanished_answers_every_call(self):
        api = self.make_api()
        api.new_session("code")
        api.set_workspace(self.project)
        sent = api.send_prompt("do it")
        self.take_requests()
        shutil.rmtree(self.project)
        self.reply(sent["request_id"], sent["session_id"], "tool_calls",
                   tool_calls=[call("list_dir", "a"), call("write_file", "b", path="x", content="")])
        api.poll_response()
        api._runner.wait()
        results = self.results_sent()["tool_results"]
        self.assertEqual([r["ok"] for r in results], [False, False])

    def test_the_working_fields_are_dropped_once_sent(self):
        api = self.make_api()
        sent, _ = self.start(api, call("read_file", path="app.py"))
        stored = self.stored(sent)
        for field in ("tool_calls", "tool_results", "pending_card"):
            self.assertNotIn(field, stored)


class TestBadToolCalls(RunnerTestCase):
    def poll_calls(self, api, tool_calls, kind="code"):
        api.new_session(kind)
        if kind == "code":
            api.set_workspace(self.project)
        sent = api.send_prompt("do it")
        self.take_requests()
        self.reply(sent["request_id"], sent["session_id"], "tool_calls", tool_calls=tool_calls)
        [shown] = api.poll_response()
        if api._runner:
            api._runner.wait()
        return sent, shown

    def test_unusable_calls_end_the_turn_in_words(self):
        for bad in ("nope", [], [{"id": "a", "name": "x"}, {"id": "a", "name": "y"}],
                    [{"name": "list_dir"}], [call("list_dir", f"c{i}") for i in range(21)]):
            api = self.make_api()
            sent, shown = self.poll_calls(api, bad)
            self.assertEqual(shown["status"], "error", bad)
            self.assertNotIn("pending_request_id", shown)
            self.assertEqual(self.requests(), [])
            shutil.rmtree(self.history_dir)

    def test_a_chat_session_never_runs_tools(self):
        api = self.make_api()
        sent, shown = self.poll_calls(api, [call("list_dir")], kind="chat")
        self.assertEqual(shown["status"], "error")
        self.assertEqual(self.requests(), [])

    def test_web_mode_never_runs_tools(self):
        api = self.make_api(code_mode=False)
        api.new_session("chat")
        sent = api.send_prompt("do it")
        self.take_requests()
        self.reply(sent["request_id"], sent["session_id"], "tool_calls", tool_calls=[call("list_dir")])
        [shown] = api.poll_response()
        self.assertEqual(shown["status"], "error")
        self.assertIsNone(api._runner)
        self.assertEqual(self.requests(), [])

    def test_a_worker_failure_ends_the_batch(self):
        api = self.make_api()
        with mock.patch.object(code_runner.tools, "run", side_effect=RuntimeError("bug")):
            sent, polled = self.start(api, call("list_dir"))
        message = self.message(api, sent)
        self.assertEqual(message["status"], "error")
        self.assertEqual(message["blocks"][-1]["style"], "error")
        self.assertEqual(self.requests(), [])
        self.assertIsNone([p for p in polled if p.get("update")][-1]["pending_request_id"])


class TestApproval(RunnerTestCase):
    def paused(self, api, *calls):
        calls = calls or (call("write_file", path="new.txt", content="hi\n"),)
        sent, polled = self.start(api, *calls)
        return sent, polled

    def test_a_change_waits_for_the_user(self):
        api = self.make_api()
        sent, polled = self.paused(api)
        message = self.message(api, sent)
        self.assertEqual(message["status"], "needs_approval")
        card = message["blocks"][-1]
        self.assertEqual((card["type"], card["kind"], card["content"], card["call_id"]),
                         ("approval", "diff", "Create new.txt", "c1"))
        self.assertIn("+hi", card["body"])
        self.assertNotIn("fingerprint", card)
        self.assertNotIn("call", card)
        # Nothing has happened yet, and nothing went to the server.
        self.assertFalse(os.path.exists(os.path.join(self.project, "new.txt")))
        self.assertEqual(self.requests(), [])
        self.assertIsNone(polled[-1]["pending_request_id"])
        # The card the decision is checked against stays in the app only.
        self.assertIn("fingerprint", self.stored(sent)["pending_card"])

    def test_allow_runs_it_and_sends_the_results(self):
        api = self.make_api()
        sent, _ = self.paused(api)
        decided = api.approve(sent["request_id"], "allow")
        self.assertEqual(decided, {"request_id": sent["request_id"],
                                   "session_id": sent["session_id"], "decision": "allow"})
        api._runner.wait()
        self.assertEqual(self.read("new.txt"), "hi\n")
        [result] = self.results_sent()["tool_results"]
        self.assertEqual((result["call_id"], result["ok"], result["summary"]),
                         ("c1", True, "Created new.txt"))
        message = self.message(api, sent)
        self.assertEqual(message["blocks"][-2]["decision"], "allow")
        self.assertEqual(message["blocks"][-1]["content"], "Created new.txt")

    def test_deny_changes_nothing_and_tells_the_model(self):
        api = self.make_api()
        sent, _ = self.paused(api)
        api.approve(sent["request_id"], "deny")
        api._runner.wait()
        self.assertFalse(os.path.exists(os.path.join(self.project, "new.txt")))
        [result] = self.results_sent()["tool_results"]
        self.assertFalse(result["ok"])
        self.assertIn("denied", result["output"])
        self.assertEqual(result["summary"], "Denied: Create new.txt")

    def test_a_card_is_decided_once_and_nonsense_is_refused(self):
        api = self.make_api()
        sent, _ = self.paused(api)
        self.assertIsNone(api.approve(sent["request_id"], "maybe"))
        self.assertIsNone(api.approve("unknown", "allow"))
        self.assertIsNotNone(api.approve(sent["request_id"], "allow"))
        self.assertIsNone(api.approve(sent["request_id"], "deny"))
        api._runner.wait()
        self.assertEqual(len(self.requests()), 1)

    def test_web_mode_cannot_approve(self):
        api = self.make_api()
        sent, _ = self.paused(api)
        self.assertIsNone(self.make_api(code_mode=False).approve(sent["request_id"], "allow"))

    def test_the_file_changing_while_waiting_is_caught(self):
        api = self.make_api()
        sent, _ = self.paused(api)
        self.write("new.txt", "made by hand meanwhile")
        api.approve(sent["request_id"], "allow")
        api._runner.wait()
        self.assertEqual(self.read("new.txt"), "made by hand meanwhile")
        [result] = self.results_sent()["tool_results"]
        self.assertFalse(result["ok"])
        self.assertIn("changed after", result["output"])

    def test_calls_after_the_card_run_after_the_decision_in_order(self):
        api = self.make_api()
        sent, _ = self.paused(api, call("read_file", "a", path="app.py"),
                              call("edit_file", "b", path="app.py", old_text="hello", new_text="hi"),
                              call("read_file", "c", path="app.py"))
        message = self.message(api, sent)
        self.assertEqual([b["type"] for b in message["blocks"]], ["tool", "approval"])
        api.approve(sent["request_id"], "allow")
        api._runner.wait()
        results = self.results_sent()["tool_results"]
        self.assertEqual([r["call_id"] for r in results], ["a", "b", "c"])
        self.assertIn("print('hi')", results[2]["output"])

    def test_a_second_change_waits_again(self):
        api = self.make_api()
        sent, _ = self.paused(api, call("write_file", "a", path="a.txt", content="a"),
                              call("write_file", "b", path="b.txt", content="b"))
        api.approve(sent["request_id"], "allow")
        api._runner.wait()
        message = self.message(api, sent)
        self.assertEqual(message["status"], "needs_approval")
        self.assertEqual(message["blocks"][-1]["content"], "Create b.txt")
        self.assertEqual(self.requests(), [])
        api.approve(sent["request_id"], "deny")
        api._runner.wait()
        results = self.results_sent()["tool_results"]
        self.assertEqual([r["ok"] for r in results], [True, False])
        self.assertFalse(os.path.exists(os.path.join(self.project, "b.txt")))

    def test_a_change_that_cannot_be_shown_is_not_asked_about(self):
        api = self.make_api()
        sent, _ = self.paused(api, call("edit_file", path="app.py", old_text="nowhere", new_text="x"))
        self.assertNotIn("approval", [b["type"] for b in self.message(api, sent)["blocks"]])
        [result] = self.results_sent()["tool_results"]
        self.assertIn("not found", result["output"])

    def test_a_command_is_shown_before_it_runs(self):
        api = self.make_api()
        sent, _ = self.paused(api, call("run_command", command="echo hi"))
        card = self.message(api, sent)["blocks"][-1]
        self.assertEqual((card["kind"], card["body"]), ("command", "echo hi"))

    def test_the_card_survives_a_restart(self):
        api = self.make_api()
        sent, _ = self.paused(api)
        reopened = self.make_api()
        reopened._runner.wait()
        self.assertEqual(self.requests(), [])           # still the user's turn
        self.assertIsNotNone(reopened.approve(sent["request_id"], "allow"))
        reopened._runner.wait()
        self.assertEqual(self.read("new.txt"), "hi\n")
        self.assertEqual(len(self.requests()), 1)


class TestMovingOn(RunnerTestCase):
    def test_a_new_message_abandons_the_waiting_card(self):
        api = self.make_api()
        sent, _ = self.start(api, call("write_file", path="new.txt", content="hi\n"))
        api.send_prompt("never mind")
        self.take_requests()
        self.assertIsNone(api.approve(sent["request_id"], "allow"))
        api._runner.wait()
        self.assertFalse(os.path.exists(os.path.join(self.project, "new.txt")))
        self.assertEqual(self.requests(), [])
        stored = self.stored(sent)
        self.assertTrue(stored["abandoned"])
        self.assertNotIn("pending_card", stored)

    def test_stop_ends_the_batch(self):
        api = self.make_api()
        sent, _ = self.start(api, call("write_file", path="new.txt", content="hi\n"))
        stopped = api.cancel(sent["request_id"])
        self.assertEqual((stopped["request_id"], stopped["status"]), (sent["request_id"], "cancelled"))
        self.assertEqual(stopped["blocks"][-1]["content"], "Stopped.")
        self.assertNotIn("pending_card", stopped)
        self.assertIsNone(api.approve(sent["request_id"], "allow"))
        # The chat is free again.
        self.assertIsNotNone(api.send_prompt("something else"))

    def test_an_app_closed_mid_batch_carries_on(self):
        api = self.make_api()
        api.new_session("code")
        api.set_workspace(self.project)
        sent = api.send_prompt("do it")
        self.take_requests()
        self.reply(sent["request_id"], sent["session_id"], "tool_calls",
                   tool_calls=[call("list_dir", "a"), call("read_file", "b", path="app.py")])
        with mock.patch.object(api._runner, "submit"):        # closed before it ran
            api.poll_response()
        self.assertEqual(self.stored(sent)["status"], "tool_calls")

        reopened = self.make_api()
        reopened._runner.wait()
        results = self.results_sent()["tool_results"]
        self.assertEqual([r["call_id"] for r in results], ["a", "b"])
        self.assertEqual(reopened.load_session(sent["session_id"])["messages"][-1]["status"],
                         "tools_done")

    def test_a_deleted_chat_stops_its_batch(self):
        api = self.make_api()
        sent, _ = self.start(api, call("write_file", path="new.txt", content="hi\n"))
        api.delete_session(sent["session_id"])
        self.assertIsNone(api.approve(sent["request_id"], "allow"))
        self.assertEqual(self.requests(), [])


class TestReviewFindings(RunnerTestCase):
    """Regressions for the Task 23 code review."""

    def test_no_result_names_the_folder_path(self):
        api = self.make_api()
        # The model's own argument may be echoed back -- it wrote it -- so
        # the absolute path it tries is one that says nothing about the folder.
        self.start(api, call("read_file", "a", path="../outside.txt"),
                   call("read_file", "b", path=os.path.abspath(os.sep + "elsewhere.txt")))
        request = self.results_sent()
        self.assertNotIn(self.tmpdir.lower(), json.dumps(request).lower())
        self.assertNotIn(json.dumps(self.tmpdir)[1:-1].lower(), json.dumps(request).lower())
        self.assertIn("my-project", request["tool_results"][0]["output"])

    def test_hide_root(self):
        root = os.path.join(self.tmpdir, "my-project")
        text = f"error in {root}{os.sep}a.py and {root.replace(os.sep, '/')}/b.py"
        hidden = code_runner.hide_root(text, root)
        self.assertNotIn(self.tmpdir, hidden)
        self.assertIn("my-project", hidden)
        self.assertEqual(code_runner.hide_root("", root), "")
        self.assertEqual(code_runner.hide_root("x", ""), "x")
        # Only whole paths: a sibling folder whose name starts the same stays.
        self.assertEqual(code_runner.hide_root(root + "2" + os.sep + "a", root), root + "2" + os.sep + "a")

    def test_hide_root_leaves_a_drive_root_alone(self):
        source = "spec: 1\ndoc: x\nfunc(c: int)\nC:\\Windows"
        for drive_root in ("C:\\", "c:/", "/"):
            self.assertEqual(code_runner.hide_root(source, drive_root), source)

    def test_a_card_runs_in_the_folder_it_was_shown_for(self):
        other = os.path.join(self.tmpdir, "other-project")
        os.makedirs(other)
        api = self.make_api()
        sent, _ = self.start(api, call("write_file", path="new.txt", content="hi\n"))
        api.set_workspace(other)                       # switched while the card waits
        api.approve(sent["request_id"], "allow")
        api._runner.wait()
        self.assertEqual(self.read("new.txt"), "hi\n")
        self.assertFalse(os.path.exists(os.path.join(other, "new.txt")))

    def test_an_allowed_call_is_not_run_again_after_a_crash(self):
        api = self.make_api()
        sent, _ = self.start(api, call("write_file", path="new.txt", content="hi\n"))
        # The app dies after Allow, while the call is running: the saved
        # transcript has the card allowed and started, with no result.
        path = os.path.join(self.history_dir, sent["session_id"] + ".json")
        with mock.patch.object(api._runner, "submit"):
            api.approve(sent["request_id"], "allow")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        message = next(m for m in data["messages"] if m.get("request_id") == sent["request_id"]
                       and m["role"] == "bot")
        message["pending_card"]["started"] = True
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)

        reopened = self.make_api()
        reopened._runner.wait()
        self.assertFalse(os.path.exists(os.path.join(self.project, "new.txt")))
        [result] = self.results_sent()["tool_results"]
        self.assertFalse(result["ok"])
        self.assertIn("not run again", result["output"])

    def test_the_started_mark_is_saved_before_the_call_runs(self):
        api = self.make_api()
        sent, _ = self.start(api, call("write_file", path="new.txt", content="hi\n"))
        seen = []

        def run_approved(*args, **hooks):
            seen.append(self.stored(sent)["pending_card"].get("started"))
            return tools.ToolResult(True, "ok", "ok")

        with mock.patch.object(code_runner.tools, "run_approved", side_effect=run_approved):
            api.approve(sent["request_id"], "allow")
            api._runner.wait()
        self.assertEqual(seen, [True])

    def test_stop_just_after_the_results_went_out_stops_the_turn(self):
        api = self.make_api()
        sent, _ = self.start(api, call("list_dir"))
        resume = self.results_sent()
        # The page still thinks it is waiting on the tool_calls reply.
        stopped = api.cancel(sent["request_id"])
        self.assertEqual((stopped["request_id"], stopped["status"]), (resume["request_id"], "cancelled"))
        self.assertNotIn(resume["request_id"], api._pending)
        # The server's late answer -- even more tool calls -- is dropped.
        self.reply(resume["request_id"], sent["session_id"], "tool_calls",
                   tool_calls=[call("write_file", "w", path="late.txt", content="x")])
        self.assertEqual(api.poll_response(), [])
        api._runner.wait()
        self.assertFalse(os.path.exists(os.path.join(self.project, "late.txt")))

    def test_tool_calls_for_a_turn_the_user_left_are_not_run(self):
        api = self.make_api()
        api.new_session("code")
        api.set_workspace(self.project)
        old = api.send_prompt("first")
        self.take_requests()
        reopened = self.make_api()                 # closed and opened again
        reopened.load_session(old["session_id"])
        self.assertIsNotNone(reopened.send_prompt("second"))
        self.take_requests()

        self.reply(old["request_id"], old["session_id"], "tool_calls",
                   tool_calls=[call("write_file", path="new.txt", content="hi\n")])
        [shown] = reopened.poll_response()
        reopened._runner.wait()
        self.assertEqual(shown["status"], "cancelled")
        self.assertNotIn("pending_request_id", shown)
        self.assertEqual(self.requests(), [])
        self.assertIsNone(reopened.approve(old["request_id"], "allow"))


class TestRunningCommand(RunnerTestCase):
    """The owner's report: a command printed its error and then sat there
    until its 120 s timeout, with nothing to see and nothing to press."""

    SLOW = "import sys, time; print('Error: it broke'); sys.stdout.flush(); time.sleep(60)"

    def command(self):
        return call("run_command", command=f'"{sys.executable}" -c "{self.SLOW}"', timeout=120)

    def wait_until(self, test, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if test():
                return True
            time.sleep(0.1)
        return False

    def running_step(self, api, sent):
        steps = [b for b in self.message(api, sent)["blocks"] if b.get("running")]
        return steps[0] if steps else None

    def test_the_output_is_shown_while_it_runs_and_stop_ends_only_the_command(self):
        api = self.make_api()
        sent, _ = self.start(api, self.command(), call("list_dir", "after"))
        api.approve(sent["request_id"], "allow")
        self.assertTrue(self.wait_until(
            lambda: "it broke" in ((self.running_step(api, sent) or {}).get("output") or "")))
        self.assertIn("Running `", self.running_step(api, sent)["content"])
        # The page got it as an update too.
        live = [u for u in api.poll_response() if u.get("update")]
        self.assertTrue(any(b.get("running") for u in live for b in u["message"]["blocks"]))

        started = time.monotonic()
        self.assertTrue(api.stop_command(sent["request_id"]))
        api._runner.wait()
        self.assertLess(time.monotonic() - started, 15)

        results = self.results_sent()["tool_results"]
        # The model gets what was printed, and the batch went on.
        self.assertIn("Error: it broke", results[0]["output"])
        self.assertIn("stopped the command", results[0]["output"])
        self.assertEqual([r["call_id"] for r in results], ["c1", "after"])
        blocks = self.message(api, sent)["blocks"]
        self.assertFalse(any(b.get("running") for b in blocks))
        step = [b for b in blocks if b.get("call_id") == "c1" and b["type"] == "tool"][0]
        self.assertIn("stopped by you", step["content"])

    def test_the_composer_stop_ends_a_running_command_too(self):
        api = self.make_api()
        sent, _ = self.start(api, self.command())
        api.approve(sent["request_id"], "allow")
        self.assertTrue(self.wait_until(lambda: self.running_step(api, sent) is not None))
        started = time.monotonic()
        stopped = api.cancel(sent["request_id"])
        self.assertFalse(any(b.get("running") for b in stopped["blocks"]))
        api._runner.wait()
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(self.requests(), [])          # the turn is over: nothing sent

    def test_stop_command_with_nothing_running(self):
        api = self.make_api()
        sent, _ = self.start(api, call("list_dir"))
        self.assertFalse(api.stop_command(sent["request_id"]))
        self.assertFalse(api.stop_command("unknown"))
        self.assertFalse(self.make_api(code_mode=False).stop_command(sent["request_id"]))

    def test_tool_output_on_screen_keeps_its_end(self):
        block = code_runner.tool_block("run_command", "Ran", False, "start\n" + "x" * 20_000 + "\nTraceback: boom")
        self.assertIn("Traceback: boom", block["output"])
        self.assertTrue(block["output"].startswith("start"))


class TestPieces(unittest.TestCase):
    def test_the_server_offers_exactly_the_tools_the_app_runs(self):
        self.assertEqual(_server_tool_specs().definitions(), tools.definitions())

    def test_tool_output_on_screen_is_capped(self):
        block = code_runner.tool_block("run_command", "Ran `x`", False, "y" * 10_000)
        self.assertLessEqual(len(block["output"]), code_runner.TOOL_OUTPUT_SHOWN + 60)
        self.assertEqual((block["type"], block["ok"]), ("tool", False))

    def test_an_approval_block_shows_only_what_the_page_needs(self):
        card = {"title": "Edit a.py", "kind": "diff", "body": "-a\n+b", "note": "n",
                "fingerprint": "f", "call": "digest"}
        block = code_runner.approval_block(card, "c1")
        self.assertEqual(block, {"type": "approval", "content": "Edit a.py", "kind": "diff",
                                 "body": "-a\n+b", "call_id": "c1", "note": "n"})

    def test_clean_calls(self):
        self.assertEqual(code_runner.clean_calls([{"id": "a", "name": "list_dir", "arguments": "x"}]),
                         [{"id": "a", "name": "list_dir", "arguments": None}])
        for bad in (None, {}, [], ["x"], [{"id": 1, "name": "n"}], [{"id": "a", "name": 2}],
                    [{"id": "a", "name": "n"}, {"id": "a", "name": "n"}]):
            self.assertIsNone(code_runner.clean_calls(bad), bad)


if __name__ == "__main__":
    unittest.main()
