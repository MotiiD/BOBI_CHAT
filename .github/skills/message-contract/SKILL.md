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
  "environment": {               // code only: where the tools run, for the prompt
    "folder": "my-project",      //   the folder's NAME -- never its path
    "os":     "Windows 11",
    "shell":  "cmd.exe"
  },
  "created_at": "ISO-8601 UTC"   // "2024-01-01T00:00:00Z"
}
```

`agent` says what kind of session the turn belongs to. Every session is
created as one kind and stays it (`Api.new_session(kind)`).

A Code session works in a folder on the computer the desktop window runs on,
and **the tools run there, in the app** (`app/code_runner.py`,
`app/tools.py`) — the server may be on another computer, reading the queue
from a shared folder. So the folder's path never goes on the wire: the
request carries only `environment`, which the server puts into the Code
system prompt so the model knows the folder's name, the OS and the shell its
commands run in. The server sanitises each value (printable, ≤ 120 chars) and
falls back on anything missing.

- Only an `Api(code_mode=True)` sends `"agent": "code"`, and only
  `app/main.py`'s desktop window builds one. Web mode's Apis always send
  `"chat"` and no `environment`, and never run a tool.
- `choose_folder`, `set_workspace`, `get_recent_folders` and `approve` are not
  on `remote_server`'s allowlist.
- Every tool is confined to the chosen folder (`app/tools.py`).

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
  "status":     "ok | error | tool_calls",  // see "Code turns: tool calls and results"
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

## Code turns: tool calls and results

A Code turn (`"agent": "code"`) is the user's message, then as many rounds as
the model needs of "ask the model, run its tool calls", until it answers in
plain text. The server talks to the model; **the app runs the tools**, on the
computer whose folder they act on. Neither waits on the other: the server is
one loop serving every queue, so each round is a response and a request
(`server/agent.py`, `app/code_runner.py`):

1. The model asks for tools. The server saves the turn to
   `server/context/<session_id>.agent.json` (the checkpoint) and answers:

   ```jsonc
   {"status": "tool_calls",
    "blocks": [...],               // any text the model said alongside; may be []
    "tool_calls": [                // in the model's order
      {"id": "call_abc", "name": "read_file", "arguments": {"path": "a.py"}}
    ]}                             // arguments: null when the model sent bad JSON
   ```

2. The app runs them, in order, in a worker thread. Read-only tools
   (`list_dir`, `read_file`, `search`) just run. `write_file`, `edit_file`
   and `run_command` first show the user an approval card with the exact
   diff or command line (`tools.preview`), and run only after Allow
   (`tools.run_approved` checks it is the same call and the file is
   unchanged); Deny becomes a result telling the model it was denied. The
   cards, the steps and the waiting all happen in the app — window 1 only;
   nothing about them goes on the wire.

3. With every call answered, the app sends a **resume request**: a new
   `request_id`, `"prompt": ""`, `"agent": "code"`, and

   ```jsonc
   "resume_of": "<request_id of the tool_calls response>",
   "tool_results": [
     {"call_id": "call_abc", "ok": true, "output": "...", "summary": "Read a.py"}
   ]
   ```

   The server adds the results in the model's order (`output` capped at
   20,000 characters, `summary` at 200) and asks the model again. The turn
   can end, fail, or ask for more tools with a new `tool_calls` response.

4. A resume request whose `resume_of` is not what the checkpoint awaits, or
   whose call ids are not exactly the pending ones, gets an `error` response
   and changes nothing. That covers a repeat, results for an abandoned
   batch, or a checkpoint already gone. A new ordinary message in the session
   abandons the waiting turn on both sides.

5. **Stop never reaches the server**; the app just stops waiting and running
   tools. So when the next message finds a checkpoint (a turn still waiting
   on the app), the server closes that turn in context window 2 with an
   app-written assistant line: `[Stopped by the user before this request was
   finished. Tools that had already run: ... Do not continue it unless the
   user asks.]` (`agent._record_unfinished`, tagged with the stopped turn's
   request_id so an edit or Retry of it removes the line too). Without it the
   model saw the old question still unanswered and went back to it.

6. **A turn that fails or runs out of steps** is closed the same way. An LLM
   failure after tools ran stores `[This request stopped with an error before
   it was finished. Tools that had already run: ...]` (the error text itself
   never is -- the standing rule). At `agent.max_steps` the server makes one
   last call asking for a summary without tools, and the turn ends `ok` with
   that answer plus a `[Stopped after N steps -- the step limit ...]` line.
   An empty reply (`empty_reply`) is asked again once with a nudge first.
   Every Code LLM failure is also written to `server.log`: a server the app
   started has no console.

On the app side the batch lives on the `tool_calls` bot message itself while
it runs (`tool_calls`, `tool_results`, `pending_card`, `batch_folder` — saved
with the transcript, never sent to the page), with `status` `"tool_calls"`
(running) → `"needs_approval"` (a card is open) → `"tools_done"` (results
sent; the message keeps `resume_request_id`) or `"cancelled"` / `"error"`.
An app closed mid-batch carries on when it opens again — except that an
allowed call is marked `started` before it runs, and one found started with
no result is reported to the model as "outcome unknown", never run twice.
The batch runs in the folder its question was asked in (`batch_folder`),
whatever the chat points at by then. A `tool_calls` reply for a turn the user
has since moved on from (a newer question was sent) is recorded as
cancelled, and its tools are not run. Results name the folder, never its
path (`code_runner.hide_root`). The server's next answer is
recorded as another bot message with `"turn_of": <the user turn's
request_id>`, which is how Retry and `_is_unanswered` find the turn.

`poll_response()` also returns **updates** while the worker runs —
`{"update": true, "session_id", "request_id", "message", "pending_request_id"}`
— and a `tool_calls` reply comes back to the page with `pending_request_id`
so the chat stays busy. Updates are app-internal (Python to its own page);
they never touch the queue.

Context window 2 stores only the user message and the final answer (plus a
`[Tools used this turn: ...]` line). Tool calls and results in between live in
the checkpoint while the app works, and are dropped when the turn ends.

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
   send an empty prompt. The one exception is a resume request (it carries
   tool results, not words), whose `prompt` is `""`.
4. `blocks` is a non-empty list whenever `status` is `"ok"`. A `tool_calls`
   response may have `[]` (the model said nothing alongside its calls) and
   always has a non-empty `tool_calls` list.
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
