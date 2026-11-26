# Skill: LLM API

## When to load
Any task that wires BOBI-BOT to the real company LLM, or that touches
`server/llm_client.py`.

---

## Read this first

The HTTP client is **already written and tested** in `server/llm_client.py`:
connection handling, separate connect/read timeouts, retry with backoff,
`Retry-After`, error classification, key redaction, and the failure path that
refuses to poison the conversation context. Tests cover it against a real
local HTTP server (`tests/test_llm_client.py`).

What is **not** written is the request/response *shape*, because that is
described only in the local API document, which is not in this repo.

So the job is not "write an LLM client". The job is:

> Read the local API description. Change **two methods** so they match it.
> Add tests that pin the real shape. Do not touch anything else.

(Two for Chat. Code mode's tool calls add `extract_reply()` and
`tool_result_message()`; for an OpenAI-shaped API, which is the default, none
of the four needs editing. See "Tool calls (Code mode)" at the end.)

Anything beyond that is a change to working, tested code and needs a reason.

This whole checklist is about `LLMClient`, the default. There is a second
client, `OpenAIClient`, that sends the same request through the official
`openai` package instead of by hand — see "The two clients" below before
assuming you need to write an adapter at all; if the local API is genuinely
OpenAI-shaped, flipping one config flag may be all this task needs.

---

## The two clients

`llm.use_openai_api` in `server/config.json` chooses which of two classes
`make_client()` builds. Both implement the same interface (`.complete(messages,
model=None)`, `.complete_with_tools(messages, tools, model=None)`,
`.tool_result_message(call, content)`, `.endpoint`, `.model`) and the same
retry/backoff/error-kind
contract, so nothing outside `llm_client.py` needs to know or care which one
it is holding.

| | `LLMClient` (`use_openai_api: false`, the default) | `OpenAIClient` (`use_openai_api: true`) |
|---|---|---|
| Transport | `http.client`, hand-rolled, standard library only | the official `openai` package |
| Needs installed | nothing extra | `pip install openai` |
| Wire shape | whatever `build_payload`/`extract_text` produce | **fixed**: the SDK's own OpenAI Chat Completions request/response |
| `build_payload` / `extract_text` (ADAPTER) | apply | **do not apply at all** |
| `build_headers` | applies | ignored — the SDK sets `Authorization: Bearer <key>` itself |

**The one thing to get right before reaching for `OpenAIClient`:** it has no
adapter. If the local API needs `build_payload`/`extract_text` edited to
match a non-OpenAI shape, `use_openai_api: true` will not work against it —
the SDK always sends and expects its own fixed shape. Use `LLMClient` (the
default) for anything that is not already OpenAI-shaped. `OpenAIClient` exists
for the opposite case: the API already speaks OpenAI's shape (this project's
own default endpoint does — Gemini's OpenAI-compatibility layer), and there is
a reason to send it through the real client instead of the hand-rolled one —
an endpoint that behaves differently for the SDK's own user agent, or an
owner who would simply rather depend on it than trust a bespoke one.

Both clients own their retries themselves; `OpenAIClient` is constructed with
the SDK's own retries turned off (`max_retries=0`) so there is exactly one
retry loop, with one backoff policy and one `MAX_RETRY_AFTER` cap, regardless
of which client is running. See `OpenAIClient._phase()` in `llm_client.py` for
how it reconstructs `LLMClient`'s connect-phase-vs-read-phase distinction from
the SDK's exceptions (chained via `__cause__`) — verified against a real local
server for both phases, not guessed at, before being relied on.

`server/config.json`:

```jsonc
"llm": {
  "enabled": true,
  "use_openai_api": false,   // true = send via `pip install openai` instead
  ...
}
```

Must be a real boolean. `"false"` (the string) is *true* in Python, so a
stray pair of quotes would silently switch transport; `make_client()` refuses
anything that is not literally `true`/`false` with a startup error rather than
guessing. If it is `true` and either the package is not installed or
`api_key` is empty (the SDK, unlike `LLMClient`, refuses to start without
one), that is also a clear `LLMError("config", ...)` at startup, never a
crash mid-conversation.

---

## The checklist

Work through this in order. Do not skip step 5.

### 1. Fill in `server/config.json`

Only the `llm` block and, if you want a model/mode picker, the top-level
`modes` array change. Nothing else in the file is yours to edit.

```jsonc
"llm": {
  "enabled": true,                 // false keeps the stub, useful while working
  "use_openai_api": false,         // true = send via the `openai` package -- see above
  "endpoint": "http://llm.internal.example:8000/v1/chat/completions",
  "model": "the-model-name",       // the default; used when the app sends no model
  "models": ["the-model-name", "a-second-model"],  // optional; powers the app's picker
  "api_key": "",                   // leave EMPTY -- see below
  "api_key_env": "LLM_API_KEY",    // the key is read from this env var
  "temperature": 0.7,
  "max_tokens": 1024,
  "connect_timeout": 10,
  "read_timeout": 120,
  "max_retries": 3,
  "backoff_seconds": 1.0,
  "verify_tls": true,
  "extra_headers": {}
}
```

`endpoint` is the **full URL including the path**, not a base URL. The client
does not append `/v1/chat/completions` for you.

`models` is optional. Omit it and the client always uses `model`, exactly as
before the picker existed. List it and `load_config()` normalises it so
`model` is always included even if you forgot to list it there too
(`server/main.py`, the `models` block right after `llm.setdefault(...)`) --
the picker always has at least one valid choice. The app never invents a
model name of its own; it only offers what this list advertises (see
"Model and mode picker" below), and `resolve_model()` drops anything the
request sends that isn't in this list rather than forwarding it and getting
a 404 back from the provider.

**The list is refreshed from the provider at every server start.**
`refresh_models()` (`server/main.py`) calls `client.list_models()`, a single
`GET` to `<endpoint base>/models` -- `.../v1/chat/completions` becomes
`.../v1/models` -- expecting the OpenAI shape
`{"object": "list", "data": [{"id": "...", "object": "model", ...}]}`. On
success the ids replace `llm.models` in memory (so the heartbeat advertises
them) and in `config.json` (only `llm.models` / `llm.model` are rewritten;
the file is re-read, never dumped from the resolved config). A default `model`
the provider no longer lists is replaced by the first available one. Any
failure -- unreachable, non-200, wrong shape, empty list -- is logged and the
configured list is kept; it never stops the server starting. Two optional
keys: `"models_endpoint"` (full URL, `LLMClient` only) for an API laid out
differently, and `"discover_models": false` to keep a hand-curated list.

**Never commit a key.** Leave `api_key` empty and set the environment variable
named by `api_key_env`; `make_client()` reads it at startup. A key in
`config.json` is a key in the repository.

### 2. Edit `build_payload(messages, model=None)`

`messages` arrives as exactly this, always, with the system prompt first:

```python
[{"role": "system"|"user"|"assistant", "content": "..."}, ...]
```

Return the dict to be POSTed as JSON. Common shapes are in "Worked examples"
below. Reshape `messages` here if your API wants something else -- this is the
right and only place for it.

`model` is the per-request override from the picker (see below); the default
implementation does `"model": model or self.model`. If your API names the
field differently, keep that fallback pattern -- `model` is `None` on the
vast majority of calls (a client that never touches the picker) and the
configured default must still apply.

### 3. Edit `extract_text(payload)`

`payload` is the parsed JSON response body. Return the reply **as a string**.

If the shape is not what you expect, `raise LLMError("bad_response", detail)`.
Do not return `""` and do not return `None`. An empty assistant turn gets
stored in the context and then re-sent on every later turn, so one bad parse
quietly corrupts the whole conversation.

### 4. Edit `build_headers()` only if the auth scheme differs

The default is `Authorization: Bearer <key>`. If your API wants
`api-key: <key>` (Azure) or `X-API-Key`, change it here. If it only needs an
extra static header, use `extra_headers` in the config instead and leave the
code alone.

### 5. Add tests that pin the real shape

In `tests/test_llm_client.py` there is a `FakeLLM` server you script with
canned responses. Add at least:

- one test that asserts `build_payload` produces the exact body your API
  documents (assert on the parsed dict, not on a JSON string);
- one test that feeds a **real captured response body** from your API through
  `extract_text` and asserts the text comes out;
- one test that feeds a malformed body and asserts `LLMError` with kind
  `bad_response`.

Without these, the next person to touch the file has no way to know what the
API actually looks like.

### 6. Run the suite

```
python -m unittest discover -s tests
```

All tests must pass, including the ones you did not write.

### 7. Verify against the real endpoint

```
python server/main.py          # in one terminal
python app/main.py             # in another
```

The status dot in the sidebar must read **online** and the LLM label must say
`configured`, not `stub`. Send a prompt and confirm a real answer comes back.

---

## Model and mode picker

Two independent per-request choices the app can offer, both sourced from
`server/config.json` and both resolved server-side -- the app only ever sends
a *name*, never a value it invented.

**Models** come from `llm.models` (above). **Modes** pair a name with a
system prompt, in a top-level `modes` array (sibling of `llm`, not inside
it):

```jsonc
"modes": [
  {"name": "Default", "system_prompt": "Be concise."},
  {"name": "Code", "system_prompt": "You are a programming assistant. ..."}
]
```

No `modes` array means one mode gets built from `system_prompt`
(`_normalise_modes()` in `server/main.py`), so a config with no modes behaves
exactly as it did before modes existed.

**Why the prompt text never leaves the server:** the request carries
`{"model": "...", "mode": "..."}` -- names only (`.github/skills/
message-contract/SKILL.md`). If the app sent the prompt text itself, it could
inject anything into context window 2. `resolve_mode()` looks the name up in
`config["modes"]` and falls back to the first entry for an unknown name
(a stale app build asking for a since-renamed mode must still get a working
prompt, not an empty system message).

**The mode is sticky, not per-call:** `handle_request()` writes the resolved
prompt onto `context["system_prompt"]` before `store.append()`, because the
system prompt is part of context window 2 -- switching mode mid-session has
to change what every later turn in that session sees, not just answer the
one turn differently and forget.

**Publishing the lists:** both ride the heartbeat (`write_heartbeat()`),
not a second file -- the app already polls `queue/server.status.json`, and a
list the server publishes there can never drift from the config it validates
incoming requests against a moment later.

---

## Invariants

These are load-bearing. Breaking one produces a bug that shows up much later
and far from its cause.

| Rule | Why |
|---|---|
| `complete()` returns a non-empty string or raises | An empty reply is stored as an assistant turn and re-sent forever |
| `complete_with_tools()` returns text, tool calls, or both -- never neither | Same reason; `parse_reply()` raises `empty_reply`, which the Code loop asks again once (with a nudge) before failing |
| A tool call goes back in the next request exactly as the provider sent it | Providers attach their own fields (Gemini's thought signatures) and reject a request that drops them |
| Never retry a read timeout | It doubles the user's wait for the same likely outcome; the model being slow is not a transient fault |
| Never retry 4xx except 429 | The request is wrong; sending it again three times just makes it wrong three more times |
| `user_message()` text only, in the chat window | `detail` can contain the endpoint, response bodies, and internal hostnames |
| The API key never reaches a log or the UI | `_redact()` handles the response path; do not print `self.api_key` |
| The client stays stateless | Context window 2 is owned by `ContextStore`. A client that remembers turns means two things decide what the model sees |
| `make_client()` returns `None`, never raises, when unconfigured | A fresh clone must still run end-to-end against the stub |
| `resolve_model()`/`resolve_mode()` never forward an unrecognised name | An unknown model is a 404 the user can't act on; an unknown mode must still get a working system prompt |
| A mode's `system_prompt` never crosses the queue, only its `name` does | The app must not be able to inject arbitrary text into context window 2 |
| `openai`/`httpx2` are imported only inside `OpenAIClient`, never at module load | `use_openai_api: false` (the default) must run with nothing beyond `pywebview` installed |
| `OpenAIClient` is built with the SDK's own `max_retries=0` | One retry loop, one backoff policy, one `MAX_RETRY_AFTER` cap -- not two uncoordinated ones |

---

## Worked examples

### OpenAI-compatible (vLLM, LM Studio, TGI, LiteLLM, Azure OpenAI)

This is the default already in the file. If your API speaks this, **change
nothing** in step 2 and step 3.

```jsonc
// POST body
{"model": "...", "messages": [...], "temperature": 0.7,
 "max_tokens": 1024, "stream": false}

// response
{"choices": [{"message": {"role": "assistant", "content": "the reply"}}]}
```

### Ollama (`/api/chat`)

```python
def build_payload(self, messages):
    return {
        "model": self.model,
        "messages": messages,
        "stream": False,
        "options": {
            "temperature": self.temperature,
            "num_predict": self.max_tokens,
        },
    }

def extract_text(self, payload):
    text = (payload.get("message") or {}).get("content")
    if not isinstance(text, str) or not text.strip():
        raise LLMError("bad_response", f"unexpected shape: {_shape(payload)}")
    return text
```

### Single-prompt API (no roles)

When the API takes one flat string, flatten here -- never in the caller. The
caller must keep passing structured messages so the context store stays the
one place that decides what the model sees.

```python
def build_payload(self, messages):
    system = next((m["content"] for m in messages if m["role"] == "system"), "")
    turns = [m for m in messages if m["role"] != "system"]
    body = "\n\n".join(f"{m['role'].title()}: {m['content']}" for m in turns)
    return {
        "model": self.model,
        "prompt": f"{system}\n\n{body}\n\nAssistant:",
        "max_tokens": self.max_tokens,
        "temperature": self.temperature,
    }

def extract_text(self, payload):
    text = payload.get("output") or payload.get("generated_text")
    if not isinstance(text, str) or not text.strip():
        raise LLMError("bad_response", f"unexpected shape: {_shape(payload)}")
    return text.strip()
```

### Anthropic-style (system is a top-level field)

```python
def build_payload(self, messages):
    system = next((m["content"] for m in messages if m["role"] == "system"), "")
    return {
        "model": self.model,
        "system": system,
        "messages": [m for m in messages if m["role"] != "system"],
        "max_tokens": self.max_tokens,
        "temperature": self.temperature,
    }

def extract_text(self, payload):
    parts = payload.get("content") or []
    text = "".join(p.get("text", "") for p in parts if p.get("type") == "text")
    if not text.strip():
        raise LLMError("bad_response", f"unexpected shape: {_shape(payload)}")
    return text
```

---

## Error kinds

`LLMError(kind, detail, status=None)`. The kind selects what the user sees;
`detail` is for the server log only.

| kind | Raised when | Retried? |
|---|---|---|
| `config` | endpoint missing or scheme unsupported | no (startup fails) |
| `network` | cannot connect, connect timeout, transport error | **yes** |
| `timeout` | connected, but no reply within `read_timeout` | **no** |
| `auth` | 401, 403 | no |
| `rate_limit` | 429 | yes, honouring `Retry-After` (capped at 30s) |
| `server` | 5xx and anything unclassified | yes |
| `request` | 400, 404, 405, 415, 422 | no |
| `bad_response` | body is not JSON, or not the expected shape | no |
| `empty_reply` | a tool-call reply with neither text nor a tool call (`parse_reply`). Gemini's thinking models send this when their hidden reasoning uses up `llm.max_tokens` -- keep that generous (16384) | no (the Code loop asks again once) |
| `refused` | available for a content-filter refusal, if your API signals one | no |

Add a kind by adding an entry to `LLMError.USER_MESSAGES`. A kind with no entry
falls back to the generic server message, which is safe but unhelpful.

---

## Already handled -- do not rebuild

| Concern | Where |
|---|---|
| Which messages the model sees, token budget, compaction | `server/context_store.py` |
| Turning reply text into typed UI blocks | `server/blocks.py` |
| Writing the error response the UI renders | `server/main.py`, `blocks.error_blocks()` |
| Not storing a failed call as an assistant turn | `server/main.py`, `handle_request()` |
| Reporting context usage to the UI | `server/main.py`, `_usage()` |
| Telling the app the server is alive | `server/main.py`, `write_heartbeat()` |

If a change seems to need one of these, say so before editing -- it means the
API has a requirement the current design did not anticipate.

## Out of scope

**Streaming.** The queue is one file in, one file out; a token stream has no
representation in it. `stream: false` is deliberate. Adding streaming means
changing the message contract, the queue, and the front end, and is a separate
piece of work.

---

## Tool calls (Code mode)

Both clients have a second entry point beside `complete()`:

```python
reply = client.complete_with_tools(messages, tools, model=None)
# {"text": "...",                       may be "" when the model only calls tools
#  "tool_calls": [{"id", "name",
#                  "arguments": dict | None,   None = the model wrote bad JSON
#                  "raw_arguments": str}],
#  "assistant_message": {...}}           append to messages as-is
for call in reply["tool_calls"]:
    messages.append(client.tool_result_message(call, result_text))
```

- `tools` is a list of OpenAI function definitions, `[{"type": "function",
  "function": {"name", "description", "parameters"}}]`. They go out with
  `"tool_choice": "auto"`. `complete()` never sends `tools`, so Chat turns
  are byte-for-byte what they were.
- **Same retry policy, same error kinds.** `LLMClient._send()` and
  `OpenAIClient._create()` are the one retry loop each client has; both
  entry points go through it.
- `parse_reply()` (module level, shared) reads either client's reply. A reply
  with neither text nor tool calls is `empty_reply`, the tool-call
  equivalent of "never return an empty string".
- **`assistant_message` echoes the provider's tool calls unchanged.** Gemini
  attaches a thought signature to each call and rejects the next request if
  it does not come back exactly as sent; other providers add their own
  fields. Only `role`, `content` and `tool_calls` are kept at the top level,
  and a missing call id is filled in (`call_<n>`) so the result can name it.
- Bad JSON arguments are **not** an exception. `arguments` is `None`, and the
  agent loop answers the call with an error so the model can try again.
- For a non-OpenAI API, `extract_reply()` and `tool_result_message()` are
  ADAPTER methods on `LLMClient`, next to `build_payload()`/`extract_text()`.
  `OpenAIClient` has no adapter, as before.

The intermediate messages (assistant tool calls, tool results) live only for
the length of one agent turn. They never go into `ContextStore` — see HANDOFF
Task 20.
