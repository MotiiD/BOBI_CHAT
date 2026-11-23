"""Tests for Chat / Code sessions and the folder a Code session works in
(HANDOFF Task 17).

Code mode exists only in the desktop window (`Api(code_mode=True)`): its
sessions work in a folder on this machine. Web mode's Apis are built without
it, and must behave exactly as before whatever a caller sends.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import api as api_module
from api import Api


class CodeModeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.requests_dir = os.path.join(self.tmpdir, "requests")
        self.responses_dir = os.path.join(self.tmpdir, "responses")
        self.history_dir = os.path.join(self.tmpdir, "history")
        self.project = os.path.join(self.tmpdir, "my-project")
        self.other = os.path.join(self.tmpdir, "other-project")
        for folder in (self.requests_dir, self.responses_dir, self.project, self.other):
            os.makedirs(folder)
        self.picked = []          # what the fake dialog will answer, in order
        self.dialog_starts = []   # the folder each dialog opened in

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def pick_folder(self, start):
        self.dialog_starts.append(start)
        return self.picked.pop(0) if self.picked else None

    def make_api(self, code_mode=True):
        return Api(
            self.requests_dir, self.responses_dir, "client-A", self.history_dir,
            code_mode=code_mode, pick_folder=self.pick_folder if code_mode else None,
        )

    def requests(self):
        found = []
        for name in sorted(os.listdir(self.requests_dir)):
            with open(os.path.join(self.requests_dir, name), encoding="utf-8") as f:
                found.append(json.load(f))
        return found

    def only_request(self):
        found = self.requests()
        self.assertEqual(len(found), 1)
        return found[0]

    def code_session(self, api, folder=None):
        api.new_session("code")
        if folder:
            self.assertIn("workspace", api.set_workspace(folder))


class TestKinds(CodeModeTestCase):
    def test_sessions_are_chats_by_default(self):
        api = self.make_api()
        self.assertEqual(api.new_session()["kind"], "chat")

    def test_a_code_session(self):
        api = self.make_api()
        created = api.new_session("code")
        self.assertEqual(created["kind"], "code")
        self.assertEqual(created["workspace"], "")
        self.assertEqual(api.get_sessions()[0]["kind"], "code")

    def test_an_unknown_kind_is_a_chat(self):
        self.assertEqual(self.make_api().new_session("admin")["kind"], "chat")

    def test_without_code_mode_everything_is_a_chat(self):
        # Web mode: a caller asking for Code gets a Chat.
        api = self.make_api(code_mode=False)
        self.assertEqual(api.new_session("code")["kind"], "chat")
        self.assertEqual(api.get_features(), {"code_mode": False})

    def test_the_window_has_code_mode(self):
        self.assertEqual(self.make_api().get_features(), {"code_mode": True})

    def test_a_session_from_before_kinds_existed_is_a_chat(self):
        api = self.make_api()
        os.makedirs(self.history_dir, exist_ok=True)
        with open(os.path.join(self.history_dir, "old.json"), "w", encoding="utf-8") as f:
            json.dump({"session_id": "old", "client_id": "client-A", "title": "t",
                       "created_at": "2024-01-01T00:00:00Z", "messages": []}, f)
        reopened = self.make_api()
        self.assertEqual(reopened.get_sessions()[0]["kind"], "chat")
        self.assertEqual(reopened.load_session("old")["kind"], "chat")

    def test_load_session_reports_kind_and_folder(self):
        api = self.make_api()
        self.code_session(api, self.project)
        session_id = api.get_sessions()[0]["session_id"]
        loaded = api.load_session(session_id)
        self.assertEqual((loaded["kind"], loaded["workspace"]), ("code", self.project))


class TestWorkspace(CodeModeTestCase):
    def test_choosing_a_folder_sets_it_on_the_session(self):
        api = self.make_api()
        api.new_session("code")
        self.picked = [self.project]
        result = api.choose_folder()

        self.assertEqual(result, {"workspace": self.project, "name": "my-project"})
        self.assertEqual(api.get_sessions()[0]["workspace"], self.project)

    def test_a_cancelled_dialog_changes_nothing(self):
        api = self.make_api()
        self.code_session(api, self.project)
        self.assertIsNone(api.choose_folder())
        self.assertEqual(api.get_sessions()[0]["workspace"], self.project)

    def test_the_dialog_opens_in_the_current_folder(self):
        api = self.make_api()
        self.code_session(api, self.project)
        api.choose_folder()
        self.assertEqual(self.dialog_starts, [self.project])

    def test_a_folder_that_vanished_is_refused(self):
        api = self.make_api()
        api.new_session("code")
        self.assertIn("error", api.set_workspace(os.path.join(self.tmpdir, "gone")))

    def test_a_relative_path_is_refused(self):
        api = self.make_api()
        api.new_session("code")
        self.assertIn("error", api.set_workspace("my-project"))
        self.assertIn("error", api.set_workspace(""))
        self.assertIn("error", api.set_workspace(None))

    def test_a_file_is_not_a_folder(self):
        path = os.path.join(self.project, "a.txt")
        with open(path, "w") as f:
            f.write("x")
        api = self.make_api()
        api.new_session("code")
        self.assertIn("error", api.set_workspace(path))

    def test_a_chat_has_no_folder(self):
        api = self.make_api()
        api.new_session("chat")
        self.assertIn("error", api.set_workspace(self.project))

    def test_without_code_mode_there_are_no_folders(self):
        api = self.make_api(code_mode=False)
        api.new_session("code")
        self.assertIn("error", api.set_workspace(self.project))
        self.assertIn("error", api.choose_folder())
        self.assertEqual(api.get_recent_folders(), [])

    def test_a_failing_dialog_is_reported_not_raised(self):
        def broken(start):
            raise RuntimeError("no GUI")

        api = Api(self.requests_dir, self.responses_dir, "client-A", self.history_dir,
                  code_mode=True, pick_folder=broken)
        api.new_session("code")
        self.assertIn("error", api.choose_folder())

    def test_the_folder_survives_a_restart(self):
        api = self.make_api()
        self.code_session(api, self.project)
        self.assertEqual(self.make_api().get_sessions()[0]["workspace"], self.project)


class TestRecentFolders(CodeModeTestCase):
    def test_newest_first_without_repeats(self):
        api = self.make_api()
        self.code_session(api, self.project)
        api.set_workspace(self.other)
        api.set_workspace(self.project)
        self.assertEqual(
            [f["path"] for f in api.get_recent_folders()], [self.project, self.other]
        )
        self.assertEqual(api.get_recent_folders()[0]["name"], "my-project")

    def test_a_new_code_session_starts_in_the_last_folder(self):
        api = self.make_api()
        self.code_session(api, self.project)
        self.assertEqual(api.new_session("code")["workspace"], self.project)

    def test_folders_that_no_longer_exist_are_not_offered(self):
        api = self.make_api()
        self.code_session(api, self.other)
        api.set_workspace(self.project)
        shutil.rmtree(self.other)
        self.assertEqual([f["path"] for f in api.get_recent_folders()], [self.project])

    def test_the_list_is_capped(self):
        api = self.make_api()
        api.new_session("code")
        for i in range(api_module.MAX_RECENT_FOLDERS + 3):
            folder = os.path.join(self.tmpdir, f"p{i}")
            os.makedirs(folder)
            api.set_workspace(folder)
        self.assertEqual(len(api.get_recent_folders()), api_module.MAX_RECENT_FOLDERS)

    def test_the_list_is_not_mistaken_for_a_chat(self):
        api = self.make_api()
        self.code_session(api, self.project)
        self.assertTrue(os.path.isfile(os.path.join(self.history_dir, api_module.RECENT_FOLDERS_FILE)))
        self.assertEqual(len(self.make_api().get_sessions()), 1)


class TestTheRequest(CodeModeTestCase):
    def test_a_chat_turn(self):
        api = self.make_api()
        api.new_session("chat")
        api.send_prompt("hello")
        request = self.only_request()
        self.assertEqual((request["agent"], request["workspace"]), ("chat", ""))

    def test_a_code_turn_names_its_folder(self):
        api = self.make_api()
        self.code_session(api, self.project)
        api.send_prompt("fix the bug")
        request = self.only_request()
        self.assertEqual((request["agent"], request["workspace"]), ("code", self.project))
        # Never history: still one prompt and nothing from earlier turns.
        self.assertEqual(request["prompt"], "fix the bug")

    def test_a_code_turn_needs_a_folder(self):
        api = self.make_api()
        api.new_session("code")
        self.assertIsNone(api.send_prompt("fix the bug"))
        self.assertEqual(self.requests(), [])
        self.assertEqual(api.get_sessions()[0]["message_count"], 0)

    def test_retry_keeps_the_folder(self):
        api = self.make_api()
        self.code_session(api, self.project)
        sent = api.send_prompt("fix the bug")
        os.remove(os.path.join(self.requests_dir, sent["request_id"] + ".json"))
        api.retry(sent["request_id"])
        self.assertEqual(self.only_request()["workspace"], self.project)

    def test_the_folder_on_the_wire_follows_a_change(self):
        api = self.make_api()
        self.code_session(api, self.project)
        api.set_workspace(self.other)
        api.send_prompt("now here")
        self.assertEqual(self.only_request()["workspace"], self.other)

    def test_web_mode_never_sends_a_folder(self):
        # Even a session file that says "code" -- written by the window into
        # a folder a web Api somehow reads -- goes out as a plain chat.
        window = self.make_api()
        self.code_session(window, self.project)
        session_id = window.get_sessions()[0]["session_id"]

        web = self.make_api(code_mode=False)
        web.load_session(session_id)
        web.send_prompt("hello")
        request = self.only_request()
        self.assertEqual((request["agent"], request["workspace"]), ("chat", ""))


class TestApprove(CodeModeTestCase):
    """The app's half of a paused Code turn: Allow / Deny become a request."""

    def paused_turn(self, api):
        self.code_session(api, self.project)
        sent = api.send_prompt("make a file")
        os.remove(os.path.join(self.requests_dir, sent["request_id"] + ".json"))
        response = {
            "request_id": sent["request_id"], "client_id": "client-A",
            "session_id": sent["session_id"], "status": "needs_approval",
            "blocks": [
                {"type": "tool", "name": "read_file", "content": "Read a.py", "ok": True, "output": "x"},
                {"type": "approval", "content": "Create b.txt", "kind": "diff", "body": "+hi",
                 "call_id": "call-7", "resume_of": sent["request_id"]},
            ],
            "usage": {}, "created_at": "2026-01-01T00:00:00Z",
        }
        self.reply(response)
        self.assertEqual(api.poll_response()[0]["status"], "needs_approval")
        return sent

    def reply(self, response):
        with open(os.path.join(self.responses_dir, response["request_id"] + ".json"), "w",
                  encoding="utf-8") as f:
            json.dump(response, f)

    def test_allow_sends_the_ids_never_the_change(self):
        api = self.make_api()
        sent = self.paused_turn(api)
        decided = api.approve(sent["request_id"], "allow")

        request = self.only_request()
        self.assertEqual(request["request_id"], decided["request_id"])
        self.assertEqual(request["resume_of"], sent["request_id"])
        self.assertEqual(request["approval"], {"call_id": "call-7", "decision": "allow"})
        self.assertEqual((request["agent"], request["workspace"]), ("code", self.project))
        self.assertEqual(request["prompt"], "")
        self.assertNotIn("+hi", json.dumps(request))

    def test_the_card_remembers_the_decision(self):
        api = self.make_api()
        sent = self.paused_turn(api)
        api.approve(sent["request_id"], "deny")
        card = api.load_session(sent["session_id"])["messages"][-1]["blocks"][-1]
        self.assertEqual(card["decision"], "deny")
        # Survives a restart.
        reopened = self.make_api()
        card = reopened.load_session(sent["session_id"])["messages"][-1]["blocks"][-1]
        self.assertEqual(card["decision"], "deny")

    def test_a_card_is_decided_once(self):
        api = self.make_api()
        sent = self.paused_turn(api)
        self.assertIsNotNone(api.approve(sent["request_id"], "allow"))
        self.assertIsNone(api.approve(sent["request_id"], "deny"))
        self.assertEqual(len(self.requests()), 1)

    def test_nonsense_is_refused(self):
        api = self.make_api()
        sent = self.paused_turn(api)
        self.assertIsNone(api.approve(sent["request_id"], "maybe"))
        self.assertIsNone(api.approve("unknown", "allow"))
        self.assertEqual(self.requests(), [])

    def test_web_mode_cannot_approve(self):
        api = self.make_api()
        sent = self.paused_turn(api)
        web = self.make_api(code_mode=False)
        self.assertIsNone(web.approve(sent["request_id"], "allow"))

    def test_the_continuation_lands_in_the_same_turn(self):
        api = self.make_api()
        sent = self.paused_turn(api)
        decided = api.approve(sent["request_id"], "allow")
        os.remove(os.path.join(self.requests_dir, decided["request_id"] + ".json"))
        self.reply({"request_id": decided["request_id"], "client_id": "client-A",
                    "session_id": sent["session_id"], "status": "error",
                    "blocks": [{"type": "box", "style": "error", "content": "LLM down"}],
                    "usage": {}, "created_at": "2026-01-01T00:00:01Z"})
        api.poll_response()

        last = api.load_session(sent["session_id"])["messages"][-1]
        self.assertEqual(last["turn_of"], sent["request_id"])

        # Retry on the failed continuation retries the whole question.
        retried = api.retry(decided["request_id"])
        self.assertIsNotNone(retried)
        request = self.only_request()
        self.assertEqual((request["prompt"], request["edit_of"]), ("make a file", sent["request_id"]))
        messages = api.load_session(sent["session_id"])["messages"]
        self.assertEqual([m["role"] for m in messages], ["user"])

    def test_a_continuation_arriving_after_a_restart_is_kept(self):
        api = self.make_api()
        sent = self.paused_turn(api)
        decided = api.approve(sent["request_id"], "allow")

        reopened = self.make_api()          # the app was closed and opened again
        self.reply({"request_id": decided["request_id"], "client_id": "client-A",
                    "session_id": sent["session_id"], "status": "ok",
                    "blocks": [{"type": "text", "content": "Done."}],
                    "usage": {}, "created_at": "2026-01-01T00:00:01Z"})
        reopened.poll_response()
        last = reopened.load_session(sent["session_id"])["messages"][-1]
        self.assertEqual(last["blocks"], [{"type": "text", "content": "Done."}])

    def test_code_turns_wait_longer(self):
        api = Api(self.requests_dir, self.responses_dir, "client-A", self.history_dir,
                  request_timeout=0.0, code_mode=True, code_request_timeout=60)
        self.code_session(api, self.project)
        api.send_prompt("slow work")
        self.assertEqual(api.poll_response(), [])

        chat = Api(self.requests_dir, self.responses_dir, "client-B", self.history_dir,
                   request_timeout=0.0, code_mode=True, code_request_timeout=60)
        chat.new_session("chat")
        chat.send_prompt("quick question")
        self.assertEqual(chat.poll_response()[0]["status"], "error")


if __name__ == "__main__":
    unittest.main()
