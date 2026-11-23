import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone

import agent
import attachments
import blocks
from context_store import ContextStore
from llm_client import LLMError, make_client

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "contract")
)
from queue_io import atomic_write_json, claim, list_json, read_json

POLL_INTERVAL = 0.1

# How often the server stamps its heartbeat so the app can show "online".
HEARTBEAT_INTERVAL = 2.0

# Grace added on top of the longest a request could legitimately take, before
# a file sitting in processing/ is treated as abandoned.
STALE_PROCESSING_GRACE = 60.0


def _base_dir():
    """Where config.json lives by default.

    A normal run resolves this next to main.py. A PyInstaller onedir build
    (built with --contents-directory .) has no meaningful __file__ -- the
    real anchor is the executable itself, so config.json ends up sitting
    right beside the .exe instead of vanishing into a temp dir.
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def config_path_from_argv(argv):
    """Where to read config.json from.

    Overridable so a second server can run against a different queue, and so
    tests can drive the real startup path without touching the live queue.
    """
    if len(argv) > 1:
        return os.path.abspath(argv[1])
    return os.path.join(_base_dir(), "config.json")


def _fatal(message, log_path=None):
    """Report a startup failure and exit.

    Printed (this is a console app, unlike the front end) and also logged to
    disk, so the failure survives even if the console that showed it is
    already gone by the time someone looks.
    """
    print(message)
    if log_path:
        log_line(log_path, f"FATAL: {message}")
    sys.exit(1)


def log_line(log_path, message):
    """Append a timestamped line to server.log, next to config.json.

    Console output scrolls away and is easy to miss if nobody is watching
    the terminal live. This keeps a persistent record of config problems,
    LLM failures, and anything else worth diagnosing after the fact.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


def load_config(config_path=None):
    config_path = config_path or config_path_from_argv(sys.argv)
    base_dir = os.path.dirname(config_path)
    log_path = os.path.join(base_dir, "server.log")

    if not os.path.exists(config_path):
        _fatal(f"Error: config.json not found at {config_path}", log_path)

    try:
        with open(config_path, encoding="utf-8") as f:
            config = json.load(f)
    except json.JSONDecodeError as exc:
        _fatal(f"Error: config.json is not valid JSON -- {exc}", log_path)
    except OSError as exc:
        _fatal(f"Error: could not read config.json -- {exc}", log_path)

    config["log_path"] = log_path
    # Kept so refresh_models() can write the discovered model list back.
    config["config_path"] = config_path

    for key in ("requests_dir", "responses_dir"):
        raw = config.get(key, "").strip()
        if not raw:
            _fatal(f"Error: '{key}' is missing or empty in config.json", log_path)
        resolved = os.path.normpath(os.path.join(base_dir, raw))
        if not os.path.isdir(resolved):
            _fatal(f"Error: '{key}' path does not exist: {resolved}", log_path)
        test_file = os.path.join(resolved, ".write_test")
        try:
            with open(test_file, "w") as tf:
                tf.write("")
            os.remove(test_file)
        except OSError:
            _fatal(f"Error: '{key}' path is not writable: {resolved}", log_path)
        config[key] = resolved

    config["processing_dir"] = os.path.join(
        os.path.dirname(config["requests_dir"]), "processing"
    )
    os.makedirs(config["processing_dir"], exist_ok=True)

    config["context_dir"] = os.path.normpath(
        os.path.join(base_dir, config.get("context_dir", "./context"))
    )
    config.setdefault("system_prompt", "You are a helpful assistant.")
    config.setdefault("context_budget_tokens", 8000)
    config.setdefault("reserve_output_tokens", 1024)
    config["modes"] = _normalise_modes(config)
    config["agent"] = agent.settings(config)

    # The heartbeat lives in the queue root, beside requests/ and responses/,
    # so the app can find it from the paths it already has.
    config["status_path"] = os.path.join(
        os.path.dirname(config["requests_dir"]), "server.status.json"
    )

    llm = config.setdefault("llm", {})
    llm.setdefault("enabled", False)
    # Leave room for the reply inside the same budget the context store uses.
    llm.setdefault("max_tokens", config["reserve_output_tokens"])

    # The models the app may offer. The configured default is always in the
    # list, so a config with no `models` still gives the picker one valid
    # choice rather than an empty dropdown.
    models = [str(m).strip() for m in llm.get("models") or [] if str(m).strip()]
    default_model = (llm.get("model") or "").strip()
    if default_model and default_model not in models:
        models.insert(0, default_model)
    llm["models"] = models

    # Longest a request can legitimately sit in processing/: every retry can
    # burn a full read timeout. Anything older than that was abandoned.
    attempts = llm.get("max_retries", 3) + 1
    config.setdefault(
        "stale_processing_seconds",
        llm.get("read_timeout", 120) * attempts + STALE_PROCESSING_GRACE,
    )

    return config


def _normalise_modes(config):
    """The work modes the app may offer, each pairing a name with a prompt.

    A config with no `modes` gets one built from `system_prompt`, so the
    picker always has exactly one valid entry instead of being empty and the
    behaviour is identical to before modes existed.
    """
    modes = []
    for entry in config.get("modes") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "")).strip()
        prompt = str(entry.get("system_prompt", "")).strip()
        if name and prompt:
            modes.append({"name": name, "system_prompt": prompt})

    if not modes:
        modes = [{"name": "Default", "system_prompt": config["system_prompt"]}]
    return modes


def resolve_mode(config, name):
    """The requested mode, or the first one when the name is unknown.

    Never trust the name straight off the queue: a stale app build asking for
    a mode that has since been renamed must get a working prompt, not an
    empty system message.
    """
    wanted = (name or "").strip()
    for mode in config["modes"]:
        if mode["name"] == wanted:
            return mode
    return config["modes"][0]


def resolve_model(config, name):
    """The requested model, or None to leave the client's default in place.

    Same reasoning as resolve_mode: an unknown model would come back from the
    provider as a 404 the user cannot act on, so an unrecognised name falls
    back rather than being forwarded.
    """
    wanted = (name or "").strip()
    return wanted if wanted in (config.get("llm") or {}).get("models", []) else None


def refresh_models(config, client):
    """Ask the provider which models exist right now, and offer exactly those.

    Runs once at startup. On success `llm.models` becomes the provider's list
    -- in memory, so the heartbeat advertises it to the app's picker, and in
    config.json, so the file shows what is really available. If the configured
    default `llm.model` is not in that list it is replaced by the first model
    that is: a default the provider does not have would fail every request
    sent without an explicit model.

    Any failure keeps the configured list unchanged. A model list is a
    convenience; it is never a reason for the server not to start.

    Returns True if the list was replaced.
    """
    llm = config.get("llm") or {}
    if client is None or llm.get("discover_models", True) is False:
        return False

    try:
        available = client.list_models()
    except LLMError as error:
        message = f"Could not fetch the model list [{error.kind}] -- {error}"
        print(f"Models:          {message}; keeping config.json's list.")
        log_line(config["log_path"], message)
        return False

    if not available:
        message = "The provider listed no models; keeping config.json's list."
        print(f"Models:          {message}")
        log_line(config["log_path"], message)
        return False

    default = (llm.get("model") or "").strip()
    if default not in available:
        log_line(
            config["log_path"],
            f"Default model {default!r} is not available; using {available[0]!r}.",
        )
        default = available[0]
        client.model = default

    llm["models"] = available
    llm["model"] = default
    print(f"Models:          {len(available)} available from the provider (default {default})")
    _save_models(config, available, default)
    return True


def _save_models(config, models, default):
    """Write the discovered list into config.json, touching nothing else.

    The file is re-read rather than `config` dumped: by now `config` holds
    resolved absolute paths and derived keys that must not end up in the file,
    and re-reading is what guarantees a key taken from the environment is
    never written to disk.
    """
    path = config.get("config_path")
    raw = read_json(path) if path else None
    if not isinstance(raw, dict):
        return
    llm = raw.setdefault("llm", {})
    if llm.get("models") == models and llm.get("model") == default:
        return
    llm["models"] = models
    llm["model"] = default
    try:
        atomic_write_json(path, raw)
    except OSError as exc:
        log_line(config["log_path"], f"Could not save the model list to config.json: {exc}")


def call_llm(messages, client, model=None):
    """Send context window 2 to the model and return the reply text.

    With no endpoint configured the stub answers instead, so the queue, the UI
    and the context store stay testable before anyone has credentials.
    """
    if client is None:
        latest = messages[-1]["content"]
        turns = sum(1 for m in messages if m["role"] == "user")
        return (
            f"You said: {latest}\n\n"
            f"> note: no LLM endpoint is configured, so this is the stub reply.\n\n"
            f"Turn {turns}, {len(messages)} messages in context."
        )
    return client.complete(messages, model=model)


def build_response(request, result):
    return {
        "request_id": request["request_id"],
        "client_id": request["client_id"],
        "session_id": request.get("session_id", ""),
        "status": result["status"],
        "blocks": result["blocks"],
        "usage": result["usage"],
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def write_response(response, responses_dir):
    atomic_write_json(
        os.path.join(responses_dir, f"{response['request_id']}.json"), response
    )


def _usage(store, context):
    return {
        "context_tokens": store.count_tokens(context),
        "budget_tokens": store.budget_tokens,
        "turns": store.turn_count(context),
        "dropped_turns": context.get("dropped_count", 0),
    }


def handle_request(request, store, client, config=None, on_step=None):
    """Rehydrate context window 2 for this session, call the LLM, persist.

    A Code request goes to the agent loop instead (server/agent.py). Without
    a config there is no Code mode -- the folder, the tools and their limits
    all come from it -- so such a request is answered as a chat.
    """
    if config and request.get("agent") == "code":
        return agent.handle(request, store, client, config, on_step)

    session_id = request.get("session_id") or request["request_id"]

    context = store.load(session_id)

    model = None
    if config:
        # The mode is stored on the context, not just used for this call: the
        # system prompt is part of context window 2, so switching mode has to
        # change what every later turn in this session sees too.
        context["system_prompt"] = resolve_mode(config, request.get("mode"))[
            "system_prompt"
        ]
        model = resolve_model(config, request.get("model"))

    # An edited turn replaces the one it was edited from. Everything that grew
    # out of the old wording -- the answer it drew and every exchange after it
    # -- comes out of context window 2 first, so the model answers the new
    # question without still remembering the old one. A turn already evicted
    # into the summary is simply not found, and nothing needs dropping.
    store.truncate_from(context, request.get("edit_of"))

    # This turn's files join its user message -- cut to a share of the budget
    # -- so they stay in front of the model for as long as the turn does.
    content, shortened = attachments.render(
        request["prompt"], request.get("attachments"), attachments.budget_for(store)
    )
    store.append(context, "user", content, request.get("request_id"))  # append() compacts

    try:
        answer = call_llm(store.to_llm_messages(context), client, model)
    except LLMError as error:
        # Keep the user turn, discard the failed assistant turn. Storing the
        # error text as the model's reply would feed it back on every later
        # turn as though the model had actually said it.
        store.save(context)
        # error.kind distinguishes a network/timeout failure reaching the LLM
        # from an auth/request/server-side rejection -- worth keeping on disk
        # since the console scrolls away and detail (endpoint, status) never
        # reaches the UI on purpose.
        print(f"  LLM call failed [{error.kind}] -- {error}")
        if config:
            log_line(
                config["log_path"],
                f"LLM call failed for request {request.get('request_id', '?')[:8]} "
                f"[{error.kind}] -- {error}",
            )
        return {
            "status": "error",
            "blocks": blocks.error_blocks(error.user_message()),
            "usage": _usage(store, context),
        }

    store.append(context, "assistant", answer, request.get("request_id"))
    store.save(context)
    reply = blocks.parse(answer)
    if shortened:
        reply.append(attachments.shortened_note(shortened))
    return {
        "status": "ok",
        "blocks": reply,
        "usage": _usage(store, context),
    }


def process_requests(config, store, client):
    for fname in list_json(config["requests_dir"]):
        src = os.path.join(config["requests_dir"], fname)
        dst = os.path.join(config["processing_dir"], fname)
        if not claim(src, dst):
            continue

        try:
            request = read_json(dst)
            if request is None:
                raise ValueError("unreadable request file")
            # A Code turn can take many LLM calls; the heartbeat keeps
            # beating between them, or the app would call the server offline.
            result = handle_request(
                request, store, client, config,
                on_step=lambda: write_heartbeat(config, client),
            )
            write_response(build_response(request, result), config["responses_dir"])
            usage = result["usage"]
            line = (
                f"{result['status']:5} {request['request_id'][:8]} "
                f"session={request.get('session_id', '?')[:8]} "
                f"turn={usage['turns']} "
                f"ctx~{usage['context_tokens']}/{usage['budget_tokens']}tok"
            )
            print(line)
            if result["status"] not in ("ok", "needs_approval"):
                log_line(config["log_path"], line)
        except Exception as exc:
            # The request is already claimed, so the app is waiting on a
            # response that will never come unless we write one.
            print(f"Error processing {fname}: {exc}")
            log_line(config["log_path"], f"Error processing {fname}: {exc}")
            _write_crash_response(config, dst, exc)
        finally:
            try:
                os.remove(dst)
            except OSError:
                pass


def _write_crash_response(config, claimed_path, exc):
    """Last-resort reply so a bug here never leaves the UI spinning forever."""
    request = read_json(claimed_path)
    if not request or not request.get("request_id"):
        return
    try:
        write_response(
            {
                "request_id": request["request_id"],
                "client_id": request.get("client_id", ""),
                "session_id": request.get("session_id", ""),
                "status": "error",
                "blocks": blocks.error_blocks(
                    "Something went wrong on the server. Please try again."
                ),
                "usage": {},
                "created_at": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            },
            config["responses_dir"],
        )
    except OSError:
        pass


def recover_orphans(config):
    """Answer requests a dead run claimed but never replied to.

    A hard kill between the claim and the response leaves a file in
    processing/ and an app waiting on an answer that is never coming. The
    invariant is that every claimed request gets a response, so we write the
    missing one here rather than requeueing it -- requeueing a request that
    crashes the server on every attempt loops forever.

    The age cutoff is what makes this safe to run while another instance is
    working: a file young enough to still be in progress is left alone.
    """
    cutoff = time.time() - config["stale_processing_seconds"]
    recovered = 0

    for fname in list_json(config["processing_dir"]):
        path = os.path.join(config["processing_dir"], fname)
        try:
            if os.path.getmtime(path) > cutoff:
                continue
        except OSError:
            continue  # vanished; another instance finished it

        request = read_json(path)
        if request and request.get("request_id"):
            write_response(
                {
                    "request_id": request["request_id"],
                    "client_id": request.get("client_id", ""),
                    "session_id": request.get("session_id", ""),
                    "status": "error",
                    "blocks": blocks.error_blocks(
                        "The server restarted while working on this. "
                        "Please send it again."
                    ),
                    "usage": {},
                    "created_at": datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                },
                config["responses_dir"],
            )
            recovered += 1

        try:
            os.remove(path)
        except OSError:
            pass

    if recovered:
        print(f"Recovered {recovered} abandoned request(s) from processing/.")
    return recovered


def write_heartbeat(config, client):
    """Stamp a status file so the app can tell whether the server is running."""
    try:
        atomic_write_json(
            config["status_path"],
            {
                "status": "online",
                "pid": os.getpid(),
                "llm": "configured" if client else "stub",
                # The pickers are driven from here rather than from a second
                # file: the app already polls this one, and a list the server
                # publishes can never drift from the config it validates
                # against when a request comes back.
                "models": (config.get("llm") or {}).get("models", []),
                "default_model": (config.get("llm") or {}).get("model", ""),
                "modes": [mode["name"] for mode in config.get("modes", [])],
                "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
    except OSError as exc:
        # A transient failure here (disk full, queue dir on a dropped network
        # share) must not kill the whole server -- the app just reads this as
        # one missed heartbeat and shows "offline" until the next one lands.
        log_line(config["log_path"], f"Could not write heartbeat: {exc}")


def main():
    config = load_config()
    store = ContextStore(
        config["context_dir"],
        config["system_prompt"],
        config["context_budget_tokens"],
        config["reserve_output_tokens"],
    )

    try:
        client = make_client(config)
    except LLMError as error:
        _fatal(f"Error: LLM config is invalid -- {error}", config["log_path"])

    print(f"Server watching: {config['requests_dir']}")
    print(f"Responses to:    {config['responses_dir']}")
    print(f"Processing in:   {config['processing_dir']}")
    print(
        f"LLM context in:  {config['context_dir']} "
        f"(budget {config['context_budget_tokens']} tok, "
        f"reserve {config['reserve_output_tokens']} tok)"
    )
    if client:
        print(f"LLM endpoint:    {client.endpoint} (model {client.model or 'default'})")
    else:
        print("LLM endpoint:    NOT CONFIGURED -- answering with the stub.")
        print("                 Set llm.enabled and llm.endpoint in config.json.")
    # Before the first heartbeat, so the app's picker never shows the stale
    # list from config.json first and then changes under the user.
    refresh_models(config, client)
    print("Press Ctrl+C to stop.")
    print()

    last_heartbeat = 0.0
    try:
        while True:
            now = time.monotonic()
            if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                write_heartbeat(config, client)
                # Cheap: processing/ is empty except while a request is in
                # flight, and only files past the age cutoff are touched.
                recover_orphans(config)
                last_heartbeat = now
            process_requests(config, store, client)
            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        print()
        print("Server stopped.")
    finally:
        try:
            os.remove(config["status_path"])
        except OSError:
            pass


if __name__ == "__main__":
    # A regex search (server/tools.py) runs in a child process started with
    # multiprocessing's "spawn". Frozen into BOBI-SERVER.exe, that child is
    # the same executable started again; this line is what makes it run the
    # search instead of a second server.
    import multiprocessing

    multiprocessing.freeze_support()
    try:
        main()
    except Exception:
        # Anything not already handled by _fatal() or the per-request guards
        # inside the poll loop: ContextStore init failing, an unexpected bug
        # in the loop itself. The console shows it either way, but this keeps
        # a copy on disk too, since the console scrolls or may not be watched.
        detail = traceback.format_exc()
        print("Server crashed unexpectedly:")
        print(detail)
        log_dir = os.path.dirname(config_path_from_argv(sys.argv))
        log_line(os.path.join(log_dir, "server.log"), f"CRASH: {detail}")
        sys.exit(1)
