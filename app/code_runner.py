"""Running a Code turn's tool calls, in the app (HANDOFF Task 23).

The LLM server may be on another computer, so it never runs tools: when the
model asks for some, the server answers `status: "tool_calls"` with the
calls, and this module runs them HERE, on the computer whose folder they
act on (app/tools.py), then sends the results back for the model to read.

One worker thread per Api does the running, so a 10-second search or a
5-minute build never blocks the window's own calls. For each call of a
batch, in order:

    read-only tool       tools.run()                      -> a `tool` step
    tool that changes    tools.preview(); an error card answers the model;
                         otherwise the batch PAUSES on an `approval` card
                         until Api.approve(), then tools.run_approved() --
                         which refuses anything but the call on the card --
                         or a denial the model is told about

When every call has a result, the results go to the server in one resume
request, and the server asks the model again.

The batch lives on the bot message itself (`tool_calls`, `tool_results`,
`pending_card`) and is saved with the transcript, so an app closed mid-batch
carries on when it opens again. A message the user moved on from -- a new
question, Stop, an edit, a deleted chat -- is `abandoned`, and the worker
leaves it alone.
"""

import os
import queue
import re
import threading
import time

import tools

TOOL_OUTPUT_SHOWN = 4_000      # characters of a tool's output kept on screen
MAX_CALLS = 20                 # in one batch; more is not a model being careful

DENIED = ("The user denied this. Do not try the same thing again; ask them, "
          "or take another approach.")

INTERRUPTED = ("The app was closed while this was running, so whether it finished "
               "is unknown. It was not run again. Check its effect before trying again.")


def hide_root(text, root):
    """`text` with the folder's full path replaced by its name.

    Tool results go to the LLM server, which may be on another computer and
    has no business knowing where the folder is. The tools already word
    their own messages that way; this also covers what a command prints.
    """
    text = str(text or "")
    root = str(root or "").rstrip("\\/")
    name = os.path.basename(root)
    if not name or not text:
        # A drive root ("C:\") or "/" says nothing worth hiding, and
        # replacing "C:" everywhere would corrupt the file contents the
        # model reads.
        return text
    flags = re.IGNORECASE if os.name == "nt" else 0
    for spelling in sorted({root, root.replace("\\", "/")}, key=len, reverse=True):
        # Whole path prefixes only: not "C:\proj" inside "C:\project2".
        pattern = re.escape(spelling) + r"(?![\w.\-])"
        text = re.sub(pattern, lambda _: name, text, flags=flags)
    return text


# -- Blocks (window 1 only: these never go to the server) --

def tool_block(name, summary, ok, output=""):
    """One step the model took: which tool, what it did, and what came back.
    `content` is the one-line summary, so a renderer that does not know this
    type still shows something sensible."""
    return {"type": "tool", "name": str(name or "tool"), "content": summary,
            "ok": bool(ok), "output": _both_ends(str(output or ""))}


def _both_ends(output):
    """Output cut to TOOL_OUTPUT_SHOWN keeping its start AND its end: a
    command's error is the last thing it prints."""
    if len(output) <= TOOL_OUTPUT_SHOWN:
        return output
    head = TOOL_OUTPUT_SHOWN // 4
    tail = TOOL_OUTPUT_SHOWN - head
    return (output[:head] + f"\n...[{len(output) - head - tail} characters not shown]...\n"
            + output[-tail:])


def approval_block(card, call_id):
    """A change waiting for the user's Allow or Deny. Only what the page
    shows: the card's fingerprint and call digest stay in `pending_card`."""
    block = {
        "type": "approval",
        "content": card["title"],
        "kind": card["kind"],
        "body": card["body"],
        "call_id": call_id,
    }
    if card.get("note"):
        block["note"] = card["note"]
    return block


def clean_calls(raw):
    """The calls of a `tool_calls` response, or None if they are not a
    usable list. Arguments stay as the model sent them (a dict, or None for
    bad JSON): tools.run() answers a bad one in words the model can use."""
    if not isinstance(raw, list) or not raw or len(raw) > MAX_CALLS:
        return None
    calls, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            return None
        call_id, name = item.get("id"), item.get("name")
        if not isinstance(call_id, str) or not call_id or call_id in seen:
            return None
        if not isinstance(name, str):
            return None
        arguments = item.get("arguments")
        calls.append({
            "id": call_id[:200],
            "name": name[:100],
            "arguments": arguments if isinstance(arguments, dict) else None,
        })
        seen.add(call_id)
    return calls


# -- The worker --

class CodeRunner:
    """Runs batches for one Api, one at a time, on its own thread.

    The Api's lock is held only while a message is read or changed, never
    while a tool runs.
    """

    def __init__(self, api):
        self._api = api
        self._jobs = queue.Queue()
        self._thread = None
        self._start_lock = threading.Lock()
        self._stops = {}           # (session_id, request_id) -> Event, while a command runs

    def submit(self, session_id, request_id):
        self._jobs.put((session_id, request_id))
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._work, name="bobi-code-tools", daemon=True
                )
                self._thread.start()

    def wait(self, timeout=30.0):
        """Until every submitted batch has stopped (finished or paused). For
        tests; the window never needs to wait."""
        deadline = time.monotonic() + timeout
        while self._jobs.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.02)
        return True

    def _work(self):
        while True:
            session_id, request_id = self._jobs.get()
            try:
                self._advance(session_id, request_id)
            except Exception as exc:          # never let one batch kill the worker
                self._api._log(f"Code tools failed for {request_id[:8]}: {exc}")
                self._api._tool_batch_failed(session_id, request_id)
            finally:
                self._jobs.task_done()

    def _advance(self, session_id, request_id):
        api = self._api
        with api._lock:
            found = api._live_batch(session_id, request_id)
            if found is None:
                return
            session, message = found
            calls = list(message["tool_calls"])
            # The folder the batch began in, not whatever the chat shows now:
            # a card previewed in one folder must never run in another.
            folder = message.get("batch_folder") or session.get("workspace", "")

        try:
            ws, ws_error = tools.open_workspace(folder, api._secret_env), None
        except tools.ToolError as exc:
            ws, ws_error = None, str(exc)

        for call in calls:
            with api._lock:
                if api._live_batch(session_id, request_id) is None:
                    return
                if call["id"] in message["tool_results"]:
                    continue
                card = message.get("pending_card")
                if not card or card.get("call_id") != call["id"]:
                    card = None
                interrupted = bool(card and card.get("started"))
                if card is not None and card.get("decision") == "allow" and not interrupted:
                    # Saved BEFORE it runs: if the app dies mid-command, the
                    # next start must not run it a second time unasked.
                    card["started"] = True
                    if call["name"] == "run_command":
                        # Shown at once, and filled in as the command prints.
                        command = (call["arguments"] or {}).get("command")
                        short = command.splitlines()[0][:80] if isinstance(command, str) and command else ""
                        step = tool_block(call["name"], f"Running `{short}`…" if short else "Running…",
                                          True, "")
                        step.update(running=True, call_id=call["id"])
                        message["blocks"].append(step)
                        api._changed(session, message, pending=request_id)
                    else:
                        api._save_session(session["session_id"])

            name, arguments = call["name"], call["arguments"]
            if ws is None:
                result = tools.ToolResult(False, f"Error: {ws_error}", f"{name}: {ws_error}")
            elif interrupted:
                result = tools.ToolResult(False, INTERRUPTED, f"{name}: outcome unknown")
            elif card is not None:
                decision = card.get("decision")
                if decision == "deny":
                    result = tools.ToolResult(False, DENIED, f"Denied: {card.get('title') or name}")
                elif decision != "allow":
                    return                                     # still the user's turn
                elif card.get("folder") != ws.root:
                    result = tools.ToolResult(False, "Error: this was approved for a different folder.",
                                              f"{name}: not run")
                else:
                    stop = self._stop_switch(session_id, request_id)
                    try:
                        result = tools.run_approved(
                            ws, name, arguments, card,
                            on_output=lambda text, c=call["id"]: self._live(
                                session_id, request_id, c, text),
                            stop=stop,
                        )
                    finally:
                        self._stop_switch(session_id, request_id, remove=True)
            elif not tools.needs_approval(name):
                result = tools.run(ws, name, arguments)
            else:
                preview = tools.preview(ws, name, arguments)
                if preview["kind"] == "error":
                    # Nothing the user could approve: the model hears why.
                    result = tools.ToolResult(False, f"Error: {preview['body']}",
                                              f"{name}: {preview['body']}")
                else:
                    with api._lock:
                        if api._live_batch(session_id, request_id) is None:
                            return
                        message["pending_card"] = {**preview, "call_id": call["id"],
                                                   "folder": ws.root}
                        message["status"] = "needs_approval"
                        message["blocks"].append(approval_block(preview, call["id"]))
                        api._changed(session, message, pending=None)
                    return

            root = ws.root if ws is not None else folder
            with api._lock:
                if api._live_batch(session_id, request_id) is None:
                    return
                if card is not None:
                    message.pop("pending_card", None)
                # What goes to the server -- which may be another computer --
                # names the folder, never its path.
                message["tool_results"][call["id"]] = {
                    "ok": result.ok,
                    "output": hide_root(result.output, root),
                    "summary": hide_root(result.summary, root),
                }
                _put_step(message, call["id"],
                          tool_block(name, result.summary, result.ok, result.output))
                api._changed(session, message, pending=request_id)

        with api._lock:
            if api._live_batch(session_id, request_id) is None:
                return
            api._send_tool_results(session, message)

    # -- A running command: live output and Stop --

    def _stop_switch(self, session_id, request_id, remove=False):
        """The Event that stops the command this batch is running."""
        with self._start_lock:
            key = (session_id, request_id)
            if remove:
                return self._stops.pop(key, None)
            return self._stops.setdefault(key, threading.Event())

    def stop_command(self, session_id, request_id):
        """End the command this batch is running now, if any. Its output so
        far becomes its result, and the batch goes on. True if one was."""
        with self._start_lock:
            event = self._stops.get((session_id, request_id))
        if event is None:
            return False
        event.set()
        return True

    def _live(self, session_id, request_id, call_id, text):
        """Show the command's output so far in its running step."""
        api = self._api
        with api._lock:
            found = api._live_batch(session_id, request_id)
            if found is None:
                return
            session, message = found
            for block in reversed(message["blocks"]):
                if block.get("running") and block.get("call_id") == call_id:
                    block["output"] = _both_ends(str(text or ""))
                    api._changed(session, message, pending=request_id)
                    return


def _put_step(message, call_id, block):
    """A finished step: in place of its "running" one if there is one."""
    block["call_id"] = call_id
    for i in range(len(message["blocks"]) - 1, -1, -1):
        old = message["blocks"][i]
        if old.get("running") and old.get("call_id") == call_id:
            message["blocks"][i] = block
            return
    message["blocks"].append(block)
