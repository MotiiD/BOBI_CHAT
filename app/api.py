"""The js_api bridge exposed to the web UI.

Owns context window 1: the verbatim display transcript in history/. The server
owns context window 2 (what actually goes to the LLM); this class never sees
it. Everything here is called from JavaScript, so every method must return
JSON-serialisable data and must never raise into the bridge.
"""

import os
import sys
import time
import uuid
from datetime import datetime, timezone

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "contract")
)
from queue_io import atomic_write_json, list_json, read_json

# How recently the server must have looked alive for the app to call it online,
# and how long a previously-good server keeps that status once its heartbeat
# goes quiet. One number, used for both halves of the same question.
#
# The server stamps every 2s (HEARTBEAT_INTERVAL in server/main.py), so this is
# seven missed beats. Anything tighter turns a GC pause or a slow disk into a
# "server offline" flicker while a request is still perfectly in flight.
HEARTBEAT_GOOD_WITHIN = 15.0

# How long to wait for a response before telling the user it is not coming.
# Must exceed the server's own read timeout plus its retries, or we would give
# up on a request that is still legitimately in flight.
DEFAULT_REQUEST_TIMEOUT = 180.0


def plain_text(blocks):
    """Flatten blocks for searching and for the sidebar preview."""
    return " ".join(b.get("content", b.get("text", "")) for b in blocks).strip()


class Api:
    def __init__(
        self,
        requests_dir,
        responses_dir,
        client_id,
        history_dir,
        status_path=None,
        request_timeout=DEFAULT_REQUEST_TIMEOUT,
        log=None,
    ):
        self.requests_dir = requests_dir
        self.responses_dir = responses_dir
        self.client_id = client_id
        self.history_dir = history_dir
        self.status_path = status_path or os.path.join(
            os.path.dirname(requests_dir), "server.status.json"
        )
        self.request_timeout = request_timeout
        self._log = log or (lambda message: None)

        # request_id -> the monotonic time we sent it, so we can time out.
        self._pending = {}

        # Heartbeat tracking; see get_status().
        self._last_good_at = None    # monotonic time the server last looked alive
        self._seen_mtime = None      # the status file's mtime as of our last read
        self._current_session_id = None
        self._sessions = {}
        os.makedirs(history_dir, exist_ok=True)
        self._load_all_sessions()

    # -- Persistence --

    def _load_all_sessions(self):
        for fname in list_json(self.history_dir):
            data = read_json(os.path.join(self.history_dir, fname))
            if data and data.get("client_id") == self.client_id:
                self._sessions[data["session_id"]] = data

    def _save_session(self, session_id):
        data = self._sessions.get(session_id)
        if not data:
            return
        try:
            atomic_write_json(os.path.join(self.history_dir, f"{session_id}.json"), data)
        except OSError as exc:
            self._log(f"Could not write history for session {session_id[:8]}: {exc}")

    def _now(self):
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # -- Sessions --

    def _summarise(self, session):
        messages = session["messages"]
        last = messages[-1] if messages else None
        preview = ""
        if last:
            preview = last.get("text") or plain_text(last.get("blocks", []))
        return {
            "session_id": session["session_id"],
            "title": session.get("title", "New Chat"),
            "created_at": session["created_at"],
            "updated_at": session.get("updated_at", session["created_at"]),
            "message_count": len(messages),
            "preview": preview[:90],
        }

    def get_sessions(self):
        result = [self._summarise(s) for s in self._sessions.values()]
        result.sort(key=lambda s: s["updated_at"], reverse=True)
        return result

    def new_session(self):
        session_id = str(uuid.uuid4())
        now = self._now()
        self._sessions[session_id] = {
            "session_id": session_id,
            "client_id": self.client_id,
            "created_at": now,
            "updated_at": now,
            "title": "New Chat",
            "messages": [],
        }
        self._current_session_id = session_id
        self._save_session(session_id)
        return {"session_id": session_id, "title": "New Chat"}

    def load_session(self, session_id):
        session = self._sessions.get(session_id)
        if not session:
            return None
        self._current_session_id = session_id
        return {
            "session_id": session["session_id"],
            "title": session.get("title", "New Chat"),
            "messages": session["messages"],
        }

    def rename_session(self, session_id, title):
        session = self._sessions.get(session_id)
        if not session:
            return None
        title = (title or "").strip()[:80]
        session["title"] = title or "New Chat"
        self._save_session(session_id)
        return {"session_id": session_id, "title": session["title"]}

    def delete_session(self, session_id):
        if session_id not in self._sessions:
            return {"deleted": False}
        del self._sessions[session_id]
        try:
            os.remove(os.path.join(self.history_dir, f"{session_id}.json"))
        except OSError:
            pass
        if self._current_session_id == session_id:
            self._current_session_id = None
        return {"deleted": True}

    # -- Server status --

    def get_status(self):
        """Whether the server is running, from the heartbeat it stamps.

        Without this the app looks identical whether the server is down or the
        model is just slow -- the user waits forever with no way to tell.

        Online is deliberately *sticky*. A single late heartbeat is not
        evidence of anything: the server stamps every two seconds, and a
        momentary stall (a long LLM call, a slow disk, the OS descheduling it)
        used to drop the dot to red mid-conversation and then put it back. So
        the server counts as online if it looked alive at any point in the
        last HEARTBEAT_GOOD_WITHIN seconds, and it goes offline only when it
        says so itself, or when that window has passed with the status file
        sitting untouched.
        """
        data = read_json(self.status_path)
        if not data:
            # Never ran, or the queue folder went away. No file is the one
            # case with no ambiguity at all, so no grace period applies.
            self._last_good_at = None
            self._seen_mtime = None
            return self._offline_status()

        # An explicit "I am going away" from the server beats any grace period
        # we would otherwise extend it.
        if data.get("status", "online") != "online":
            self._last_good_at = None
            return self._offline_status(data)

        try:
            stamped = datetime.strptime(
                data.get("updated_at", ""), "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - stamped).total_seconds()
        except ValueError:
            # A stamp we cannot read is not a stamp. Fall through to the mtime,
            # which does not depend on the two machines agreeing about time.
            age = float("inf")

        # Size as well as mtime: two heartbeats written inside the same clock
        # tick can carry the identical timestamp, and on Windows that tick is
        # tens of milliseconds wide.
        try:
            stat = os.stat(self.status_path)
            mtime = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            mtime = None

        # A file that changed since we last looked is a live server whatever
        # its own timestamp claims -- clocks drift, and a client on another
        # machine can read a heartbeat as "stale" the moment it is written.
        # The first sighting cannot count: the leftover file of a server that
        # died an hour ago is also "new to us".
        touched = self._seen_mtime is not None and mtime != self._seen_mtime
        self._seen_mtime = mtime

        now = time.monotonic()
        if age <= HEARTBEAT_GOOD_WITHIN or touched:
            self._last_good_at = now
            online = True
        else:
            online = (
                self._last_good_at is not None
                and now - self._last_good_at <= HEARTBEAT_GOOD_WITHIN
            )

        return {
            "online": online,
            "llm": data.get("llm", "unknown"),
            "pending": len(self._pending),
            # The model and mode lists live in the server's config; the app
            # only mirrors what the heartbeat advertises, so the pickers can
            # never offer something the server would reject.
            "models": data.get("models") or [],
            "default_model": data.get("default_model", ""),
            "modes": data.get("modes") or [],
        }

    def _offline_status(self, data=None):
        """The shape get_status() returns when nothing is answering.

        Still carries whatever the last heartbeat advertised: the model and
        mode pickers should keep their options while the server is away rather
        than emptying out and losing the user's selection.
        """
        data = data or {}
        return {
            "online": False,
            "llm": data.get("llm", "unknown"),
            "pending": len(self._pending),
            "models": data.get("models") or [],
            "default_model": data.get("default_model", ""),
            "modes": data.get("modes") or [],
        }

    # -- Queue --

    def send_prompt(self, text, model=None, mode=None, edit_of=""):
        """Queue one turn.

        `edit_of` names a turn this one replaces -- an edit of an earlier
        question, or a retry of one that failed. The server drops that turn and
        everything after it from context window 2 before adding this one. It is
        a request_id and never history: the app still gets no vote over what
        the model is shown, only over which of its own turns is being redone.
        """
        text = (text or "").strip()
        if not text:
            return None
        if self._current_session_id not in self._sessions:
            self.new_session()

        session_id = self._current_session_id
        request_id = str(uuid.uuid4())
        now = self._now()

        try:
            atomic_write_json(
                os.path.join(self.requests_dir, f"{request_id}.json"),
                {
                    "request_id": request_id,
                    "client_id": self.client_id,
                    "session_id": session_id,
                    "prompt": text,
                    # Names, not prompts: the server owns the mode's text and
                    # validates the name, so the app can never inject a system
                    # prompt of its own into context window 2.
                    "model": (model or "").strip(),
                    "mode": (mode or "").strip(),
                    # "" for an ordinary turn; the server treats a missing or
                    # empty value as "nothing to unwind".
                    "edit_of": (edit_of or "").strip(),
                    "created_at": now,
                },
            )
        except OSError as exc:
            # requests_dir vanished mid-session (network share dropped,
            # permissions changed, disk full) -- must never raise into the
            # JS bridge, or the UI is left stuck on "waiting for a reply".
            self._log(f"Could not write request {request_id[:8]} to queue: {exc}")
            return None
        self._pending[request_id] = time.monotonic()

        session = self._sessions[session_id]
        session["messages"].append(
            {
                "role": "user",
                "text": text,
                "request_id": request_id,
                "timestamp": now,
                # Kept on the turn so Retry resends under the same model and
                # mode the user originally chose, not whatever the pickers
                # happen to show now.
                "model": (model or "").strip(),
                "mode": (mode or "").strip(),
            }
        )
        session["updated_at"] = now
        if sum(1 for m in session["messages"] if m["role"] == "user") == 1:
            session["title"] = text[:50] + ("..." if len(text) > 50 else "")
        self._save_session(session_id)

        return {
            "request_id": request_id,
            "session_id": session_id,
            "title": session["title"],
        }

    def retry(self, request_id):
        """Resend the prompt behind a failed turn.

        The failed exchange is dropped from the transcript first, so a retry
        reads as one clean question and answer rather than a wall of errors.

        `edit_of` matters even though the wording is unchanged. A failed call
        leaves the user turn in the server's context window -- it is saved
        before the error is returned, on purpose, so the question is not lost
        -- and resending without it would append the same question a second
        time and show the model two identical turns in a row.
        """
        session = self._sessions.get(self._current_session_id)
        if not session:
            return None

        original = next(
            (
                m
                for m in session["messages"]
                if m["role"] == "user" and m.get("request_id") == request_id
            ),
            None,
        )
        if original is None:
            return None

        prompt = original["text"]
        model = original.get("model", "")
        mode = original.get("mode", "")

        session["messages"] = [
            m for m in session["messages"] if m.get("request_id") != request_id
        ]
        self._save_session(session["session_id"])
        return self.send_prompt(prompt, model, mode, edit_of=request_id)

    def edit_prompt(self, request_id, text, model=None, mode=None):
        """Reword an earlier question and ask it again from that point.

        Everything from the edited turn onwards leaves the transcript -- the
        old wording, its answer, and every exchange after it. That is not
        tidying: those turns were answers to a question that is no longer being
        asked, and a conversation that kept them would read as though the model
        had replied to something nobody said.

        The server unwinds context window 2 to the same point, keyed by
        `edit_of`. It is the same mechanism retry() uses.

        Returns the same shape as send_prompt(), or None if the turn cannot be
        edited -- an unknown request_id, a turn in another session, or an empty
        replacement. Callers must treat None as "nothing changed": the
        transcript is left exactly as it was.
        """
        text = (text or "").strip()
        if not text:
            return None

        session = self._sessions.get(self._current_session_id)
        if not session:
            return None

        index = next(
            (
                i
                for i, m in enumerate(session["messages"])
                if m["role"] == "user" and m.get("request_id") == request_id
            ),
            None,
        )
        if index is None:
            return None

        original = session["messages"][index]
        # The pickers win when they say something, so an edit can also switch
        # model or mode; the original turn's choices are the fallback rather
        # than whatever the server would default to.
        model = (model or "").strip() or original.get("model", "")
        mode = (mode or "").strip() or original.get("mode", "")

        # Truncate BEFORE sending: send_prompt() appends the new user turn to
        # this same list, and it has to land at the end of the shortened
        # transcript, not after the turns being replaced.
        kept, dropped = session["messages"][:index], session["messages"][index:]
        session["messages"] = kept

        # Editing the first question renames the chat, the way sending it the
        # first time did -- the title was cut from the wording just replaced.
        # send_prompt() does the retitling; clearing it here is what makes the
        # turn it is about to append look like the first one.
        title = session["title"]
        if not any(m["role"] == "user" for m in kept):
            session["title"] = "New Chat"

        sent = self.send_prompt(text, model, mode, edit_of=request_id)
        if sent is None:
            # The queue refused the write, so nothing was asked and nothing
            # should have been thrown away. Put the conversation back rather
            # than leaving the user with a transcript that lost its tail to a
            # message that was never sent.
            session["messages"] = kept + dropped
            session["title"] = title
            self._save_session(session["session_id"])
        return sent

    def cancel(self, request_id):
        """Stop waiting on a request.

        This does not stop the server from finishing it -- the server has no
        way to know a client gave up, and nothing here tells it to. It only
        stops *this app* from waiting: the pending entry is dropped, and a
        "cancelled" turn is recorded immediately so that when the server's
        answer eventually does show up in poll_response(), _is_unanswered()
        sees this request as already answered and discards it instead of
        surprising the user with a reply to something they stopped.
        """
        self._pending.pop(request_id, None)

        session_id = self._session_for_request(request_id)
        session = self._sessions.get(session_id) if session_id else None
        if not session:
            return None

        already = any(
            m["role"] == "bot" and m.get("request_id") == request_id
            for m in session["messages"]
        )
        if already:
            return None

        now = self._now()
        message = {
            "role": "bot",
            "blocks": [{"type": "box", "content": "Stopped.", "style": "info"}],
            "status": "cancelled",
            "usage": {},
            "request_id": request_id,
            "timestamp": now,
        }
        session["messages"].append(message)
        session["updated_at"] = now
        self._save_session(session_id)
        return {**message, "session_id": session_id}

    def _record_reply(self, response):
        session = self._sessions.get(response.get("session_id"))
        if not session:
            return
        session["messages"].append(
            {
                "role": "bot",
                "blocks": response.get("blocks", []),
                "status": response.get("status", "ok"),
                "usage": response.get("usage", {}),
                "request_id": response.get("request_id", ""),
                "timestamp": response.get("created_at", self._now()),
            }
        )
        session["updated_at"] = self._now()
        self._save_session(session["session_id"])

    def poll_response(self):
        """Collect replies addressed to us, plus any request that has timed out.

        Routing is decided by the client_id and request_id INSIDE the JSON.
        Files belonging to another app instance are left untouched on disk --
        deleting them would silently break the other instance.
        """
        results = []

        for fname in list_json(self.responses_dir):
            path = os.path.join(self.responses_dir, fname)
            response = read_json(path)
            if not response:
                continue
            if response.get("client_id") != self.client_id:
                continue

            request_id = response.get("request_id")
            if request_id not in self._pending:
                # Ours, but we are not waiting for it. Either it answers a turn
                # we already gave up on or retried, or it arrived while the app
                # was closed. Either way we are the only one who would ever
                # read it, so it does not get left on disk to accumulate.
                if not self._is_unanswered(request_id):
                    self._discard(path)
                    continue

            self._record_reply(response)
            results.append(response)
            self._pending.pop(request_id, None)
            self._discard(path)

        results.extend(self._expire_stale())
        return results

    def _expire_stale(self):
        """Give up on requests nothing is ever going to answer.

        Without this the UI spins forever if the server was never started or
        died mid-request -- the most likely failure on a fresh install.
        """
        now = time.monotonic()
        expired = [
            request_id
            for request_id, sent_at in self._pending.items()
            if now - sent_at > self.request_timeout
        ]

        results = []
        for request_id in expired:
            self._pending.pop(request_id, None)
            session_id = self._session_for_request(request_id)
            response = {
                "request_id": request_id,
                "client_id": self.client_id,
                "session_id": session_id,
                "status": "error",
                "blocks": [
                    {
                        "type": "box",
                        "content": "No answer came back. Check that the server is running.",
                        "style": "error",
                    }
                ],
                "usage": {},
                "created_at": self._now(),
            }
            if session_id:
                self._record_reply(response)
            results.append(response)
        return results

    def _discard(self, path):
        try:
            os.remove(path)
        except OSError:
            pass

    def _is_unanswered(self, request_id):
        """True if some turn asked this and never got a reply.

        Covers the case where the app was closed while the server was still
        thinking: on the next launch the answer is still sitting in the queue,
        and the transcript shows a question with nothing under it.
        """
        for session in self._sessions.values():
            asked = any(
                m["role"] == "user" and m.get("request_id") == request_id
                for m in session["messages"]
            )
            if not asked:
                continue
            answered = any(
                m["role"] == "bot" and m.get("request_id") == request_id
                for m in session["messages"]
            )
            return not answered
        return False

    def _session_for_request(self, request_id):
        for session in self._sessions.values():
            for message in session["messages"]:
                if message.get("request_id") == request_id:
                    return session["session_id"]
        return None
