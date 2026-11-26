"""The Code-mode agent loop, server side (HANDOFF Tasks 20, 23).

One Code turn is: the user's message, then as many rounds as the model needs
of "ask the model, have its tool calls run", until it answers in plain text.

The tools do NOT run here. They act on a folder on the user's computer, and
this server may be on a different one -- the queue can be a shared folder --
so they run in the app (app/code_runner.py, app/tools.py), which also asks
the user before anything that changes a file or runs a command. This module
only talks to the model and relays:

    model asks for tools  ->  save the turn to a checkpoint, answer
                              status "tool_calls" with the calls
    app sends the results ->  a resume request: `resume_of` + `tool_results`
                              for every pending call; add them, ask again

(message-contract skill, "Code turns: tool calls and results"). The server
never sees a folder path: the request's `environment` names the folder, the
OS and the shell for the system prompt, nothing more.

What context window 2 keeps: the user's message, and the final answer with
one line recording which tools were used. The calls and results in between
are scratch -- kept in the checkpoint while the app works, dropped when the
turn ends. A failed LLM call stores no assistant turn, as in Chat.
"""

import json
import os
import sys
from datetime import datetime, timezone

import attachments
import blocks
import tool_specs
from context_store import estimate_tokens
from llm_client import LLMError

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "contract")
)
from queue_io import atomic_write_json, read_json

DEFAULT_MAX_STEPS = 25

# The model's view of one Code turn: the stored conversation plus this turn's
# tool calls and results. Bigger than a Chat turn's budget by default -- file
# contents add up -- and configurable, because it has to fit the model.
DEFAULT_BUDGET_TOKENS = 64_000

# What the server accepts back from the app, per result: the app caps tool
# output at 20,000 characters itself; this is the server not trusting that.
MAX_RESULT_CHARS = 20_000
MAX_SUMMARY_CHARS = 200
MAX_ENV_CHARS = 120

SHRUNK_OUTPUT = "\n...[earlier output removed to save space; call the tool again if you need it]"

DEFAULT_SYSTEM_PROMPT = """You are BOBI, a coding agent working in one folder on the user's computer, called "{folder}".

Operating system: {os}. Commands run in {shell}.

You have tools to list, read and search the files there, to write and edit files, and to run commands. Reading is free. When you call write_file, edit_file or run_command, the app itself shows the user exactly what you propose, with Allow and Deny buttons, and runs it only if they allow it. So never ask for permission in your reply ("shall I run this?", "reply yes to approve") -- just call the tool, and the user decides on the card. If they deny something, do not try the same thing again -- ask, or take another approach.

Every reply you send is a slow round trip: it can take half a minute before you see the results. Use as few rounds as you can:
- Call several tools in ONE reply whenever they do not depend on each other. They all run, and you get every result together. For example, read all the files you need at once, or list a folder and search it in the same reply.
- Look around in one go: list_dir with depth 2 or 3 the first time instead of one level per reply, and search before you open files one by one.
- Read files whole (the default is fine); do not page through them in small pieces.
- Put related commands in one run_command, chained with && (for example: build && run the tests), instead of one command per reply. Do not run a command just to look at something a tool already told you.
- Give run_command a timeout that fits the command: 15-30 seconds for a quick script or a single test file, more only for a real build or a full test suite. A command that never ends on its own -- a server, a file watcher, a program with a window -- only ever runs until its timeout, so do not start one.
- Make every edit a change needs in the same reply: one edit_file call per change, all together. Use edit_file for existing files and keep each change minimal; read a file before you edit it, but do not read it again just to check -- the tool's result tells you whether it worked.
- Do not send a reply that only says what you are about to do. Either call the tools, or give the answer.

Paths are relative to that folder.

When you are done, answer briefly: what you found or changed, and anything the user should do next.

Lines in [square brackets] at the end of your earlier replies were added by the app: which tools you used, or that the user stopped a request before it was finished. Do not write such lines yourself. A stopped request is over: answer the user's newest message, and do not go back to the stopped work unless they ask."""


def settings(config):
    """The `agent` section of server/config.json, with defaults filled in."""
    raw = config.get("agent") if isinstance(config.get("agent"), dict) else {}
    prompt = raw.get("system_prompt")
    try:
        max_steps = max(1, int(raw.get("max_steps", DEFAULT_MAX_STEPS)))
    except (TypeError, ValueError):
        max_steps = DEFAULT_MAX_STEPS
    try:
        budget = int(raw.get("budget_tokens", DEFAULT_BUDGET_TOKENS))
    except (TypeError, ValueError):
        budget = DEFAULT_BUDGET_TOKENS
    return {
        "system_prompt": prompt.strip() if isinstance(prompt, str) and prompt.strip()
        else DEFAULT_SYSTEM_PROMPT,
        "max_steps": max_steps,
        "budget_tokens": max(budget, config.get("context_budget_tokens", 0) or 0),
    }


def _env_text(value, fallback):
    if not isinstance(value, str):
        return fallback
    value = "".join(c for c in value if c.isprintable()).strip()
    return value[:MAX_ENV_CHARS] or fallback


def system_prompt(config, environment):
    """The Code prompt for the app's folder, OS and shell -- as the APP
    reports them, since that is where the tools run. Plain replace, not
    str.format: an owner's own prompt may contain braces."""
    env = environment if isinstance(environment, dict) else {}
    return (
        settings(config)["system_prompt"]
        .replace("{folder}", _env_text(env.get("folder"), "the chosen folder"))
        .replace("{os}", _env_text(env.get("os"), "unknown"))
        .replace("{shell}", _env_text(env.get("shell"), "the system shell"))
    )


# -- Checkpoints --

def checkpoint_path(store, session_id):
    return os.path.join(store.context_dir, f"{session_id}.agent.json")


def _load_checkpoint(store, session_id):
    data = read_json(checkpoint_path(store, session_id))
    return data if isinstance(data, dict) else None


def _save_checkpoint(store, session_id, state):
    atomic_write_json(checkpoint_path(store, session_id), state)


def _discard_checkpoint(store, session_id):
    try:
        os.remove(checkpoint_path(store, session_id))
    except OSError:
        pass


# -- Entry point --

def handle(request, store, client, config, on_step=None):
    """One Code request: a new turn, or results that resume a waiting one.
    Returns {status, blocks, usage[, tool_calls]} like main.handle_request()."""
    session_id = request.get("session_id") or request["request_id"]
    if request.get("resume_of"):
        return _resume(request, store, client, config, session_id, on_step)
    return _start(request, store, client, config, session_id, on_step)


def _usage(store, context):
    return {
        "context_tokens": store.count_tokens(context),
        "budget_tokens": store.budget_tokens,
        "turns": store.turn_count(context),
        "dropped_turns": context.get("dropped_count", 0),
    }


def _error(store, context, message, shown=()):
    return {
        "status": "error",
        "blocks": list(shown) + blocks.error_blocks(message),
        "usage": _usage(store, context),
    }


def _resolve_model(config, name):
    wanted = (name or "").strip()
    return wanted if wanted in (config.get("llm") or {}).get("models", []) else None


def _start(request, store, client, config, session_id, on_step):
    # A new message abandons any turn that was waiting on the app: its calls
    # were never answered, and its scratch never reaches the stored
    # conversation. What does reach it is the fact that the turn was left
    # unfinished -- see _record_unfinished.
    unfinished = _load_checkpoint(store, session_id)
    _discard_checkpoint(store, session_id)
    context = store.load(session_id)
    _record_unfinished(store, context, unfinished)

    # Stored before anything that can fail -- as in Chat -- so a failure
    # leaves the context where an LLM failure would: the edit unwound, the
    # question kept, and a Retry's edit_of able to find it.
    model = _resolve_model(config, request.get("model"))
    store.truncate_from(context, request.get("edit_of"))
    content, shortened = attachments.render(
        request["prompt"], request.get("attachments"), attachments.budget_for(store)
    )
    store.append(context, "user", content, request.get("request_id"))
    context["system_prompt"] = system_prompt(config, request.get("environment"))
    store.save(context)

    if client is None:
        answer = ("No LLM endpoint is configured, so Code mode cannot use its tools. "
                  "This is the stub reply.")
        store.append(context, "assistant", answer, request.get("request_id"))
        store.save(context)
        return {"status": "ok", "blocks": blocks.parse(answer), "usage": _usage(store, context)}

    state = {
        "turn_id": request.get("request_id"),
        "awaiting": None,
        "model": model,
        "scratch": [],
        "pending": [],
        "steps": 0,
        "used": [],
        "shortened": shortened,
    }
    return _loop(state, request, store, client, config, session_id, context, on_step)


def _record_unfinished(store, context, state):
    """Close a Code turn the user left before it finished.

    The app's Stop -- or simply sending a new message while tools are still
    running or a card is open -- never reaches the server: the app just stops
    waiting. Without this, context window 2 would hold the old question with
    no answer after it, and the model, seeing it still open, carries on
    working on it under the new message. So the turn gets an app-written
    assistant line saying it was stopped, and what had already been done
    (files may have been changed), tagged with that turn's request_id so an
    edit or Retry of it removes the line along with it.
    """
    if not state or not state.get("turn_id"):
        return
    messages = context.get("messages") or []
    last = messages[-1] if messages else None
    if not last or last.get("role") != "user" or last.get("request_id") != state["turn_id"]:
        return                         # answered, edited away, or evicted
    note = "[Stopped by the user before this request was finished."
    if state.get("used"):
        note += " Tools that had already run: " + "; ".join(state["used"]) + "."
    note += " Do not continue it unless the user asks.]"
    store.append(context, "assistant", note, state["turn_id"])


def _results_by_id(request):
    """{call_id: {output, summary}} from a resume request, or None if the
    field is not a list of well-formed results."""
    raw = request.get("tool_results")
    if not isinstance(raw, list):
        return None
    results = {}
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("call_id"), str):
            return None
        output = item.get("output")
        summary = item.get("summary")
        results[item["call_id"]] = {
            "output": output[:MAX_RESULT_CHARS] if isinstance(output, str) else "",
            "summary": summary[:MAX_SUMMARY_CHARS] if isinstance(summary, str) else "",
        }
    return results


def _resume(request, store, client, config, session_id, on_step):
    context = store.load(session_id)
    state = _load_checkpoint(store, session_id)
    results = _results_by_id(request)
    pending_ids = [c.get("id") for c in (state or {}).get("pending") or []]

    if (
        state is None
        or state.get("awaiting") != request.get("resume_of")
        or not pending_ids
        or results is None
        or set(results) != set(pending_ids)
    ):
        # Results for an old batch, a repeat, or a server that lost the
        # checkpoint. Nothing is added and nothing is stored.
        return _error(
            store, context,
            "This step of the Code turn is no longer waiting. Send your request again.",
        )

    # In the order the model asked, whatever order they arrived in: every
    # call answered, by id, before the model is asked again.
    for call in state["pending"]:
        result = results[call["id"]]
        state["scratch"].append(client.tool_result_message(call, result["output"]))
        if result["summary"]:
            state["used"].append(result["summary"])
    state["pending"] = []
    state["awaiting"] = None
    return _loop(state, request, store, client, config, session_id, context, on_step)


# -- The loop --

EMPTY_REPLY_NUDGE = (
    "[Your last reply was empty: no text and no tool call. Continue the task: "
    "call the tools you need, or answer the user.]"
)

STEP_LIMIT_NUDGE = (
    "[Step limit reached: you cannot call any more tools in this request. Reply now "
    "WITHOUT calling a tool: tell the user briefly what you did, what is left to do, "
    "and anything that failed. They can ask you to continue.]"
)


def _log(config, message):
    """Into server.log as well as the console: a server started by the app
    runs without a console, so a print alone is lost."""
    print(f"  {message}")
    path = config.get("log_path") if isinstance(config, dict) else None
    if not path:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


def _loop(state, request, store, client, config, session_id, context, on_step):
    limits = settings(config)
    definitions = tool_specs.definitions()

    if state["steps"] >= limits["max_steps"]:
        return _wrap_up(state, request, store, client, config, session_id, context,
                        on_step, limits, definitions)

    if on_step:
        on_step()
    messages = _fit(store.to_llm_messages(context), state["scratch"], definitions,
                    limits["budget_tokens"] - store.reserve_output_tokens)
    try:
        reply = _ask(client, messages, definitions, state["model"], config, request)
    except LLMError as error:
        return _failed(state, store, session_id, context, config, request, error)

    state["steps"] += 1
    state["scratch"].append(reply["assistant_message"])
    if not reply["tool_calls"]:
        return _finish(state, store, session_id, context, reply["text"])

    # Hand the calls to the app, and wait for its results in a new request.
    state["pending"] = [
        {"id": c["id"], "name": c["name"], "arguments": c["arguments"]}
        for c in reply["tool_calls"]
    ]
    state["awaiting"] = request["request_id"]
    _save_checkpoint(store, session_id, state)
    return {
        "status": "tool_calls",
        "blocks": blocks.parse(reply["text"]) if reply["text"].strip() else [],
        "tool_calls": state["pending"],
        "usage": _usage(store, context),
    }


def _ask(client, messages, definitions, model, config, request):
    """One model call. An empty reply -- neither text nor a tool call, which
    some models send now and then mid-task -- is asked again once, with a
    nudge, before it counts as a failure."""
    try:
        return client.complete_with_tools(messages, definitions, model)
    except LLMError as error:
        if error.kind != "empty_reply":
            raise
        _log(config, f"Empty reply for request {request.get('request_id', '?')[:8]}; asking again")
    nudged = messages + [{"role": "user", "content": EMPTY_REPLY_NUDGE}]
    return client.complete_with_tools(nudged, definitions, model)


def _failed(state, store, session_id, context, config, request, error):
    """The model could not be asked. Nothing it "said" is stored, as in Chat
    -- but if tools already ran in this turn, the context records which: the
    files may have changed, and without that line the next turn's model
    would know nothing about it."""
    _discard_checkpoint(store, session_id)
    _log(config, f"LLM call failed for request {request.get('request_id', '?')[:8]} "
                 f"[{error.kind}] -- {error}")
    if state["used"]:
        store.append(
            context, "assistant",
            "[This request stopped with an error before it was finished. Tools that had "
            "already run: " + "; ".join(state["used"]) + ". Do not continue it unless the "
            "user asks.]",
            state["turn_id"],
        )
        store.save(context)
    return _error(store, context, error.user_message())


def _wrap_up(state, request, store, client, config, session_id, context, on_step,
             limits, definitions):
    """The step limit: one last call asking for a summary instead of more
    tools, so the turn ends with an answer the user can act on -- and one the
    context keeps -- rather than with an error."""
    _log(config, f"Step limit ({limits['max_steps']}) reached for request "
                 f"{request.get('request_id', '?')[:8]}")
    if on_step:
        on_step()
    messages = _fit(store.to_llm_messages(context), state["scratch"], definitions,
                    limits["budget_tokens"] - store.reserve_output_tokens)
    messages.append({"role": "user", "content": STEP_LIMIT_NUDGE})
    try:
        reply = _ask(client, messages, definitions, state["model"], config, request)
    except LLMError as error:
        return _failed(state, store, session_id, context, config, request, error)

    text = reply["text"].strip()
    if not text:
        text = "I reached the step limit before finishing."
    note = (f"\n\n[Stopped after {limits['max_steps']} steps -- the step limit. "
            "Ask to continue if there is more to do.]")
    return _finish(state, store, session_id, context, text + note)


def _finish(state, store, session_id, context, answer):
    stored = answer
    if state["used"]:
        stored += "\n\n[Tools used this turn: " + "; ".join(state["used"]) + "]"
    store.append(context, "assistant", stored, state["turn_id"])
    store.save(context)
    _discard_checkpoint(store, session_id)

    final = blocks.parse(answer)
    if state.get("shortened"):
        final.append(attachments.shortened_note(state["shortened"]))
    return {"status": "ok", "blocks": final, "usage": _usage(store, context)}


def _cost(message):
    cost = estimate_tokens(message.get("content") or "") + 4
    if message.get("tool_calls"):
        cost += estimate_tokens(json.dumps(message["tool_calls"], ensure_ascii=False))
    return cost


def _fit(base, scratch, definitions, budget):
    """base + scratch, with the oldest tool outputs cut down until it fits.

    Cut in place, so the checkpoint keeps the smaller version too. The
    newest output is never cut: it is what the model is about to read.
    """
    limit = budget - estimate_tokens(json.dumps(definitions))
    total = sum(_cost(m) for m in base) + sum(_cost(m) for m in scratch)
    results = [m for m in scratch if m.get("role") == "tool"]
    for message in results[:-1]:
        if total <= limit:
            break
        content = message.get("content") or ""
        if len(content) > 400 and not content.endswith(SHRUNK_OUTPUT):
            before = _cost(message)
            message["content"] = content[:200] + SHRUNK_OUTPUT
            total -= before - _cost(message)
    return base + scratch
