# Skill: Folder Queue

## When to load
Every task that reads from, writes to, or operates on `queue/requests/`,
`queue/processing/`, or `queue/responses/`.

---

## Queue layout

```
queue/
├── requests/            # app drops new request files here
├── processing/          # server moves a claimed request here while working
├── responses/           # server drops completed response files here
└── server.status.json   # server heartbeat (same atomic-write rule)
```

## Use the shared module

`contract/queue_io.py` implements every rule below and is imported by **both**
halves. Do not hand-roll queue I/O — call `atomic_write_json`, `read_json`,
`claim`, and `list_json`. The rules are written down here; the module is what
enforces them.

## Rules

### 1. Atomic writes — never expose a half-written file

**Writer (app writing a request, or server writing a response):**

1. Generate the JSON content in memory.
2. Write it to `<target_folder>/<request_id>.json.tmp`.
3. Flush and close the file handle.
4. **Atomically rename** `.tmp` → `.json` (`os.replace()` on Python).

A reader must **never** see a `.tmp` file — only completed `.json` files.

**Windows:** `os.replace` intermittently raises `PermissionError` when a virus
scanner or the search indexer briefly holds the target. The rename is still
atomic — it just needs another moment. `queue_io` retries 5 times with backoff.
This is not theoretical; it fired during development.

**Encoding:** always pass `encoding="utf-8"` explicitly. Windows defaults to a
locale codepage (cp1255, cp1252, ...), which corrupts non-ASCII prompts on
read-back. `queue_io` writes UTF-8 with `ensure_ascii=False`.

### 2. Claim by move — prevent double-processing

**Server claiming a request:**

1. List `queue/requests/` for `.json` files (ignore `.tmp`).
2. For each file, attempt `os.replace(requests/<id>.json, processing/<id>.json)`.
3. If the rename succeeds → this server instance owns the request.
4. If it raises `FileNotFoundError` → another instance already claimed it; skip.

This is the atomic lock. No separate lock files, no advisory locks.

### 3. Response matching

The server writes the response file with the **same `request_id`** as the
request, into `queue/responses/`, and copies `client_id` and `session_id`
straight back from the request.

The app matches on `client_id` **and** `request_id`, both read from inside the
JSON — never from the filename. A response whose `client_id` is not its own is
left untouched on disk: it is another instance's mail, and deleting it would
silently break that instance.

### 4. Cleanup policy

| File | Who deletes | When |
|---|---|---|
| `requests/<id>.json` | Server (via claim-move) | Moved to `processing/`, so it disappears from `requests/` |
| `processing/<id>.json` | Server | After successfully writing the response |
| `responses/<id>.json` | Frontend | After reading and rendering the response |

The server removes the claimed file in a `finally` block, so a handler that
raises still cleans up — and it writes an error response first, because a
claimed request with no reply leaves the app waiting on something that is never
coming.

**Crash recovery.** A hard kill (power loss, `kill -9`) between the claim and
the response leaves an orphan in `processing/` and an app waiting forever.
`recover_orphans()` runs on the server every couple of seconds and writes the
missing error response for any file in `processing/` older than
`stale_processing_seconds`, then removes it.

Two decisions in there worth keeping:

- **Answer, do not requeue.** A request that crashes the server on every
  attempt would be requeued forever. Answering it once ends the story.
- **Age is the only safe test.** A file young enough to still be in progress
  belongs to a live instance. The cutoff defaults to
  `read_timeout × (max_retries + 1) + 60s`, the longest a request can
  legitimately take.

The app covers the user-visible half independently: a request with no answer
after `request_timeout_seconds` expires client-side into an error with a retry
button, so the user is never left watching a spinner even if the server never
comes back at all.

### 5. Watching is polling

Both halves poll; neither uses a filesystem-notification library. `watchdog`
would be a second dependency, and the notification APIs are exactly the part of
the filesystem that behaves differently on every platform and over network
shares. Polling a directory twice a second is free at this scale and behaves
identically everywhere.

- **App:** polls `queue/responses/` every 100 ms (`POLL_MS` in `app/web/app.js`).
- **Server:** polls `queue/requests/` every 100 ms (`POLL_INTERVAL` in
  `server/main.py`). Both were 500 ms originally; lowered once it was clear a
  plain `os.listdir()` at this scale is nowhere near the cost that mattered --
  the LLM call itself dominates every turn's latency by orders of magnitude.
- `list_json` returns only `.json` files, so `.tmp`, `.gitkeep` and anything
  else in the folder are ignored for free.

### 6. Concurrency

The atomic-rename pattern supports multiple server instances. Each instance
races to claim; exactly one wins per file. No additional coordination needed.

## Anti-patterns

- **Do not** read a file while another process may still be writing it —
  only read `.json`, never `.tmp`.
- **Do not** use `open()` + `write()` directly into the target folder —
  always write `.tmp` first.
- **Do not** delete a request file from `requests/` — always move it.
- **Do not** hold a file handle open longer than the write + flush + close
  sequence.
