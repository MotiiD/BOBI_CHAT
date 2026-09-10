# Skill: LLM API

## When to load
Any task that wires BOBI-BOT to the real company LLM, or that touches
`server/llm_client.py`.

---

## Read this first

The HTTP client is **already written and tested** in `server/llm_client.py`:
connection handling, separate connect/read timeouts, retry with backoff,
`Retry-After`, error classification, key redaction, and the failure path that
refuses to poison the conversation context. 26 tests cover it against a real
local HTTP server (`tests/test_llm_client.py`).

What is **not** written is the request/response *shape*, because that is
described only in the local API document, which is not in this repo.

So the job is not "write an LLM client". The job is:

> Read the local API description. Change **two methods** so they match it.
> Add tests that pin the real shape. Do not touch anything else.

Anything beyond that is a change to working, tested code and needs a reason.

---

## The checklist

Work through this in order. Do not skip step 5.

### 1. Fill in `server/config.json`

Only the `llm` block changes. Nothing else in the file is yours to edit.

```jsonc
"llm": {
  "enabled": true,                 // false keeps the stub, useful while working
  "endpoint": "http://llm.internal.example:8000/v1/chat/completions",
  "model": "the-model-name",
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

**Never commit a key.** Leave `api_key` empty and set the environment variable
named by `api_key_env`; `make_client()` reads it at startup. A key in
`config.json` is a key in the repository.

### 2. Edit `build_payload(messages)`

`messages` arrives as exactly this, always, with the system prompt first:

```python
[{"role": "system"|"user"|"assistant", "content": "..."}, ...]
```

Return the dict to be POSTed as JSON. Common shapes are in "Worked examples"
below. Reshape `messages` here if your API wants something else -- this is the
right and only place for it.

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

## Invariants

These are load-bearing. Breaking one produces a bug that shows up much later
and far from its cause.

| Rule | Why |
|---|---|
| `complete()` returns a non-empty string or raises | An empty reply is stored as an assistant turn and re-sent forever |
| Never retry a read timeout | It doubles the user's wait for the same likely outcome; the model being slow is not a transient fault |
| Never retry 4xx except 429 | The request is wrong; sending it again three times just makes it wrong three more times |
| `user_message()` text only, in the chat window | `detail` can contain the endpoint, response bodies, and internal hostnames |
| The API key never reaches a log or the UI | `_redact()` handles the response path; do not print `self.api_key` |
| The client stays stateless | Context window 2 is owned by `ContextStore`. A client that remembers turns means two things decide what the model sees |
| `make_client()` returns `None`, never raises, when unconfigured | A fresh clone must still run end-to-end against the stub |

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

**Tool calls / function calling.** Same reason: the response contract has no
place to put a tool call, and nothing in the app would execute one.
