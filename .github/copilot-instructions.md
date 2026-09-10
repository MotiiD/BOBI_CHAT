# BOBI-BOT — Copilot Instructions

## What this system is

Two separate Python programs that communicate through a folder-based message
queue. No web framework, no database, no broker.

1. **Chat app** (`app/`) — A PyWebview window with an HTML/JS/CSS UI. Writes
   request JSON into `queue/requests/`, polls `queue/responses/` for replies,
   and renders the typed `blocks` the server sends back.

2. **Server** (`server/`) — Watches `queue/requests/`. Claims each request by
   moving it to `queue/processing/`, rebuilds that session's LLM context, calls
   the LLM, parses the reply into blocks, and writes the response to
   `queue/responses/`.

## Stack

- **Language:** Python, both halves, standard library only.
- **One allowed dependency:** PyWebview. Ask before adding any other.
- **No shared package** — the halves import `contract/queue_io.py` and nothing
  else from each other.

## The queue

```
queue/
├── requests/            app writes here
├── processing/          server moves claimed requests here
├── responses/           server writes replies here
└── server.status.json   server heartbeat
```

## Two context windows

The single most important structural fact. They are not the same object.

| | Window 1 | Window 2 |
|---|---|---|
| Owner | App | Server |
| Content | Verbatim transcript the user reads | The `messages` array sent to the LLM |
| Bounded | No | Yes — token budget, compacted |
| System prompt | No | Yes |
| File | `history/<session_id>.json` | `server/context/<session_id>.json` |

Requests carry `session_id` + `prompt` only. The server rehydrates window 2
itself. **History never crosses the queue.**

## Standing rules

- **Every JSON write goes to `.tmp` first, then `os.replace`.** No half-written
  file is ever read. Use `contract/queue_io.py`; do not hand-roll it.
- **Claiming is a rename into `processing/`.** The rename *is* the lock — it is
  atomic, so two workers cannot both claim a file.
- **Routing reads `client_id` and `request_id` from inside the JSON**, never
  from filenames. The app skips responses that are not its own and leaves them
  on disk.
- **Every claimed request gets a response**, even when handling crashes and
  even when the process is killed mid-request (`recover_orphans`). Otherwise
  the UI waits forever.
- **`textContent`, never `innerHTML`.** Model output reaches the DOM as text.
  The front end does not parse markdown; the server sends typed blocks.
- **A failed LLM call is never stored as an assistant turn.** It would be
  replayed to the model on every later turn as though it had said it.
- **Secrets come from the environment**, via `llm.api_key_env`. Never commit a
  key to `config.json`.

## Skills

Load the matching skill before working in that area:

- **message-contract** — request/response JSON, field names, routing, heartbeat
- **folder-queue** — atomic write, claim-by-move, cleanup
- **llm-api** — the two adapter methods to fill in, retry rules, error kinds
- **design-directives** — block types and how they render

## Tests

```
python -m unittest discover -s tests
```

124 tests, no network required. `tests/test_end_to_end.py` starts the real
server process against a temporary queue — if it passes, a fresh clone works.
