"""The Code-mode agent loop (HANDOFF Task 20).

One Code turn is: the user's message, then as many rounds as the model needs
of "ask the model, run the tools it asked for", until it answers in plain
text. Tools come from server/tools.py; how to call them safely is spelled out
in that module's docstring, and this file follows it exactly:

    read-only tool          tools.run()
    tool that changes       tools.preview(); an error card goes straight back
                            to the model; otherwise the turn PAUSES

Pausing is the one new thing on the wire. The server cannot sit and wait for
a click -- it is a single loop serving every user's queue -- so it saves the
turn to a checkpoint file and answers with status "needs_approval" and an
`approval` block. The app answers that with a new request carrying
`resume_of` + `approval: {call_id, decision}` (message-contract skill,
"Resuming a Code turn"). Allow runs the call through tools.run_approved(),
which refuses anything but the exact call on the card; Deny tells the model
so. Then the loop carries on, and may pause again.

What context window 2 keeps of all this: the user's message, and the final
answer with one line recording which tools were used. The tool calls and
results in between are scratch -- kept in the checkpoint while paused, and
dropped when the turn ends. A failed LLM call stores no assistant turn, as
in Chat.
"""

import json
import os
import platform
import sys

import attachments
import blocks
import tools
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

SHRUNK_OUTPUT = "\n...[earlier output removed to save space; call the tool again if you need it]"

DEFAULT_SYSTEM_PROMPT = """You are BOBI, a coding agent working in one folder on the user's computer:
{folder}

Operating system: {os}. Commands run in {shell}.

You have tools to list, read and search the files there, to write and edit files, and to run commands. Reading is free. Writing, editing and running a command each need the user's approval: they see exactly what you propose, and may deny it. If they deny something, do not try the same thing again -- ask, or take another approach.

Work in small, checked steps: read a file before you edit it, keep edits minimal, and use edit_file for changes to existing files. Paths are relative to the folder above.

When you are done, answer briefly: what you found or changed, and anything the user should do next.

Lines in [square brackets] at the end of your earlier replies were added by the app to record which tools you used. Do not write such lines yourself."""

DENIED = ("The user denied this. Do not try the same thing again; ask them, "
          "or take another approach.")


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


def system_prompt(config, ws):
    """The Code prompt for this folder. Plain replace, not str.format: an
    owner's own prompt may contain braces."""
    shell = "cmd.exe" if tools.IS_WINDOWS else "/bin/sh"
    return (
        settings(config)["system_prompt"]
        .replace("{folder}", ws.root)
        .replace("{os}", f"{platform.system()} {platform.release()}".strip())
        .replace("{shell}", shell)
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
    """One Code request: a new turn, or a decision that resumes a paused one.
    Returns {status, blocks, usage} like server/main.handle_request()."""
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


def _secret_env(config):
    return [(config.get("llm") or {}).get("api_key_env") or ""]


def _start(request, store, client, config, session_id, on_step):
    # A new message abandons any turn that was waiting on a decision: its
    # pending call was never answered, and its scratch never reaches the
    # stored conversation.
    _discard_checkpoint(store, session_id)
    context = store.load(session_id)

    # The turn is stored before anything that can fail -- as in Chat -- so a
    # failure here leaves the context exactly where an LLM failure would: the
    # edit already unwound, the question kept, and a Retry's edit_of able to
    # find it.
    model = _resolve_model(config, request.get("model"))
    store.truncate_from(context, request.get("edit_of"))
    content, shortened = attachments.render(
        request["prompt"], request.get("attachments"), attachments.budget_for(store)
    )
    store.append(context, "user", content, request.get("request_id"))
    store.save(context)

    try:
        ws = tools.open_workspace(request.get("workspace"), _secret_env(config))
    except tools.ToolError as exc:
        return _error(store, context, str(exc))

    context["system_prompt"] = system_prompt(config, ws)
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
        "workspace": ws.root,
        "model": model,
        "scratch": [],
        "pending": [],
        "card": None,
        "steps": 0,
        "used": [],
        "shortened": shortened,
    }
    return _loop(state, request, store, client, config, session_id, ws, context, on_step, [])


def _resume(request, store, client, config, session_id, on_step):
    context = store.load(session_id)
    state = _load_checkpoint(store, session_id)
    approval = request.get("approval") if isinstance(request.get("approval"), dict) else {}
    decision = approval.get("decision")

    if (
        state is None
        or state.get("awaiting") != request.get("resume_of")
        or not state.get("pending")
        or state["pending"][0].get("id") != approval.get("call_id")
        or decision not in ("allow", "deny")
    ):
        # An old card, a second click, or a server that lost the checkpoint.
        # Nothing is run and nothing is stored.
        return _error(
            store, context,
            "This change is no longer waiting for a decision. Send your request again.",
        )

    try:
        ws = tools.open_workspace(state["workspace"], _secret_env(config))
    except tools.ToolError as exc:
        _discard_checkpoint(store, session_id)
        return _error(store, context, str(exc))

    call = state["pending"].pop(0)
    card = state.get("card") or {}
    if decision == "allow":
        result = tools.run_approved(ws, call["name"], call["arguments"], card)
    else:
        result = tools.ToolResult(False, DENIED, f"Denied: {card.get('title') or call['name']}")
    state["card"] = None
    state["awaiting"] = None

    shown = []
    _record(state, client, call, result, shown)
    return _loop(state, request, store, client, config, session_id, ws, context, on_step, shown)


def _resolve_model(config, name):
    wanted = (name or "").strip()
    return wanted if wanted in (config.get("llm") or {}).get("models", []) else None


# -- The loop --

def _record(state, client, call, result, shown):
    """A finished call: its result goes back to the model, a step to the user."""
    state["scratch"].append(client.tool_result_message(call, result.output))
    shown.append(blocks.tool_block(call["name"], result.summary, result.ok, result.output))
    state["used"].append(result.summary)


def _loop(state, request, store, client, config, session_id, ws, context, on_step, shown):
    limits = settings(config)
    definitions = tools.definitions()

    while True:
        # Answer every call of the last reply, in order; stop at the first
        # one that needs the user.
        while state["pending"]:
            call = state["pending"][0]
            if not tools.needs_approval(call["name"]):
                result = tools.run(ws, call["name"], call["arguments"])
            else:
                card = tools.preview(ws, call["name"], call["arguments"])
                if card["kind"] != "error":
                    state["card"] = card
                    state["awaiting"] = request["request_id"]
                    _save_checkpoint(store, session_id, state)
                    shown.append(blocks.approval_block(card, call["id"], request["request_id"]))
                    return {"status": "needs_approval", "blocks": shown,
                            "usage": _usage(store, context)}
                # Nothing the user could approve: the model hears why.
                result = tools.ToolResult(False, f"Error: {card['body']}",
                                          f"{call['name']}: {card['body']}")
            state["pending"].pop(0)
            _record(state, client, call, result, shown)

        if state["steps"] >= limits["max_steps"]:
            _discard_checkpoint(store, session_id)
            return _error(
                store, context,
                f"Stopped after {limits['max_steps']} steps without a final answer. "
                "Try again with a smaller task.", shown,
            )

        if on_step:
            on_step()
        messages = _fit(store.to_llm_messages(context), state["scratch"], definitions,
                        limits["budget_tokens"] - store.reserve_output_tokens)
        try:
            reply = client.complete_with_tools(messages, definitions, state["model"])
        except LLMError as error:
            # The user turn stays (it was saved when the turn began); nothing
            # the model "said" is stored, exactly as in Chat.
            _discard_checkpoint(store, session_id)
            print(f"  LLM call failed [{error.kind}] -- {error}")
            return _error(store, context, error.user_message(), shown)

        state["steps"] += 1
        state["scratch"].append(reply["assistant_message"])
        if not reply["tool_calls"]:
            return _finish(state, store, session_id, context, reply["text"], shown)

        if reply["text"].strip():
            shown.extend(blocks.parse(reply["text"]))
        state["pending"] = [
            {"id": c["id"], "name": c["name"], "arguments": c["arguments"]}
            for c in reply["tool_calls"]
        ]


def _finish(state, store, session_id, context, answer, shown):
    stored = answer
    if state["used"]:
        stored += "\n\n[Tools used this turn: " + "; ".join(state["used"]) + "]"
    store.append(context, "assistant", stored, state["turn_id"])
    store.save(context)
    _discard_checkpoint(store, session_id)

    final = shown + blocks.parse(answer)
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
