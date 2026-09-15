"""Tests for context window 2: the Server <-> LLM context."""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

from context_store import ContextStore, estimate_tokens

HEBREW = "שלום עולם"
CYRILLIC = "Привет"
CJK = "你好"
ACCENTS = "café naïve"
EMOJI = "rocket \U0001f680"


class TestTokenEstimate(unittest.TestCase):
    def test_empty_is_zero(self):
        self.assertEqual(estimate_tokens(""), 0)

    def test_scales_with_length(self):
        self.assertLess(estimate_tokens("hi"), estimate_tokens("hi " * 100))

    def test_non_ascii_costs_more_per_char(self):
        # CJK/Hebrew/Cyrillic pack fewer chars per token -- must not be
        # under-counted, or we would overflow the real context window.
        self.assertGreater(estimate_tokens(CJK * 15), estimate_tokens("a" * 30))


class TestContextStore(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.context_dir = os.path.join(self.tmpdir, "context")

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _store(self, budget=8000, reserve=1024):
        return ContextStore(
            self.context_dir, "You are a helpful assistant.", budget, reserve
        )

    def _turn(self, store, session_id, prompt, answer):
        ctx = store.load(session_id)
        store.append(ctx, "user", prompt)
        store.compact(ctx)
        messages = store.to_llm_messages(ctx)
        store.append(ctx, "assistant", answer)
        store.save(ctx)
        return messages

    # -- The bug this replaced --

    def test_twenty_short_messages_do_not_compact(self):
        # Regression: message-count capping evicted at ~110 tokens, throwing
        # away 99.9% of the window. Twenty short turns must survive intact.
        store = self._store()
        for i in range(10):
            self._turn(store, "sess-1", "hi", "reply " + str(i))

        ctx = store.load("sess-1")
        self.assertEqual(ctx["dropped_count"], 0)
        self.assertEqual(len(ctx["messages"]), 20)

    def test_one_huge_message_does_compact(self):
        # The inverse: a single pasted log is one message but blows the
        # budget, and must be truncated rather than passed through.
        store = self._store(budget=500, reserve=100)
        messages = self._turn(store, "sess-1", "word " * 5000, "ok")

        total = sum(estimate_tokens(m["content"]) for m in messages)
        self.assertLess(total, 500)
        self.assertIn("truncated", messages[-1]["content"])

    # -- Budget --

    def test_context_stays_within_budget(self):
        store = self._store(budget=400, reserve=100)
        for i in range(60):
            self._turn(store, "sess-1", "question " + str(i) + " " * 20, "answer " * 5)
            self.assertLessEqual(store.count_tokens(store.load("sess-1")), 400)

    def test_reserve_is_honored(self):
        # Room must be left for the reply the model has yet to generate.
        big = self._store(budget=1000, reserve=900)
        small = self._store(budget=1000, reserve=100)
        for i in range(30):
            self._turn(big, "sess-big", "msg " * 10, "reply " * 5)
            self._turn(small, "sess-small", "msg " * 10, "reply " * 5)

        self.assertLess(
            len(big.load("sess-big")["messages"]),
            len(small.load("sess-small")["messages"]),
        )

    def test_never_starts_with_assistant_turn(self):
        # Most chat APIs reject a history opening on an assistant message.
        store = self._store(budget=300, reserve=50)
        for i in range(40):
            messages = self._turn(store, "sess-1", "msg " * 8, "reply " * 8)
            self.assertEqual(messages[0]["role"], "system")
            if len(messages) > 1:
                self.assertEqual(messages[1]["role"], "user")

    # -- Summarization --

    def test_evicted_turns_are_summarized_not_dropped(self):
        store = self._store(budget=400, reserve=100)
        for i in range(12):
            self._turn(store, "sess-1", "topic-" + str(i) + " " * 40, "reply " * 10)

        ctx = store.load("sess-1")
        self.assertGreater(ctx["dropped_count"], 0)
        self.assertTrue(ctx["summary"], "evicted turns must leave a summary")

        # The turn is gone from the messages but the model still knows it
        # happened -- that is the difference between summarizing and dropping.
        system = store.to_llm_messages(ctx)[0]["content"]
        self.assertIn("Earlier in this conversation", system)
        self.assertIn("topic-0", system)
        self.assertNotIn("topic-0", [m["content"] for m in ctx["messages"]])

    def test_saturated_summary_keeps_the_recent_topics(self):
        # Once the summary hits its own cap the oldest entries fall off the
        # front. Losing the distant past is correct; losing the recent past
        # would be a bug.
        store = self._store(budget=400, reserve=100)
        for i in range(40):
            self._turn(store, "sess-1", "topic-" + str(i) + " " * 40, "reply " * 10)

        ctx = store.load("sess-1")
        summary = ctx["summary"]
        self.assertTrue(summary.startswith("..."), "trimming must be visible")
        self.assertNotIn("topic-0", summary)
        self.assertIn("topic-30", summary)

    def test_summary_is_bounded(self):
        store = self._store(budget=400, reserve=100)
        for i in range(200):
            self._turn(store, "sess-1", "topic-" + str(i) + " " * 40, "reply " * 10)

        ctx = store.load("sess-1")
        self.assertLess(len(ctx["summary"]), 2000)
        self.assertLessEqual(store.count_tokens(ctx), 400)

    # -- Basics --

    def test_context_accumulates_across_turns(self):
        store = self._store()
        self._turn(store, "sess-1", "first", "answer one")
        messages = self._turn(store, "sess-1", "second", "answer two")
        contents = [m["content"] for m in messages]
        self.assertIn("first", contents)
        self.assertIn("answer one", contents)
        self.assertIn("second", contents)

    def test_sessions_have_independent_contexts(self):
        store = self._store()
        self._turn(store, "sess-A", "apples", "about apples")
        messages_b = self._turn(store, "sess-B", "bananas", "about bananas")
        contents = " ".join(m["content"] for m in messages_b)
        self.assertIn("bananas", contents)
        self.assertNotIn("apples", contents)

    def test_system_prompt_always_first(self):
        store = self._store()
        for i in range(5):
            messages = self._turn(store, "sess-1", "msg " + str(i), "reply " + str(i))
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("helpful assistant", messages[0]["content"])

    def test_context_persists_across_restart(self):
        store = self._store()
        self._turn(store, "sess-1", "remember this", "noted")
        contents = [m["content"] for m in self._store().load("sess-1")["messages"]]
        self.assertIn("remember this", contents)
        self.assertIn("noted", contents)

    def test_written_atomically_no_tmp_left(self):
        store = self._store()
        self._turn(store, "sess-1", "hello", "hi")
        self.assertEqual(
            [f for f in os.listdir(self.context_dir) if f.endswith(".tmp")], []
        )


class TestEditingATurn(unittest.TestCase):
    """Rewriting an earlier question unwinds everything downstream of it.

    The app calls this `edit_prompt`; the server reaches it through the
    request's `edit_of` field. What is being tested here is the store-level
    operation both of those end up in.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.store = ContextStore(
            os.path.join(self.tmpdir, "context"), "System.", 8000, 1024
        )

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _conversation(self):
        """Three exchanges, each tagged with the request that produced it."""
        ctx = self.store.load("sess-edit")
        for n in (1, 2, 3):
            self.store.append(ctx, "user", f"question {n}", f"req-{n}")
            self.store.append(ctx, "assistant", f"answer {n}", f"req-{n}")
        return ctx

    def test_a_tagged_turn_carries_its_request_id(self):
        ctx = self._conversation()
        self.assertEqual(ctx["messages"][0]["request_id"], "req-1")

    def test_an_untagged_turn_has_no_request_id_key(self):
        # Nothing may be tagged with a placeholder: truncate_from() matches on
        # equality, and a shared default would match every untagged message.
        ctx = self.store.load("sess-plain")
        self.store.append(ctx, "user", "hello")
        self.assertNotIn("request_id", ctx["messages"][0])

    def test_editing_drops_that_turn_and_everything_after(self):
        ctx = self._conversation()
        self.assertTrue(self.store.truncate_from(ctx, "req-2"))

        # The first exchange survives; the second, and the third that was said
        # after it, are gone.
        self.assertEqual(
            [m["content"] for m in ctx["messages"]], ["question 1", "answer 1"]
        )

    def test_editing_the_first_turn_empties_the_context(self):
        ctx = self._conversation()
        self.assertTrue(self.store.truncate_from(ctx, "req-1"))
        self.assertEqual(ctx["messages"], [])

    def test_the_replacement_lands_where_the_old_turn_was(self):
        ctx = self._conversation()
        self.store.truncate_from(ctx, "req-2")
        self.store.append(ctx, "user", "question 2, reworded", "req-9")

        self.assertEqual(
            [m["content"] for m in ctx["messages"]],
            ["question 1", "answer 1", "question 2, reworded"],
        )
        # And the model is not shown the wording that was replaced.
        sent = [m["content"] for m in self.store.to_llm_messages(ctx)]
        self.assertNotIn("question 2", sent)
        self.assertNotIn("answer 2", sent)

    def test_an_unknown_turn_changes_nothing(self):
        ctx = self._conversation()
        before = list(ctx["messages"])
        self.assertFalse(self.store.truncate_from(ctx, "req-does-not-exist"))
        self.assertEqual(ctx["messages"], before)

    def test_no_request_id_changes_nothing(self):
        # An ordinary turn sends "" here. It must not be read as "truncate
        # from the first untagged message", which would wipe the context on
        # every message of a conversation started before turns were tagged.
        ctx = self._conversation()
        before = list(ctx["messages"])
        self.assertFalse(self.store.truncate_from(ctx, ""))
        self.assertFalse(self.store.truncate_from(ctx, None))
        self.assertEqual(ctx["messages"], before)

    def test_a_turn_evicted_into_the_summary_is_not_found(self):
        # Compaction is allowed to have thrown the edited turn away already.
        # Nothing downstream of it is still in the window either, so there is
        # nothing to unwind and the edit must still go through.
        store = ContextStore(os.path.join(self.tmpdir, "tight"), "System.", 400, 50)
        ctx = store.load("sess-tight")
        store.append(ctx, "user", "the first question " * 80, "req-old")
        store.append(ctx, "user", "a later question", "req-new")

        self.assertFalse(
            any(m.get("request_id") == "req-old" for m in ctx["messages"])
        )
        self.assertFalse(store.truncate_from(ctx, "req-old"))

    def test_truncation_survives_a_restart(self):
        ctx = self._conversation()
        self.store.truncate_from(ctx, "req-3")
        self.store.save(ctx)

        reloaded = self.store.load("sess-edit")
        self.assertEqual(len(reloaded["messages"]), 4)


class TestTwoContextWindows(unittest.TestCase):
    """The whole point: the app transcript and the LLM context diverge."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def test_app_history_is_full_while_llm_context_is_bounded(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
        from api import Api

        requests_dir = os.path.join(self.tmpdir, "requests")
        responses_dir = os.path.join(self.tmpdir, "responses")
        history_dir = os.path.join(self.tmpdir, "history")
        context_dir = os.path.join(self.tmpdir, "context")
        os.makedirs(requests_dir)
        os.makedirs(responses_dir)

        api = Api(requests_dir, responses_dir, "client-AAA", history_dir)
        store = ContextStore(context_dir, "You are a helpful assistant.", 400, 100)
        session_id = api.new_session()["session_id"]

        for i in range(20):
            api.send_prompt("message number " + str(i) + " " * 40)
            for fname in os.listdir(requests_dir):
                if not fname.endswith(".json"):
                    continue
                path = os.path.join(requests_dir, fname)
                with open(path, encoding="utf-8") as f:
                    request = json.load(f)
                os.remove(path)

                ctx = store.load(request["session_id"])
                store.append(ctx, "user", request["prompt"])
                store.compact(ctx)
                answer = "reply " + str(i) + " " * 20
                store.append(ctx, "assistant", answer)
                store.save(ctx)

                out = os.path.join(responses_dir, request["request_id"] + ".json")
                with open(out, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "request_id": request["request_id"],
                            "client_id": request["client_id"],
                            "session_id": request["session_id"],
                            "status": "ok",
                            "blocks": [{"type": "text", "text": answer}],
                            "created_at": "2024-01-01T00:00:00Z",
                        },
                        f,
                    )
            api.poll_response()

        # Window 1 (app): every turn, verbatim, unbounded.
        history = api.load_session(session_id)
        self.assertEqual(len(history["messages"]), 40)
        self.assertIn("message number 0", history["messages"][0]["text"])

        # Window 2 (server): bounded by tokens, oldest turns summarized away.
        ctx = store.load(session_id)
        self.assertLessEqual(store.count_tokens(ctx), 400)
        self.assertGreater(ctx["dropped_count"], 0)
        self.assertTrue(ctx["summary"])


class TestEncoding(unittest.TestCase):
    """The machine locale is cp1255. Every read/write must be explicit UTF-8."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.context_dir = os.path.join(self.tmpdir, "context")

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def test_non_ascii_round_trips(self):
        store = ContextStore(self.context_dir, "You are helpful.", 8000, 1024)
        ctx = store.load("sess-utf8")
        for text in (HEBREW, CYRILLIC, CJK, ACCENTS, EMOJI):
            store.append(ctx, "user", text)
            store.append(ctx, "assistant", "ok " + text)
        store.save(ctx)

        reloaded = ContextStore(self.context_dir, "You are helpful.", 8000, 1024)
        ctx2 = reloaded.load("sess-utf8")
        texts = [m["content"] for m in ctx2["messages"]]
        for text in (HEBREW, CYRILLIC, CJK, ACCENTS, EMOJI):
            self.assertIn(text, texts)

    def test_file_on_disk_is_utf8_not_escaped(self):
        store = ContextStore(self.context_dir, "You are helpful.", 8000, 1024)
        ctx = store.load("sess-raw")
        store.append(ctx, "user", HEBREW)
        store.save(ctx)

        path = os.path.join(self.context_dir, "sess-raw.json")
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        self.assertIn(HEBREW, raw)


if __name__ == "__main__":
    unittest.main()
