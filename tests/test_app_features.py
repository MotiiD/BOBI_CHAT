"""Tests for the app-side features layered on top of basic routing.

Covers the parts of the bridge the UI depends on but that no other test
exercises: the server-online indicator, session rename/delete, retrying a
failed turn, and giving up on a request nothing is going to answer.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from api import HEARTBEAT_GOOD_WITHIN, Api, plain_text


def stamp(seconds_ago=0):
    moment = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class AppTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.requests_dir = os.path.join(self.tmpdir, "requests")
        self.responses_dir = os.path.join(self.tmpdir, "responses")
        self.history_dir = os.path.join(self.tmpdir, "history")
        self.status_path = os.path.join(self.tmpdir, "server.status.json")
        os.makedirs(self.requests_dir)
        os.makedirs(self.responses_dir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def make_api(self, client_id="client-AAA", request_timeout=180.0):
        return Api(
            self.requests_dir,
            self.responses_dir,
            client_id,
            self.history_dir,
            status_path=self.status_path,
            request_timeout=request_timeout,
        )

    def write_status(self, **fields):
        with open(self.status_path, "w", encoding="utf-8") as handle:
            json.dump(fields, handle)

    def answer_all(self, status="ok", blocks=None):
        """Stand in for the server: reply to every queued request."""
        for fname in sorted(os.listdir(self.requests_dir)):
            if not fname.endswith(".json"):
                continue
            path = os.path.join(self.requests_dir, fname)
            with open(path, encoding="utf-8") as handle:
                request = json.load(handle)
            os.remove(path)
            response = {
                "request_id": request["request_id"],
                "client_id": request["client_id"],
                "session_id": request["session_id"],
                "status": status,
                "blocks": blocks
                or [{"type": "text", "content": "You said: " + request["prompt"]}],
                "usage": {"context_tokens": 42, "budget_tokens": 8000, "turns": 1},
                "created_at": stamp(),
            }
            out = os.path.join(self.responses_dir, request["request_id"] + ".json")
            with open(out, "w", encoding="utf-8") as handle:
                json.dump(response, handle)


class TestStatus(AppTestCase):
    def test_no_heartbeat_file_means_offline(self):
        api = self.make_api()
        status = api.get_status()
        self.assertFalse(status["online"])
        self.assertEqual(status["llm"], "unknown")
        self.assertEqual(status["pending"], 0)

    def test_fresh_heartbeat_means_online(self):
        self.write_status(updated_at=stamp(), llm="configured")
        api = self.make_api()
        status = api.get_status()
        self.assertTrue(status["online"])
        self.assertEqual(status["llm"], "configured")

    def test_stale_heartbeat_means_offline(self):
        # A server that was killed leaves its last heartbeat behind. The file
        # existing is not evidence that anything is running.
        self.write_status(updated_at=stamp(HEARTBEAT_GOOD_WITHIN + 30), llm="stub")
        api = self.make_api()
        self.assertFalse(api.get_status()["online"])

    def test_unparseable_timestamp_means_offline(self):
        self.write_status(updated_at="not a date", llm="stub")
        api = self.make_api()
        self.assertFalse(api.get_status()["online"])

    def test_explicit_offline_status_beats_any_grace(self):
        # A server saying "I am going away" is not a missed heartbeat.
        self.write_status(updated_at=stamp(), llm="stub")
        api = self.make_api()
        self.assertTrue(api.get_status()["online"])

        self.write_status(updated_at=stamp(), llm="stub", status="stopping")
        self.assertFalse(api.get_status()["online"])

    def test_a_late_heartbeat_does_not_drop_a_good_server(self):
        # The point of the grace window: the server stamps every 2s, and one
        # slow beat (a long LLM call, a busy disk) used to flip the dot to red
        # mid-conversation and then flip it straight back.
        self.write_status(updated_at=stamp(), llm="stub")
        api = self.make_api()
        self.assertTrue(api.get_status()["online"])

        # Now the stamp goes quiet, but not yet past the window.
        self.write_status(updated_at=stamp(HEARTBEAT_GOOD_WITHIN - 1), llm="stub")
        self.assertTrue(api.get_status()["online"])

    def test_the_grace_window_does_run_out(self):
        # A server that stops stamping altogether does eventually go red: the
        # window is a grace period, not an amnesty.
        self.write_status(updated_at=stamp(), llm="stub")
        api = self.make_api()
        self.assertTrue(api.get_status()["online"])

        # The file stops changing and its stamp ages past the window. Only the
        # clock stands between online and offline now, so wind it back rather
        # than sleeping through it.
        self.write_status(updated_at=stamp(HEARTBEAT_GOOD_WITHIN + 5), llm="stub")
        api.get_status()                                   # sees the new file
        api._last_good_at -= HEARTBEAT_GOOD_WITHIN + 1     # ...and 16s pass
        self.assertFalse(api.get_status()["online"])

    def test_a_changing_file_counts_as_alive_whatever_its_stamp_says(self):
        # Two machines rarely agree about the clock, so a heartbeat written
        # right now can read as minutes old on the device showing the dot.
        # A file that keeps changing is a server that keeps running.
        self.write_status(updated_at=stamp(600), llm="stub")
        api = self.make_api()
        self.assertFalse(api.get_status()["online"])  # first sighting: no evidence

        self.write_status(updated_at=stamp(600), llm="stub", pid=999)
        self.assertTrue(api.get_status()["online"])

    def test_pickers_keep_their_options_while_the_server_is_away(self):
        # Emptying the model list on a blip would drop the user's selection.
        self.write_status(
            updated_at=stamp(HEARTBEAT_GOOD_WITHIN + 60),
            llm="stub",
            models=["m1", "m2"],
            default_model="m1",
        )
        api = self.make_api()
        status = api.get_status()
        self.assertFalse(status["online"])
        self.assertEqual(status["models"], ["m1", "m2"])

    def test_stub_mode_is_reported_distinctly(self):
        # "Online but answering with the stub" has to look different from
        # "online and talking to the model", or a misconfigured endpoint reads
        # exactly like a working one.
        self.write_status(updated_at=stamp(), llm="stub")
        api = self.make_api()
        status = api.get_status()
        self.assertTrue(status["online"])
        self.assertEqual(status["llm"], "stub")

    def test_pending_count_tracks_in_flight_requests(self):
        self.write_status(updated_at=stamp(), llm="stub")
        api = self.make_api()
        api.send_prompt("one")
        api.send_prompt("two")
        self.assertEqual(api.get_status()["pending"], 2)
        self.answer_all()
        api.poll_response()
        self.assertEqual(api.get_status()["pending"], 0)


class TestRename(AppTestCase):
    def test_rename_persists_across_restart(self):
        api = self.make_api()
        session_id = api.send_prompt("Hello")["session_id"]

        renamed = api.rename_session(session_id, "  Budget notes  ")
        self.assertEqual(renamed["title"], "Budget notes")

        reopened = self.make_api()
        self.assertEqual(reopened.get_sessions()[0]["title"], "Budget notes")

    def test_blank_title_falls_back(self):
        api = self.make_api()
        session_id = api.send_prompt("Hello")["session_id"]
        self.assertEqual(api.rename_session(session_id, "   ")["title"], "New Chat")

    def test_long_title_is_capped(self):
        api = self.make_api()
        session_id = api.send_prompt("Hello")["session_id"]
        renamed = api.rename_session(session_id, "x" * 500)
        self.assertEqual(len(renamed["title"]), 80)

    def test_unknown_session_returns_none(self):
        self.assertIsNone(self.make_api().rename_session("nope", "Title"))

    def test_chosen_title_survives_later_prompts(self):
        api = self.make_api()
        api.send_prompt("First question")
        api.rename_session(api._current_session_id, "Chosen name")
        api.send_prompt("Second question")
        self.assertEqual(api.get_sessions()[0]["title"], "Chosen name")


class TestDelete(AppTestCase):
    def test_delete_removes_the_file_and_the_session(self):
        api = self.make_api()
        session_id = api.send_prompt("Hello")["session_id"]
        path = os.path.join(self.history_dir, session_id + ".json")
        self.assertTrue(os.path.exists(path))

        self.assertTrue(api.delete_session(session_id)["deleted"])
        self.assertFalse(os.path.exists(path))
        self.assertEqual(api.get_sessions(), [])

    def test_delete_does_not_come_back_after_restart(self):
        api = self.make_api()
        session_id = api.send_prompt("Hello")["session_id"]
        api.delete_session(session_id)
        self.assertEqual(self.make_api().get_sessions(), [])

    def test_deleting_the_open_session_clears_it(self):
        api = self.make_api()
        session_id = api.send_prompt("Hello")["session_id"]
        api.delete_session(session_id)
        self.assertIsNone(api._current_session_id)

        # The next prompt must still work -- it starts a fresh session rather
        # than writing into the one that was just deleted.
        result = api.send_prompt("After delete")
        self.assertNotEqual(result["session_id"], session_id)
        self.assertEqual(len(api.get_sessions()), 1)

    def test_deleting_another_session_leaves_the_open_one_alone(self):
        api = self.make_api()
        first = api.send_prompt("One")["session_id"]
        api.new_session()
        second = api.send_prompt("Two")["session_id"]

        api.delete_session(first)
        self.assertEqual(api._current_session_id, second)
        self.assertEqual(len(api.get_sessions()), 1)

    def test_unknown_session_reports_not_deleted(self):
        self.assertFalse(self.make_api().delete_session("nope")["deleted"])


class TestRetry(AppTestCase):
    def test_retry_replaces_the_failed_exchange(self):
        api = self.make_api()
        first = api.send_prompt("Explain atomic writes")
        self.answer_all(
            status="error",
            blocks=[{"type": "box", "content": "The LLM timed out.", "style": "error"}],
        )
        api.poll_response()

        session_id = first["session_id"]
        self.assertEqual(len(api.load_session(session_id)["messages"]), 2)

        again = api.retry(first["request_id"])
        self.assertIsNotNone(again)
        self.assertNotEqual(again["request_id"], first["request_id"])
        self.assertEqual(again["session_id"], session_id)

        # The failed question and its error are both gone; only the resent
        # question is left, so the transcript collects no dead ends.
        messages = api.load_session(session_id)["messages"]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["text"], "Explain atomic writes")
        self.assertEqual(messages[0]["request_id"], again["request_id"])

    def test_retry_sends_the_same_prompt_to_the_queue(self):
        api = self.make_api()
        first = api.send_prompt("Same words please")
        self.answer_all(status="error")
        api.poll_response()

        again = api.retry(first["request_id"])
        path = os.path.join(self.requests_dir, again["request_id"] + ".json")
        with open(path, encoding="utf-8") as handle:
            request = json.load(handle)
        self.assertEqual(request["prompt"], "Same words please")
        self.assertEqual(request["session_id"], first["session_id"])

    def test_retry_of_an_unknown_request_is_a_no_op(self):
        api = self.make_api()
        api.send_prompt("Hello")
        self.assertIsNone(api.retry("no-such-request"))

    def test_retry_without_an_open_session_is_a_no_op(self):
        self.assertIsNone(self.make_api().retry("anything"))

    def test_late_answer_to_a_retried_request_is_ignored(self):
        # The original request may still be sitting in the server processing
        # folder. Its answer must not be stitched onto the retried turn.
        api = self.make_api()
        first = api.send_prompt("Hello")
        self.answer_all(status="error")
        api.poll_response()
        again = api.retry(first["request_id"])

        stale = {
            "request_id": first["request_id"],
            "client_id": "client-AAA",
            "session_id": first["session_id"],
            "status": "ok",
            "blocks": [{"type": "text", "content": "Late answer"}],
            "created_at": stamp(),
        }
        with open(
            os.path.join(self.responses_dir, "late.json"), "w", encoding="utf-8"
        ) as handle:
            json.dump(stale, handle)

        self.assertEqual(api.poll_response(), [])
        messages = api.load_session(first["session_id"])["messages"]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["request_id"], again["request_id"])


class TestEditPrompt(AppTestCase):
    """Rewriting an earlier question and asking it again from that point."""

    def _three_turns(self, api):
        """Three answered exchanges. Returns the three request ids."""
        ids = []
        for n in (1, 2, 3):
            sent = api.send_prompt(f"question {n}")
            ids.append(sent["request_id"])
            self.answer_all()
            api.poll_response()
        return ids

    def test_everything_after_the_edited_turn_leaves_the_transcript(self):
        api = self.make_api()
        ids = self._three_turns(api)
        session_id = api._current_session_id
        self.assertEqual(len(api.load_session(session_id)["messages"]), 6)

        sent = api.edit_prompt(ids[1], "question two, reworded")
        self.assertIsNotNone(sent)

        # The first exchange, then the reworded question. The old wording, the
        # answer it drew, and the whole third exchange that followed are gone
        # -- they were replies to a question nobody is asking any more.
        messages = api.load_session(session_id)["messages"]
        self.assertEqual(
            [m.get("text") for m in messages if m["role"] == "user"],
            ["question 1", "question two, reworded"],
        )
        self.assertEqual(len(messages), 3)

    def test_the_edit_is_queued_as_a_new_request(self):
        api = self.make_api()
        ids = self._three_turns(api)
        sent = api.edit_prompt(ids[0], "asked differently")

        self.assertNotIn(sent["request_id"], ids)
        path = os.path.join(self.requests_dir, sent["request_id"] + ".json")
        with open(path, encoding="utf-8") as handle:
            request = json.load(handle)
        self.assertEqual(request["prompt"], "asked differently")
        self.assertEqual(request["session_id"], api._current_session_id)

    def test_the_request_names_the_turn_it_replaces(self):
        # This field is the whole mechanism: it is how the server knows to
        # unwind context window 2 to the same point the transcript unwound to.
        api = self.make_api()
        ids = self._three_turns(api)
        sent = api.edit_prompt(ids[1], "reworded")

        path = os.path.join(self.requests_dir, sent["request_id"] + ".json")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["edit_of"], ids[1])

    def test_an_ordinary_turn_names_nothing(self):
        api = self.make_api()
        sent = api.send_prompt("just asking")
        path = os.path.join(self.requests_dir, sent["request_id"] + ".json")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["edit_of"], "")

    def test_a_retry_names_the_turn_it_replaces_too(self):
        # A failed call leaves the user turn in the server's context on
        # purpose. Resending without naming it would show the model the same
        # question twice in a row.
        api = self.make_api()
        first = api.send_prompt("try me")
        self.answer_all(status="error")
        api.poll_response()

        again = api.retry(first["request_id"])
        path = os.path.join(self.requests_dir, again["request_id"] + ".json")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["edit_of"], first["request_id"])

    def test_the_edit_survives_a_restart(self):
        api = self.make_api()
        ids = self._three_turns(api)
        api.edit_prompt(ids[1], "reworded")
        session_id = api._current_session_id

        fresh = self.make_api()
        messages = fresh.load_session(session_id)["messages"]
        self.assertEqual(
            [m.get("text") for m in messages if m["role"] == "user"],
            ["question 1", "reworded"],
        )

    def test_editing_the_first_question_retitles_the_chat(self):
        # The title was cut from the wording that has just been replaced, so
        # leaving it would name the chat after a question it no longer holds.
        api = self.make_api()
        ids = self._three_turns(api)
        sent = api.edit_prompt(ids[0], "a completely different subject")

        self.assertEqual(sent["title"], "a completely different subject")
        self.assertEqual(
            api.get_sessions()[0]["title"], "a completely different subject"
        )

    def test_editing_a_later_question_leaves_the_title_alone(self):
        api = self.make_api()
        ids = self._three_turns(api)
        before = api.get_sessions()[0]["title"]
        api.edit_prompt(ids[2], "something else entirely")
        self.assertEqual(api.get_sessions()[0]["title"], before)

    def test_an_empty_edit_is_a_no_op(self):
        api = self.make_api()
        ids = self._three_turns(api)
        session_id = api._current_session_id

        self.assertIsNone(api.edit_prompt(ids[1], "   "))
        # Nothing thrown away on the way to refusing it.
        self.assertEqual(len(api.load_session(session_id)["messages"]), 6)

    def test_editing_an_unknown_request_is_a_no_op(self):
        api = self.make_api()
        self._three_turns(api)
        session_id = api._current_session_id

        self.assertIsNone(api.edit_prompt("no-such-request", "hello"))
        self.assertEqual(len(api.load_session(session_id)["messages"]), 6)

    def test_editing_without_an_open_session_is_a_no_op(self):
        self.assertIsNone(self.make_api().edit_prompt("anything", "hello"))

    def test_a_bot_turn_cannot_be_edited(self):
        # Both messages of an exchange carry the same request_id, so the
        # lookup has to match on role too -- editing the model's own words is
        # not a thing this feature does.
        api = self.make_api()
        first = api.send_prompt("hello")
        self.answer_all()
        api.poll_response()

        messages = api.load_session(api._current_session_id)["messages"]
        self.assertEqual(messages[1]["role"], "bot")
        self.assertEqual(messages[1]["request_id"], first["request_id"])

        sent = api.edit_prompt(first["request_id"], "hello again")
        after = api.load_session(api._current_session_id)["messages"]
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0]["role"], "user")
        self.assertEqual(after[0]["request_id"], sent["request_id"])

    def test_the_edit_keeps_the_original_model_and_mode_by_default(self):
        api = self.make_api()
        first = api.send_prompt("hello", model="gemini-x", mode="Code")
        self.answer_all()
        api.poll_response()

        sent = api.edit_prompt(first["request_id"], "hello again")
        path = os.path.join(self.requests_dir, sent["request_id"] + ".json")
        with open(path, encoding="utf-8") as handle:
            request = json.load(handle)
        self.assertEqual(request["model"], "gemini-x")
        self.assertEqual(request["mode"], "Code")

    def test_the_pickers_win_when_they_say_something(self):
        api = self.make_api()
        first = api.send_prompt("hello", model="gemini-x", mode="Code")
        self.answer_all()
        api.poll_response()

        sent = api.edit_prompt(
            first["request_id"], "again", model="gemini-y", mode="Hebrew"
        )
        path = os.path.join(self.requests_dir, sent["request_id"] + ".json")
        with open(path, encoding="utf-8") as handle:
            request = json.load(handle)
        self.assertEqual(request["model"], "gemini-y")
        self.assertEqual(request["mode"], "Hebrew")

    def test_a_queue_failure_leaves_the_conversation_intact(self):
        # The tail is only worth throwing away if the new question actually
        # went out. If the queue refuses the write, nothing was asked, so
        # nothing should have been lost.
        api = self.make_api()
        ids = self._three_turns(api)
        session_id = api._current_session_id
        before = list(api.load_session(session_id)["messages"])

        shutil.rmtree(self.requests_dir)
        self.assertIsNone(api.edit_prompt(ids[1], "reworded"))

        after = api.load_session(session_id)["messages"]
        self.assertEqual(after, before)

    def test_a_late_answer_to_an_edited_turn_is_discarded(self):
        # The original may still be sitting in the server's processing folder.
        # Its answer must not be stitched onto the conversation that replaced
        # it.
        api = self.make_api()
        first = api.send_prompt("original wording")
        self.answer_all()
        api.poll_response()

        sent = api.edit_prompt(first["request_id"], "new wording")
        session_id = sent["session_id"]

        stale = {
            "request_id": first["request_id"],
            "client_id": "client-AAA",
            "session_id": session_id,
            "status": "ok",
            "blocks": [{"type": "text", "content": "answer to the old wording"}],
            "usage": {},
            "created_at": stamp(),
        }
        out = os.path.join(self.responses_dir, first["request_id"] + ".json")
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(stale, handle)

        self.assertEqual(api.poll_response(), [])
        texts = [
            plain_text(m.get("blocks", []))
            for m in api.load_session(session_id)["messages"]
            if m["role"] == "bot"
        ]
        self.assertNotIn("answer to the old wording", texts)
        self.assertFalse(os.listdir(self.responses_dir))


class TestCancel(AppTestCase):
    def test_cancel_records_a_stopped_turn(self):
        api = self.make_api()
        sent = api.send_prompt("Explain atomic writes")

        result = api.cancel(sent["request_id"])
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["session_id"], sent["session_id"])

        messages = api.load_session(sent["session_id"])["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]["status"], "cancelled")
        self.assertEqual(messages[1]["request_id"], sent["request_id"])

    def test_cancel_drops_the_pending_entry(self):
        api = self.make_api()
        sent = api.send_prompt("Hello")
        self.assertEqual(api.get_status()["pending"], 1)

        api.cancel(sent["request_id"])
        self.assertEqual(api.get_status()["pending"], 0)

    def test_late_answer_to_a_cancelled_request_is_discarded(self):
        # The server has no idea the request was cancelled and keeps working
        # it -- its eventual answer must not reappear after the "Stopped."
        # marker, or the cancel would look like it did nothing.
        api = self.make_api()
        sent = api.send_prompt("Hello")
        api.cancel(sent["request_id"])
        self.answer_all(status="ok", blocks=[{"type": "text", "content": "Late"}])

        self.assertEqual(api.poll_response(), [])
        self.assertFalse(
            os.listdir(self.responses_dir), "late response should be discarded"
        )
        messages = api.load_session(sent["session_id"])["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]["status"], "cancelled")

    def test_cancelling_twice_is_a_no_op_the_second_time(self):
        api = self.make_api()
        sent = api.send_prompt("Hello")
        first = api.cancel(sent["request_id"])
        second = api.cancel(sent["request_id"])
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        messages = api.load_session(sent["session_id"])["messages"]
        self.assertEqual(len(messages), 2)  # not three

    def test_cancel_of_an_unknown_request_is_a_no_op(self):
        api = self.make_api()
        api.send_prompt("Hello")
        self.assertIsNone(api.cancel("no-such-request"))

    def test_a_cancelled_turn_can_be_retried(self):
        api = self.make_api()
        sent = api.send_prompt("Explain atomic writes")
        api.cancel(sent["request_id"])

        again = api.retry(sent["request_id"])
        self.assertIsNotNone(again)
        messages = api.load_session(sent["session_id"])["messages"]
        self.assertEqual(len(messages), 1)  # the cancelled exchange is gone
        self.assertEqual(messages[0]["text"], "Explain atomic writes")
        self.assertEqual(messages[0]["request_id"], again["request_id"])


class TestExpiry(AppTestCase):
    def test_pending_request_expires_into_an_error(self):
        api = self.make_api(request_timeout=0.05)
        result = api.send_prompt("Nobody is listening")
        time.sleep(0.1)

        responses = api.poll_response()
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["status"], "error")
        self.assertEqual(responses[0]["request_id"], result["request_id"])
        self.assertEqual(responses[0]["blocks"][0]["style"], "error")
        self.assertEqual(api.get_status()["pending"], 0)

    def test_expiry_is_recorded_in_the_transcript(self):
        api = self.make_api(request_timeout=0.05)
        result = api.send_prompt("Nobody is listening")
        time.sleep(0.1)
        api.poll_response()

        messages = api.load_session(result["session_id"])["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]["status"], "error")
        # It carries the request_id, so the UI can offer a retry on it.
        self.assertEqual(messages[1]["request_id"], result["request_id"])

    def test_expiry_fires_only_once(self):
        api = self.make_api(request_timeout=0.05)
        api.send_prompt("Nobody is listening")
        time.sleep(0.1)
        self.assertEqual(len(api.poll_response()), 1)
        self.assertEqual(len(api.poll_response()), 0)

    def test_a_request_inside_the_timeout_is_left_alone(self):
        api = self.make_api(request_timeout=60.0)
        api.send_prompt("Still working on it")
        self.assertEqual(api.poll_response(), [])
        self.assertEqual(api.get_status()["pending"], 1)

    def test_an_expired_turn_can_be_retried(self):
        api = self.make_api(request_timeout=0.05)
        result = api.send_prompt("Try me again")
        time.sleep(0.1)
        api.poll_response()

        again = api.retry(result["request_id"])
        self.assertIsNotNone(again)
        self.assertEqual(len(api.load_session(result["session_id"])["messages"]), 1)


class TestLateAnswers(AppTestCase):
    def test_answer_that_arrived_while_the_app_was_closed_is_collected(self):
        # Close the app mid-request, server finishes anyway. On the next launch
        # the transcript would otherwise show a question with nothing under it.
        api = self.make_api()
        sent = api.send_prompt("Still thinking?")
        self.answer_all()

        reopened = self.make_api()
        responses = reopened.poll_response()

        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["request_id"], sent["request_id"])
        messages = reopened.load_session(sent["session_id"])["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]["role"], "bot")

    def test_a_superseded_response_is_not_left_on_disk(self):
        api = self.make_api()
        first = api.send_prompt("Hello")
        self.answer_all(status="error")
        api.poll_response()
        api.retry(first["request_id"])

        path = os.path.join(self.responses_dir, "late.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "request_id": first["request_id"],
                    "client_id": "client-AAA",
                    "session_id": first["session_id"],
                    "status": "ok",
                    "blocks": [{"type": "text", "content": "Late"}],
                    "created_at": stamp(),
                },
                handle,
            )

        self.assertEqual(api.poll_response(), [])
        # Nobody else will ever read it, so it must not accumulate.
        self.assertFalse(os.path.exists(path))

    def test_a_foreign_response_is_still_never_touched(self):
        api = self.make_api()
        path = os.path.join(self.responses_dir, "foreign.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "request_id": "someone-elses",
                    "client_id": "client-BBB",
                    "session_id": "theirs",
                    "status": "ok",
                    "blocks": [{"type": "text", "content": "Not ours"}],
                    "created_at": stamp(),
                },
                handle,
            )

        self.assertEqual(api.poll_response(), [])
        self.assertTrue(os.path.exists(path))


class TestSidebarData(AppTestCase):
    def test_sessions_are_sorted_most_recent_first(self):
        api = self.make_api()
        first = api.send_prompt("Older")["session_id"]
        api.new_session()
        second = api.send_prompt("Newer")["session_id"]

        # Stored timestamps have second resolution, so set the order explicitly
        # rather than depending on how fast the test machine is.
        api._sessions[first]["updated_at"] = "2024-01-01T00:00:00Z"
        api._sessions[second]["updated_at"] = "2024-06-01T00:00:00Z"

        order = [s["session_id"] for s in api.get_sessions()]
        self.assertEqual(order, [second, first])

    def test_summary_carries_preview_and_count(self):
        api = self.make_api()
        session_id = api.send_prompt("What is a folder queue?")["session_id"]
        self.answer_all()
        api.poll_response()

        summary = api.get_sessions()[0]
        self.assertEqual(summary["session_id"], session_id)
        self.assertEqual(summary["message_count"], 2)
        self.assertEqual(summary["preview"], "You said: What is a folder queue?")

    def test_preview_is_truncated(self):
        api = self.make_api()
        api.send_prompt("y" * 400)
        self.assertLessEqual(len(api.get_sessions()[0]["preview"]), 90)

    def test_plain_text_flattens_blocks(self):
        blocks = [
            {"type": "heading", "content": "Title"},
            {"type": "text", "content": "Body"},
            {"type": "divider"},
        ]
        self.assertEqual(plain_text(blocks), "Title Body")

    def test_plain_text_sees_structured_blocks(self):
        # Lists and tables keep their text in `items` / `rows`, so they also
        # carry a flat `content` -- without it a reply that is all bullets has
        # an empty sidebar preview and cannot be searched for.
        blocks = [
            {"type": "list", "ordered": False, "content": "one two",
             "items": [{"content": "one"}, {"content": "two"}]},
            {"type": "table", "content": "Flag Meaning", "head": [], "rows": []},
        ]
        self.assertEqual(plain_text(blocks), "one two Flag Meaning")

    def test_usage_is_kept_for_the_context_meter(self):
        api = self.make_api()
        session_id = api.send_prompt("Hello")["session_id"]
        self.answer_all()
        api.poll_response()

        reply = api.load_session(session_id)["messages"][1]
        self.assertEqual(reply["usage"]["context_tokens"], 42)
        self.assertEqual(reply["usage"]["budget_tokens"], 8000)


if __name__ == "__main__":
    unittest.main()
