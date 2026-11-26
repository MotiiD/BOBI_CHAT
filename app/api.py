"""The js_api bridge exposed to the web UI.

Owns context window 1: the verbatim display transcript in history/. The server
owns context window 2 (what actually goes to the LLM); this class never sees
it. Everything here is called from JavaScript, so every method must return
JSON-serialisable data and must never raise into the bridge.
"""

import base64
import codecs
import functools
import inspect
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "contract")
)
from queue_io import atomic_write_json, list_json, read_json

import code_runner
import tools


def _locked(method):
    """Run a bridge method under the Api's lock.

    pywebview calls each js_api method on a thread of its own, and Code mode
    adds a worker thread (code_runner) changing the same transcripts. The
    signature is copied because pywebview builds the page's function from
    the parameter names it reads off the method.
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    wrapper.__signature__ = inspect.signature(method)
    return wrapper

# Attachments: text and code files only, sent with one message.
#
# The caps are about the queue and this process's memory, not the model: a
# request file is written and read whole, and the server trims what it hands
# the model to fit the context budget anyway (server/attachments.py).
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024       # one file
MAX_MESSAGE_BYTES = 20 * 1024 * 1024          # all the files of one message
MAX_ATTACHMENTS = 10                          # files per message
MAX_NAME_LENGTH = 120

# Files attached but not yet sent, across EVERY Api in this process. Web mode
# builds one Api per profile and anyone on the network can create profiles, so
# a per-Api cap alone bounds nothing. Unsent files are let go after a while.
MAX_STAGED_TOTAL_BYTES = 100 * 1024 * 1024
STAGED_TTL_SECONDS = 15 * 60

# Beside the transcripts: history/<...>/attachments/<request_id>.json holds the
# text of the files sent with that turn, so Retry and Edit can send them again.
# The transcript itself keeps only names and sizes -- load_session() hands the
# whole transcript to the page, and it must not carry megabytes of file text.
ATTACHMENTS_DIR = "attachments"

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

# The same for a Code turn, which may make many LLM calls before it answers.
DEFAULT_CODE_REQUEST_TIMEOUT = 900.0


def plain_text(blocks):
    """Flatten blocks for searching and for the sidebar preview."""
    return " ".join(b.get("content", b.get("text", "")) for b in blocks).strip()


def decode_text(raw):
    """The text inside an uploaded file, or None if it is not a text file.

    UTF-8 (with or without a BOM) and UTF-16 with a BOM -- what editors on
    Windows actually write. A NUL byte anywhere means binary: no text format
    the model could read contains one.
    """
    try:
        if raw.startswith(codecs.BOM_UTF8):
            text = raw[len(codecs.BOM_UTF8):].decode("utf-8")
        elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            text = raw.decode("utf-16")
        else:
            text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\x00" in text:
        return None
    return text.replace("\r\n", "\n")


def clean_name(name):
    """A file name fit to show and to send: no folders, no control characters."""
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable()).strip()
    return (name or "file.txt")[:MAX_NAME_LENGTH]


def format_size(size):
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} bytes"


# What a Code batch keeps on its message for the worker, and the page never
# needs: the calls' full arguments (whole files, for a write), every result
# in full, and the approval card with its fingerprint.
_BATCH_FIELDS = ("tool_calls", "tool_results", "pending_card", "batch_folder")


def _page_message(message):
    """A transcript message as the page gets it: a deep copy, without the
    Code batch's working fields."""
    copy = json.loads(json.dumps(message, ensure_ascii=False))
    for field in _BATCH_FIELDS:
        copy.pop(field, None)
    return copy


def _settle_running(message):
    """A command step still marked running in a batch that is over: it was
    stopped, and must not spin on the page for ever."""
    for block in message.get("blocks") or []:
        if block.get("running"):
            block.pop("running", None)
            block["ok"] = False
            block["content"] = (block.get("content") or "Running").replace("Running", "Stopped", 1)


class StagedFiles:
    """Files between "attach" and "send", for every Api in the process.

    Held as the validated BYTES, not decoded text: a Python str can take four
    bytes per character, so 10 MB of mostly-ASCII text with one emoji in it
    would sit in memory as 40 MB.
    """

    def __init__(self, clock=time.monotonic):
        self._lock = threading.Lock()
        self._files = {}   # id -> {"owner", "name", "size", "raw", "at"}
        self._clock = clock

    def _prune(self, now):
        for key in [k for k, f in self._files.items() if now - f["at"] > STAGED_TTL_SECONDS]:
            del self._files[key]

    def add(self, owner, name, raw):
        """(id, None) once held, or (None, reason) if it would not fit."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            mine = [f for f in self._files.values() if f["owner"] == owner]
            if len(mine) >= MAX_ATTACHMENTS:
                return None, f"Up to {MAX_ATTACHMENTS} files can go with one message."
            if sum(f["size"] for f in mine) + len(raw) > MAX_MESSAGE_BYTES:
                return None, (
                    f"The files of one message can total up to "
                    f"{format_size(MAX_MESSAGE_BYTES)}."
                )
            total = sum(f["size"] for f in self._files.values())
            if total + len(raw) > MAX_STAGED_TOTAL_BYTES:
                return None, "Too many files are waiting to be sent right now. Try again in a few minutes."
            key = str(uuid.uuid4())
            self._files[key] = {"owner": owner, "name": name, "size": len(raw),
                                "raw": raw, "at": now}
            return key, None

    def get(self, owner, keys):
        """The owner's files for these ids, in order. Unknown ids are skipped."""
        with self._lock:
            self._prune(self._clock())
            return [
                {"name": f["name"], "size": f["size"], "text": decode_text(f["raw"]) or ""}
                for f in (self._files.get(k) for k in keys)
                if f is not None and f["owner"] == owner
            ]

    def discard(self, owner, keys):
        removed = False
        with self._lock:
            for key in keys:
                f = self._files.get(key)
                if f is not None and f["owner"] == owner:
                    del self._files[key]
                    removed = True
        return removed


# One per process; see StagedFiles.
STAGED = StagedFiles()

# What a session is for. Chosen when it is created and never changed: a chat
# that turned into a coding session halfway would have a context window
# written for the wrong job.
KINDS = ("chat", "code")

# Folders Code mode has worked in, newest first, beside the transcripts. A
# dict with no client_id, so _load_all_sessions() never mistakes it for one.
RECENT_FOLDERS_FILE = "recent_folders.json"
MAX_RECENT_FOLDERS = 8


def clean_folder(path):
    """An existing absolute folder, normalised -- or None."""
    if not isinstance(path, str) or not path.strip():
        return None
    path = path.strip()
    if not os.path.isabs(path):
        return None
    path = os.path.normpath(path)
    return path if os.path.isdir(path) else None


def folder_name(path):
    return os.path.basename(path.rstrip("\\/")) or path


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
        code_mode=False,
        pick_folder=None,
        code_request_timeout=DEFAULT_CODE_REQUEST_TIMEOUT,
    ):
        self.requests_dir = requests_dir
        self.responses_dir = responses_dir
        self.client_id = client_id
        self.history_dir = history_dir
        self.status_path = status_path or os.path.join(
            os.path.dirname(requests_dir), "server.status.json"
        )
        self.request_timeout = request_timeout
        # A Code turn is many LLM calls and tool runs, not one: it gets far
        # longer before the app gives up on it.
        self.code_request_timeout = max(code_request_timeout, request_timeout)
        self._log = log or (lambda message: None)

        # Code mode works on folders of THIS machine, so only the desktop
        # window turns it on. Web mode leaves it off: anyone who can reach the
        # port would otherwise choose which folder on this PC the model gets.
        self._code_mode = code_mode is True
        # Opens the native folder dialog: (start_folder) -> path or None.
        self._pick_folder = pick_folder

        # request_id -> the monotonic time we sent it, so we can time out.
        self._pending = {}
        # request_id -> its own timeout, for the requests that are not chats.
        self._timeouts = {}

        # Whose files these are in the shared STAGED store. Not client_id: an
        # id that is never sent anywhere cannot be guessed by another profile.
        self._owner = str(uuid.uuid4())

        # Heartbeat tracking; see get_status().
        self._last_good_at = None    # monotonic time the server last looked alive
        self._seen_mtime = None      # the status file's mtime as of our last read
        self._current_session_id = None
        self._sessions = {}

        # Code mode runs the model's tool calls HERE, on the computer whose
        # folder they act on -- the server may be on another one (Task 23).
        self._lock = threading.RLock()
        self._updates = []           # changed messages for the next poll
        self._secret_env = ("LLM_API_KEY",)
        self._runner = code_runner.CodeRunner(self) if self._code_mode else None

        os.makedirs(history_dir, exist_ok=True)
        self._load_all_sessions()
        self._resume_tool_batches()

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

    def _kind(self, session):
        """A session's kind as this Api treats it. Without Code mode every
        session is a chat, whatever its file says."""
        if self._code_mode and session.get("kind") == "code":
            return "code"
        return "chat"

    def _summarise(self, session):
        messages = session["messages"]
        last = messages[-1] if messages else None
        preview = ""
        if last:
            preview = last.get("text") or plain_text(last.get("blocks", []))
        summary = {
            "session_id": session["session_id"],
            "title": session.get("title", "New Chat"),
            "created_at": session["created_at"],
            "updated_at": session.get("updated_at", session["created_at"]),
            "message_count": len(messages),
            "preview": preview[:90],
            "kind": self._kind(session),
        }
        if summary["kind"] == "code":
            summary["workspace"] = session.get("workspace", "")
        return summary

    @_locked
    def get_sessions(self):
        result = [self._summarise(s) for s in self._sessions.values()]
        result.sort(key=lambda s: s["updated_at"], reverse=True)
        return result

    def get_features(self):
        """What this window can do, so the page shows only what works."""
        return {"code_mode": self._code_mode}

    @_locked
    def new_session(self, kind="chat"):
        kind = kind if self._code_mode and kind in KINDS else "chat"
        session_id = str(uuid.uuid4())
        now = self._now()
        session = {
            "session_id": session_id,
            "client_id": self.client_id,
            "created_at": now,
            "updated_at": now,
            "title": "New Chat",
            "kind": kind,
            "messages": [],
        }
        if kind == "code":
            # Starts in the folder used last; the user can change it.
            recent = self._recent_folders()
            session["workspace"] = recent[0] if recent else ""
        self._sessions[session_id] = session
        self._current_session_id = session_id
        self._save_session(session_id)
        result = {"session_id": session_id, "title": "New Chat", "kind": kind}
        if kind == "code":
            result["workspace"] = session["workspace"]
        return result

    @_locked
    def load_session(self, session_id):
        session = self._sessions.get(session_id)
        if not session:
            return None
        self._current_session_id = session_id
        result = {
            "session_id": session["session_id"],
            "title": session.get("title", "New Chat"),
            # A copy: the bridge turns this into JSON after the lock is
            # released, while the Code worker may be changing the original.
            "messages": [_page_message(m) for m in session["messages"]],
            "kind": self._kind(session),
        }
        if result["kind"] == "code":
            result["workspace"] = session.get("workspace", "")
        return result

    # -- Code mode: the folder a session works in --

    def _recent_path(self):
        return os.path.join(self.history_dir, RECENT_FOLDERS_FILE)

    def _recent_folders(self):
        """Remembered folders that still exist, newest first."""
        data = read_json(self._recent_path())
        folders = data.get("folders") if isinstance(data, dict) else None
        return [p for p in (clean_folder(f) for f in folders or []) if p]

    def _remember_folder(self, path):
        key = os.path.normcase(path)
        folders = [path] + [
            f for f in self._recent_folders() if os.path.normcase(f) != key
        ]
        try:
            atomic_write_json(self._recent_path(), {"folders": folders[:MAX_RECENT_FOLDERS]})
        except OSError as exc:
            self._log(f"Could not save the recent folders: {exc}")

    @_locked
    def get_recent_folders(self):
        if not self._code_mode:
            return []
        return [{"path": p, "name": folder_name(p)} for p in self._recent_folders()]

    @_locked
    def set_workspace(self, path):
        """Point the open Code session at a folder. Returns {"workspace",
        "name"} or {"error": "..."}."""
        if not self._code_mode:
            return {"error": "Code mode is only available in the desktop app."}
        session = self._sessions.get(self._current_session_id)
        if not session or self._kind(session) != "code":
            return {"error": "Only a Code session works in a folder."}
        folder = clean_folder(path)
        if folder is None:
            return {"error": "That folder does not exist any more."}

        session["workspace"] = folder
        self._save_session(session["session_id"])
        self._remember_folder(folder)
        return {"workspace": folder, "name": folder_name(folder)}

    def choose_folder(self):
        """Ask for a folder with the system dialog, then use it. Returns what
        set_workspace() does, or None if the dialog was cancelled."""
        if not self._code_mode or self._pick_folder is None:
            return {"error": "Code mode is only available in the desktop app."}
        session = self._sessions.get(self._current_session_id)
        start = (session or {}).get("workspace") or ""
        try:
            chosen = self._pick_folder(start)
        except Exception as exc:
            self._log(f"The folder dialog failed: {exc}")
            return {"error": "The folder dialog could not be opened."}
        if not chosen:
            return None
        return self.set_workspace(chosen)

    @_locked
    def rename_session(self, session_id, title):
        session = self._sessions.get(session_id)
        if not session:
            return None
        title = (title or "").strip()[:80]
        session["title"] = title or "New Chat"
        self._save_session(session_id)
        return {"session_id": session_id, "title": session["title"]}

    @_locked
    def delete_session(self, session_id):
        if session_id not in self._sessions:
            return {"deleted": False}
        session = self._sessions.pop(session_id)
        try:
            os.remove(os.path.join(self.history_dir, f"{session_id}.json"))
        except OSError:
            pass
        self._drop_attachments(session["messages"])
        if self._current_session_id == session_id:
            self._current_session_id = None
        return {"deleted": True}

    # -- Attachments --

    def stage_attachment(self, name, data):
        """Hold one file for the next message.

        `data` is the file's bytes as base64 -- the only way to get bytes
        across both the js_api bridge and web mode's JSON. Returns
        {"id", "name", "size"} -- never the text, which the page already has --
        or {"error": "..."} in words the user can act on.
        """
        name = clean_name(name)
        if not isinstance(data, str):
            return {"error": f"{name} could not be read."}

        limit = format_size(MAX_ATTACHMENT_BYTES)
        # Checked before decoding: base64 is 4 characters per 3 bytes, so an
        # oversized file is refused without allocating it twice.
        if len(data) > (MAX_ATTACHMENT_BYTES + 2) // 3 * 4:
            return {"error": f"{name} is too large -- files can be up to {limit}."}
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            return {"error": f"{name} could not be read."}
        if len(raw) > MAX_ATTACHMENT_BYTES:
            return {"error": f"{name} is too large -- files can be up to {limit}."}

        text = decode_text(raw)
        if text is None:
            return {
                "error": f"{name} is not a text file. "
                "Only text and code files can be attached."
            }
        del text  # validated; the bytes are what is kept (see StagedFiles)

        attachment_id, refused = STAGED.add(self._owner, name, raw)
        if refused:
            return {"error": refused}
        return {"id": attachment_id, "name": name, "size": len(raw)}

    def unstage_attachment(self, attachment_id):
        return {"removed": STAGED.discard(self._owner, [attachment_id])}

    def _attachments_path(self, request_id):
        return os.path.join(self.history_dir, ATTACHMENTS_DIR, f"{request_id}.json")

    def _save_attachments(self, request_id, files):
        try:
            os.makedirs(os.path.join(self.history_dir, ATTACHMENTS_DIR), exist_ok=True)
            atomic_write_json(self._attachments_path(request_id), files)
        except OSError as exc:
            # The turn still goes out; only a later Retry or Edit would be
            # missing its files.
            self._log(f"Could not keep the attachments of {request_id[:8]}: {exc}")

    def _load_attachments(self, request_id):
        data = read_json(self._attachments_path(request_id))
        if not isinstance(data, list):
            return []
        return [
            f for f in data
            if isinstance(f, dict)
            and isinstance(f.get("name"), str)
            and isinstance(f.get("text"), str)
        ]

    def _drop_attachments(self, messages):
        for message in messages:
            if message.get("role") == "user" and message.get("attachments"):
                try:
                    os.remove(self._attachments_path(message["request_id"]))
                except (OSError, KeyError):
                    pass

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

    @_locked
    def send_prompt(self, text, model=None, mode=None, edit_of="", attachment_ids=None):
        """Queue one turn.

        `edit_of` names a turn this one replaces -- an edit of an earlier
        question, or a retry of one that failed. The server drops that turn and
        everything after it from context window 2 before adding this one. It is
        a request_id and never history: the app still gets no vote over what
        the model is shown, only over which of its own turns is being redone.

        `attachment_ids` are ids stage_attachment() handed out. Their files go
        with this turn only; an unknown id is skipped.
        """
        ids = [i for i in (attachment_ids or []) if isinstance(i, str)]
        files = STAGED.get(self._owner, ids)
        sent = self._queue_turn(text, model, mode, edit_of, files)
        if sent:
            STAGED.discard(self._owner, ids)
        return sent

    def _queue_turn(self, text, model, mode, edit_of, files):
        text = (text or "").strip()
        if not text:
            return None
        if self._current_session_id not in self._sessions:
            self.new_session()

        session_id = self._current_session_id
        session = self._sessions[session_id]
        kind = self._kind(session)
        workspace = session.get("workspace", "") if kind == "code" else ""
        if kind == "code" and not workspace:
            # A Code turn always has a folder; the page asks for one first.
            return None
        environment = None
        if kind == "code":
            # What the model is told: the folder's NAME, this computer's OS
            # and shell. The path itself never leaves this machine -- the
            # tools run here (code_runner), and the server has no use for it.
            try:
                environment = tools.environment(tools.open_workspace(workspace, self._secret_env))
            except tools.ToolError:
                return None

        request_id = str(uuid.uuid4())
        now = self._now()
        files = [
            {"name": f["name"], "size": f.get("size", len(f["text"])), "text": f["text"]}
            for f in files
        ]

        # Kept before the request goes out, so there is never a turn on the
        # wire whose files Retry could not find again.
        if files:
            self._save_attachments(request_id, files)

        request = {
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
            # This turn's files, like the prompt: content the user is
            # sending now, never anything from earlier in the chat.
            "attachments": files,
            # "chat" or "code" -- a name, resolved by the server.
            "agent": kind,
            "created_at": now,
        }
        if environment:
            request["environment"] = environment
        try:
            atomic_write_json(os.path.join(self.requests_dir, f"{request_id}.json"), request)
        except OSError as exc:
            # requests_dir vanished mid-session (network share dropped,
            # permissions changed, disk full) -- must never raise into the
            # JS bridge, or the UI is left stuck on "waiting for a reply".
            self._log(f"Could not write request {request_id[:8]} to queue: {exc}")
            if files:
                self._drop_attachments([{"role": "user", "request_id": request_id,
                                         "attachments": files}])
            return None
        self._pending[request_id] = time.monotonic()
        if kind == "code":
            self._timeouts[request_id] = self.code_request_timeout
            # A new question moves on from any batch still running or
            # waiting on a card: its results would answer a turn the server
            # has already let go of.
            for earlier in session["messages"]:
                if earlier.get("role") == "bot" and earlier.get("status") in (
                    "tool_calls", "needs_approval"
                ):
                    earlier["abandoned"] = True
                    for field in _BATCH_FIELDS:
                        earlier.pop(field, None)
                    _settle_running(earlier)
                    if self._runner is not None:
                        self._runner.stop_command(session_id, earlier["request_id"])

        message = {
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
        if files:
            message["attachments"] = [{"name": f["name"], "size": f["size"]} for f in files]
        if kind == "code":
            # The folder this turn was asked about: its tools run there even
            # if the chat is pointed somewhere else before they do.
            message["folder"] = workspace
        session["messages"].append(message)
        session["updated_at"] = now
        if sum(1 for m in session["messages"] if m["role"] == "user") == 1:
            session["title"] = text[:50] + ("..." if len(text) > 50 else "")
        self._save_session(session_id)

        return {
            "request_id": request_id,
            "session_id": session_id,
            "title": session["title"],
            "attachments": message.get("attachments", []),
        }

    @_locked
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
        # A Code turn's later replies (after an Allow / Deny) carry their own
        # request ids; Retry on one of them means the whole turn.
        request_id = self._turn_root(session, request_id)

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
        files = self._load_attachments(request_id) if original.get("attachments") else []

        session["messages"] = [
            m for m in session["messages"]
            if m.get("request_id") != request_id and m.get("turn_of") != request_id
        ]
        self._save_session(session["session_id"])
        sent = self._queue_turn(prompt, model, mode, request_id, files)
        if sent:
            # Kept again under the new turn's id by _queue_turn().
            self._drop_attachments([original])
        return sent

    @_locked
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

        sent = self._queue_turn(
            text, model, mode, request_id,
            # An edit rewords the question; the files asked about stay.
            self._load_attachments(request_id) if original.get("attachments") else [],
        )
        if sent is None:
            # The queue refused the write, so nothing was asked and nothing
            # should have been thrown away. Put the conversation back rather
            # than leaving the user with a transcript that lost its tail to a
            # message that was never sent.
            session["messages"] = kept + dropped
            session["title"] = title
            self._save_session(session["session_id"])
        else:
            self._drop_attachments(dropped)
        return sent

    @_locked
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
        session_id = self._session_for_request(request_id)
        session = self._sessions.get(session_id) if session_id else None
        if not session:
            self._pending.pop(request_id, None)
            self._timeouts.pop(request_id, None)
            return None

        running = self._find_bot(session, request_id)
        if (running is not None and running.get("status") == "tools_done"
                and running.get("resume_request_id") in self._pending):
            # The page has not yet seen that the results went out: what is
            # in flight now is the request carrying them. Stop that one.
            request_id = running["resume_request_id"]
            running = None
        self._pending.pop(request_id, None)
        self._timeouts.pop(request_id, None)

        # Stop during a Code batch: the tools are running HERE, so this is
        # where it stops -- a command that is running is ended too -- and no
        # results go back.
        if running is not None and running.get("status") in ("tool_calls", "needs_approval"):
            running["abandoned"] = True
            running["status"] = "cancelled"
            for field in _BATCH_FIELDS:
                running.pop(field, None)
            _settle_running(running)
            if self._runner is not None:
                self._runner.stop_command(session_id, request_id)
            running["blocks"].append({"type": "box", "content": "Stopped.", "style": "info"})
            session["updated_at"] = self._now()
            self._save_session(session_id)
            return {**_page_message(running), "session_id": session_id}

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
        root = self._turn_root(session, request_id)
        if root != request_id:
            message["turn_of"] = root
        session["messages"].append(message)
        session["updated_at"] = now
        self._save_session(session_id)
        return {**message, "session_id": session_id}

    # -- Code: running the model's tool calls (code_runner) --

    @_locked
    def approve(self, request_id, decision):
        """Answer the change a Code batch is waiting on.

        `request_id` is the reply whose card is open; `decision` is "allow"
        or "deny". The worker then runs exactly the call on the card
        (tools.run_approved) or tells the model it was denied, and carries
        on with the batch.

        Returns {"request_id", "session_id", "decision"} -- the reply whose
        tools are now running again -- or None if there is nothing to decide
        (already decided, moved on from, unknown, or no Code mode here).
        """
        if not self._code_mode or decision not in ("allow", "deny"):
            return None
        found = self._waiting_approval(request_id)
        if found is None:
            return None
        session, message, block = found

        block["decision"] = decision
        message["pending_card"]["decision"] = decision
        message["status"] = "tool_calls"
        session["updated_at"] = self._now()
        self._save_session(session["session_id"])
        self._runner.submit(session["session_id"], request_id)
        return {"request_id": request_id, "session_id": session["session_id"], "decision": decision}

    def _waiting_approval(self, request_id):
        """(session, message, block) for an undecided card in the reply
        `request_id`, or None."""
        for session in self._sessions.values():
            if self._kind(session) != "code":
                continue
            message = self._find_bot(session, request_id)
            if message is None:
                continue
            if (message.get("status") != "needs_approval" or message.get("abandoned")
                    or not isinstance(message.get("pending_card"), dict)):
                return None
            call_id = message["pending_card"].get("call_id")
            for block in reversed(message.get("blocks") or []):
                if (block.get("type") == "approval" and block.get("call_id") == call_id
                        and not block.get("decision")):
                    return session, message, block
            return None
        return None

    def _find_bot(self, session, request_id):
        for message in session["messages"]:
            if message.get("role") == "bot" and message.get("request_id") == request_id:
                return message
        return None

    def _user_turn(self, session, request_id):
        for message in session["messages"]:
            if message.get("role") == "user" and message.get("request_id") == request_id:
                return message
        return None

    def _moved_on_from(self, session, user_turn):
        """True if a later question has been asked after `user_turn`."""
        later = False
        for message in session["messages"]:
            if message is user_turn:
                later = True
            elif later and message.get("role") == "user":
                return True
        return False

    def _live_batch(self, session_id, request_id):
        """(session, message) for a batch the worker may carry on with:
        still in the transcript, not moved on from, tools to run. Called
        with the lock held."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        message = self._find_bot(session, request_id)
        if (message is None or message.get("abandoned")
                or message.get("status") != "tool_calls"
                or not isinstance(message.get("tool_calls"), list)
                or not isinstance(message.get("tool_results"), dict)):
            return None
        return session, message

    def _changed(self, session, message, pending):
        """Save a message the worker changed, and queue it for the page.

        `pending` is the request the page should show as in flight for this
        chat ("Working…"), or None when it is the user's turn.
        """
        session["updated_at"] = self._now()
        self._save_session(session["session_id"])
        self._updates.append({
            "update": True,
            "session_id": session["session_id"],
            "request_id": message["request_id"],
            "message": _page_message(message),
            "pending_request_id": pending,
        })

    def _send_tool_results(self, session, message):
        """Every call answered: send the results so the server can go on."""
        results = message["tool_results"]
        resume_id = str(uuid.uuid4())
        try:
            atomic_write_json(
                os.path.join(self.requests_dir, f"{resume_id}.json"),
                {
                    "request_id": resume_id,
                    "client_id": self.client_id,
                    "session_id": session["session_id"],
                    # No new words: this request carries what the tools said,
                    # and the server continues the turn it saved.
                    "prompt": "",
                    "model": "",
                    "mode": "",
                    "edit_of": "",
                    "attachments": [],
                    "agent": "code",
                    "resume_of": message["request_id"],
                    "tool_results": [
                        {"call_id": call["id"], **results[call["id"]]}
                        for call in message["tool_calls"]
                    ],
                    "created_at": self._now(),
                },
            )
        except OSError as exc:
            self._log(f"Could not send tool results {resume_id[:8]} to the queue: {exc}")
            self._fail_batch(session, message, "The results could not be sent to the server.")
            return
        for field in _BATCH_FIELDS:
            message.pop(field, None)
        message["status"] = "tools_done"
        message["resume_request_id"] = resume_id
        self._pending[resume_id] = time.monotonic()
        self._timeouts[resume_id] = self.code_request_timeout
        self._changed(session, message, pending=resume_id)

    def _fail_batch(self, session, message, text):
        message["abandoned"] = True
        message["status"] = "error"
        for field in _BATCH_FIELDS:
            message.pop(field, None)
        _settle_running(message)
        message["blocks"].append({"type": "box", "content": text, "style": "error"})
        self._changed(session, message, pending=None)

    @_locked
    def stop_command(self, request_id):
        """The Stop button on a running command: end that command now. Its
        output so far goes to the model and the batch carries on -- unlike
        the composer's Stop, which ends the whole turn. True if a command
        was running."""
        if self._runner is None:
            return False
        for session in self._sessions.values():
            message = self._find_bot(session, request_id)
            if message is not None:
                return self._runner.stop_command(session["session_id"], request_id)
        return False

    def _tool_batch_failed(self, session_id, request_id):
        """The worker hit a bug of its own: end the batch in words, so the
        chat is never left spinning on it."""
        with self._lock:
            found = self._live_batch(session_id, request_id)
            if found is not None:
                self._fail_batch(*found, "Something went wrong running the tools. Please try again.")

    def _resume_tool_batches(self):
        """Batches the app was running when it was closed carry on. One
        waiting on a card waits for the user again."""
        if self._runner is None:
            return
        for session in self._sessions.values():
            for message in session["messages"]:
                if (message.get("role") == "bot" and message.get("status") == "tool_calls"
                        and not message.get("abandoned")):
                    self._runner.submit(session["session_id"], message["request_id"])

    def _resumed_by(self, session, request_id):
        """The reply whose tool results went out as the request `request_id`."""
        for message in session["messages"]:
            if message.get("role") != "bot":
                continue
            if message.get("resume_request_id") == request_id:
                return message
            # Transcripts from before Task 23 kept the link on the card.
            for block in message.get("blocks") or []:
                if block.get("type") == "approval" and block.get("resume_request_id") == request_id:
                    return message
        return None

    def _turn_root(self, session, request_id):
        """The user turn a request belongs to: itself, or -- for a request
        that resumed a Code turn -- the question that turn started with."""
        asked = self._resumed_by(session, request_id)
        if asked is None:
            return request_id
        return asked.get("turn_of") or asked.get("request_id") or request_id

    def _record_reply(self, response):
        """Add a reply to its chat. Returns the message, or None."""
        session = self._sessions.get(response.get("session_id"))
        if not session:
            return None
        request_id = response.get("request_id", "")
        message = {
            "role": "bot",
            "blocks": list(response.get("blocks") or []),
            "status": response.get("status", "ok"),
            "usage": response.get("usage", {}),
            "request_id": request_id,
            "timestamp": response.get("created_at", self._now()),
        }
        root = self._turn_root(session, request_id)
        if root != request_id:
            message["turn_of"] = root
        if message["status"] == "tool_calls":
            calls = code_runner.clean_calls(response.get("tool_calls"))
            asked = self._user_turn(session, root)
            if calls is None or not self._code_mode or self._kind(session) != "code":
                message["status"] = "error"
                message["blocks"].append({
                    "type": "box", "style": "error",
                    "content": "The model asked for tools this window cannot run.",
                })
            elif asked is None or self._moved_on_from(session, asked):
                # An answer to a turn the user has since left -- typically one
                # that arrived after a restart, with a newer question already
                # sent. Running its tools now would act for a question nobody
                # is waiting on.
                message["status"] = "cancelled"
                message["abandoned"] = True
                message["blocks"].append({
                    "type": "box", "style": "info",
                    "content": "A newer message replaced this request; its tools were not run.",
                })
            else:
                message["tool_calls"] = calls
                message["tool_results"] = {}
                message["batch_folder"] = asked.get("folder") or session.get("workspace", "")
        session["messages"].append(message)
        session["updated_at"] = self._now()
        self._save_session(session["session_id"])
        return message

    @_locked
    def poll_response(self):
        """Collect replies addressed to us, plus any request that has timed out.

        Routing is decided by the client_id and request_id INSIDE the JSON.
        Files belonging to another app instance are left untouched on disk --
        deleting them would silently break the other instance.

        Also returns Code messages the tool worker changed since the last
        poll, as {"update": true, "session_id", "request_id", "message",
        "pending_request_id"}.
        """
        # The worker's updates first: each was queued before any reply read
        # below could exist (the results it sends go out in the same locked
        # step as its last update), so the page sees them in the true order.
        results = self._updates
        self._updates = []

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

            message = self._record_reply(response)
            self._pending.pop(request_id, None)
            self._timeouts.pop(request_id, None)
            self._discard(path)

            shown = {k: v for k, v in response.items() if k != "tool_calls"}
            if message is not None:
                shown["blocks"] = list(message["blocks"])
                shown["status"] = message["status"]
                if message["status"] == "tool_calls":
                    # The tools run here now; the chat stays busy meanwhile.
                    shown["pending_request_id"] = request_id
                    self._runner.submit(response["session_id"], request_id)
            results.append(shown)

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
            if now - sent_at > self._timeouts.get(request_id, self.request_timeout)
        ]

        results = []
        for request_id in expired:
            self._pending.pop(request_id, None)
            self._timeouts.pop(request_id, None)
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
            ) or self._resumed_by(session, request_id) is not None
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
            if self._resumed_by(session, request_id) is not None:
                return session["session_id"]
        return None
