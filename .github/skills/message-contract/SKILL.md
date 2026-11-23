# Skill: Message Contract

## When to load
Every task that reads, writes, validates, or references a request or response
message.

## Source of truth

There is no `messages.py`. The contract is enforced by the two places that
write it, and by the tests:

| Concern | Code |
|---|---|
| Atomic write / claim / read | `contract/queue_io.py` |
| Request producer | `app/api.py`, `Api.send_prompt()` |
| Response producer | `server/main.py`, `build_response()` |
| Response consumer | `app/api.py`, `Api.poll_response()` |
| Round-trip proof | `tests/test_end_to_end.py` |

This skill documents the *intent*. If it ever disagrees with the code, the code
wins and this document is the thing that is broken.

---

## Request shape

Written by the app into `queue/requests/{request_id}.json`.

```jsonc
{
  "request_id": "uuid-v4",       // unique per turn
  "client_id":  "uuid-v4",       // which app instance asked; echoed back
  "session_id": "uuid-v4",       // which conversation this turn belongs to
  "prompt":     "string",        // the user's message -- THIS TURN ONLY
  "model":      "string",        // optional; "" means the server's default
  "mode":       "string",        // optional; a mode NAME, never a prompt
  "edit_of":    "string",        // optional; a request_id this turn replaces
  "attachments": [               // optional; this turn's files, [] when none
    {"name": "notes.py", "size": 1234, "text": "file contents"}
  ],
  "agent":      "chat | code",   // optional; a NAME, "chat" when missing/unknown
  "workspace":  "C:\\path",      // optional; code only -- the folder it works in
  "created_at": "ISO-8601 UTC"   // "2024-01-01T00:00:00Z"
}
```

`agent` says what kind of session the turn belongs to. Every session is
created as one kind and stays it (`Api.new_session(kind)`). `workspace` is
sent only with `"agent": "code"` and is `""` otherwise. It is the one
**value** on the wire rather than a name: it names a folder on the machine
the desktop window runs on, chosen there with the system folder dialog. Three
things keep that safe:

- Only an `Api(code_mode=True)` sends it, and only `app/main.py`'s desktop
  window builds one. Web mode's Apis always send `"chat"` and `""`.
- `choose_folder`, `set_workspace` and `get_recent_folders` are not on
  `remote_server`'s allowlist.
- The server checks the path again (`tools.open_workspace`) before acting on
  it, and every tool is confined to it (`server/tools.py`).

There is no `history` field and there must never be one. See
[Session model](#session-model).

`attachments` is **this turn's content**, like `prompt` — the files the user
is sending now, never anything from earlier in the chat. Text and code files
only: the app refuses anything that is not UTF-8 / UTF-16 text or is over
10 MB (`Api.stage_attachment`), and sends at most 10 files and 20 MB per turn. The server
wraps each one as `<file name="...">` after the prompt in the turn's user
message (`server/attachments.py`), cut to share half of what is left of the
budget after the reply is reserved; a cut file gets a `truncated="..."`
attribute for the model and an info box under the answer for the user. A
missing field, a non-list, or malformed entries are ignored, never an error.

The app's transcript keeps only `{name, size}` per file. The text is kept
beside it in `history/<...>/attachments/<request_id>.json` so Retry and Edit
can send the same files again, and is deleted with the turn or the chat.

`edit_of` is the one field that reaches backwards. It names an **earlier
request_id in the same session** whose turn this one replaces, and the server
drops that turn and everything after it from context window 2 before adding
this one (`ContextStore.truncate_from`). Two things send it:

- **Editing a question** — the user rewords something said halfway up the
  conversation. Everything downstream was an answer to wording nobody is using
  any more, and the app throws away the same stretch of its own transcript, so
  the two windows stay in step.
- **Retrying a failed turn** — a failed LLM call keeps the user turn in context
  window 2 on purpose, so the question is not lost. Resending without
  `edit_of` would append it a second time and show the model the same question
  twice in a row.

It is still not history. The app names one of *its own* turns and gets no say
in what the model is shown beyond that. An unknown id truncates nothing and
must still be answered — the named turn has usually been evicted into the
summary, and nothing downstream of it is in the window either.

`model` and `mode` carry **names the server advertised**, never values the app
invented. The server validates both against its own config
(`resolve_model`, `resolve_mode`) and silently falls back when a name is
unknown — a stale app build must still get a working answer, and an unknown
model forwarded to the provider would come back as a 404 the user cannot act
on. `mode` is a name and not a system prompt on purpose: the prompt text lives
only in the server's config, so the front end can never inject anything into
context window 2.

## Response shape

Written by the server into `queue/responses/{request_id}.json`.

```jsonc
{
  "request_id": "uuid-v4",       // echoes the originating request
  "client_id":  "uuid-v4",       // echoed; the app rejects anything not its own
  "session_id": "uuid-v4",       // echoed, so the reply lands in the right chat
  "status":     "ok | error | needs_approval",  // see "Resuming a Code turn"
  "blocks": [                    // ordered display blocks; see design-directives
    {"type": "text", "content": "..."}
  ],
  "usage": {                     // may be {} on a crash response
    "context_tokens": 1234,      // what the next request will cost
    "budget_tokens":  8000,      // the configured ceiling
    "turns":          7,         // user turns still in the LLM context
    "dropped_turns":  2          // turns evicted into the summary so far
  },
  "created_at": "ISO-8601 UTC"
}
```

The timestamp field is `created_at` in **both** directions. Not `timestamp`,
not `ts`.

Block types and their properties are specified in the `design-directives`
skill. The text field on every block is `content`.

Prose blocks (`text`, `heading`, `box`) may also carry `spans` — inline styling
as data, never markup:

```jsonc
{"type": "text",
 "content": "run now please",              // always the PLAIN text
 "spans": [{"text": "run "},
           {"text": "now", "bold": true},  // or "code": true
           {"text": " please"}]}
```

`content` stays the plain-text version of the same line, so copy, search and
the sidebar preview are unaffected by styling, and a block with no styling has
no `spans` key at all. The UI maps each span to an element and sets
`textContent` — the server never sends markup, so a stray asterisk or angle
bracket in model output cannot become live markup.

## Resuming a Code turn

A Code turn (`"agent": "code"`) can need the user before it can finish:
`write_file`, `edit_file` and `run_command` only run after they say Allow.
The server cannot wait for a click — it is one loop serving every queue — so
it **pauses** the turn instead (`server/agent.py`):

1. It saves the turn to `server/context/<session_id>.agent.json` (the
   checkpoint) and answers with `"status": "needs_approval"`. The blocks are
   the steps so far, then one `approval` block:

   ```jsonc
   {"type": "approval",
    "content": "Edit src/app.py",        // title; the fallback text
    "kind": "diff | command",
    "body": "--- a/src/app.py\n+++ ...", // the exact change or command line
    "note": "...",                       // optional
    "call_id": "call_abc",               // which call this is
    "resume_of": "<request_id of THIS response>"}
   ```

   Steps the model took are `tool` blocks: `{"type": "tool", "name",
   "content": <one-line summary>, "ok", "output": <first 4000 chars>}`.

2. The app answers with a **resume request** (`Api.approve`): a new
   `request_id`, `"prompt": ""`, and

   ```jsonc
   "resume_of": "<the paused response's request_id>",
   "approval": {"call_id": "call_abc", "decision": "allow | deny"}
   ```

   It carries ids, never the change. The server runs only the call it saved
   and showed (`tools.run_approved` checks the call digest and that the file
   is unchanged), or tells the model it was denied. Then it continues the
   turn, which can end, fail, or pause again with a new `resume_of`.

3. A resume request that does not match the checkpoint gets an `error`
   response and changes nothing. That covers an old card, a second click, or
   a checkpoint already gone. A new ordinary message in the session abandons
   the paused turn.

On the app side the continuation is recorded as another bot message with
`"turn_of": <the user turn's request_id>`. That is how Retry and `_is_unanswered`
find the turn it belongs to. The decided card keeps `decision` and
`resume_request_id`.

Context window 2 stores only the user message and the final answer (plus a
`[Tools used this turn: ...]` line). Tool calls and results in between live in
the checkpoint while paused, and are dropped when the turn ends.

## File naming

- Request: `queue/requests/{request_id}.json`
- Claimed: `queue/processing/{request_id}.json` (renamed, not copied)
- Response: `queue/responses/{request_id}.json`

Filenames are a convenience for humans reading the folder. **Routing never
reads them.** `client_id` and `request_id` are taken from inside the JSON, so a
renamed or misnamed file cannot deliver a reply to the wrong window.

## Rules

1. `request_id`, `client_id` and `session_id` are UUID v4 strings.
2. `created_at` is ISO-8601 UTC, ending in `Z`.
3. `prompt` is a non-empty string. The app strips whitespace and refuses to
   send an empty prompt. The one exception is a resume request (it carries a
   decision, not words), whose `prompt` is `""`.
4. `blocks` is a non-empty list whenever `status` is `"ok"` or
   `"needs_approval"`; a `needs_approval` response ends in an `approval` block.
5. When `status` is `"error"`, `blocks` still contains at least one block, in
   user-facing language — never a stack trace, an endpoint, or a key.
6. **Every claimed request gets a response.** If handling crashes, the server
   still writes an error response (`_write_crash_response`). A claimed request
   with no reply leaves the UI waiting on something that is never coming.
7. The app never deletes a response addressed to another `client_id`. It is
   another instance's mail.
8. `edit_of` is `""` on an ordinary turn, and an unknown id is never an error.
   A missing key means the same thing — a request written by a build from
   before the field existed still has to be answered.

## Session model

**The request carries one turn, never history.** Conversation state lives in
two separate places, owned by different halves:

| Context | Owner | File | Bounded |
|---|---|---|---|
| Display transcript | App | `history/<session_id>.json` | No |
| LLM context | Server | `server/context/<session_id>.json` | Yes — compacted |

The server **rehydrates** the LLM context from its own store keyed by
`session_id`. Never put conversation history in a request: it would bloat the
queue, and it would let the front end dictate the model's context window.

## Identity

- `client_id` — per app **install folder** in app mode, generated once into
  `app/config.json`. In web mode it is the **profile id** instead: each profile
  is a separate client with its own history folder, and the routing rules below
  are exactly what keeps two people's replies apart. Nothing in this contract
  had to change to support them — a profile is just another client.
- `session_id` — per conversation
- `request_id` — per turn

## Heartbeat

Not part of the request/response contract, but it travels the same folder and
the same atomic-write rule. The server stamps `queue/server.status.json` every
two seconds:

```jsonc
{"status": "online",
 "pid": 1234,
 "llm": "configured | stub",   // whether a real endpoint is wired up
 "models": ["..."],            // what the model picker may offer
 "default_model": "string",    // which one it starts on
 "modes": ["..."],             // work-mode NAMES for the mode picker
 "updated_at": "ISO-8601 UTC"} // note: updated_at here, not created_at
```

The picker lists ride on the heartbeat rather than a second file: the app
already polls this one, and a list the server publishes cannot drift from the
config it validates incoming requests against. The app mirrors these lists and
never hard-codes its own, so it can only ever offer choices the server accepts.

The app calls the server **online if it looked alive within the last 15
seconds** (`HEARTBEAT_GOOD_WITHIN` in `app/api.py`), and goes offline only when

1. there is no status file at all, or
2. the file's own `status` is not `"online"` — an explicit goodbye beats any
   grace period, or
3. that window has passed *and* the file has not changed since.

Three deliberate properties:

- **Online is sticky.** The server stamps every two seconds, so a single late
  beat is not evidence of anything. Before the grace window, a long LLM call or
  a busy disk would flip the dot to red mid-conversation and then flip it back.
- **A changing file counts as alive whatever its timestamp says.** Two machines
  rarely agree about the clock, and a browser on a phone can read a heartbeat
  written this second as minutes old. The mtime does not depend on that
  agreement.
- **The first sighting of a file never grants life.** A killed server leaves its
  last heartbeat behind, and that file is also "new to us" the first time we
  look; only a file seen to *change* is a running server.

## Timeouts

The app gives up on a request after `request_timeout_seconds` (default 180) and
synthesises an error response locally. That value must stay larger than the
server's `read_timeout` plus its retries, or the app abandons requests that are
still legitimately in flight.

## Resolved decisions

- **Compaction** — context window 2 is bounded by a *token* budget, never a
  message count (`ContextStore.compact`). It reserves room for the reply, pins
  the system prompt, truncates a single oversized message, evicts oldest-first,
  and folds what it evicted into a running summary. Two things still swap out
  when the real LLM lands: `estimate_tokens` (use the provider's tokenizer) and
  `_absorb_into_summary` (use a real summarization call). Do **not** reintroduce
  a message-count cap — twenty `hi`s is ~110 tokens and one pasted log is 60k,
  so the count carries no information about what actually fits.
- **Streaming** — out of scope. One file in, one file out; a token stream has no
  representation in this contract.

## Open decisions

- **Max prompt length** — not enforced anywhere yet. The context store truncates
  an oversized message before it reaches the model, so the failure mode is
  graceful, but the app will happily queue a 10 MB paste.
- **Response cleanup for dead clients** — the app deletes every response
  addressed to *itself*, including ones it is no longer waiting for. Nothing
  sweeps responses addressed to a `client_id` that no longer exists; only that
  client may safely delete them, and it is gone.
