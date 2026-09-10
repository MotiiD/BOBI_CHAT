# BOBI-BOT — Handoff

**For the agent picking this up.** You have been given, or will be given, the
LLM API document that is only available on the local network. This file is the
work left to finish the project. Everything else is built and tested.

Do the tasks in order. Each one states what "done" means and how to prove it.
Do not start Task 2 before Task 1 passes.

---

## 0. Orientation — do this first, it is 15 minutes

```
python -m unittest discover -s tests      # 124 tests, must be green before you touch anything
python server/main.py                     # terminal 1
python app/main.py                        # terminal 2  (needs: pip install pywebview)
```

Read, in this order:

1. `README.md` — what the system is and the two context windows.
2. `.github/skills/llm-api/SKILL.md` — **the contract for Task 1.**
3. `.github/skills/message-contract/SKILL.md` — the JSON on the wire.
4. `.github/skills/folder-queue/SKILL.md` — why every write is a rename.

### Rules that are not yours to change

Breaking one of these produces a bug that surfaces far from its cause.

| Rule | Why |
|---|---|
| Standard library only; PyWebview is the single dependency | Ask the owner before adding a second one |
| Every JSON write is `.tmp` then `os.replace` | No half-written file is ever read |
| Routing reads `client_id` / `request_id` from **inside** the JSON | Filenames are a convenience, not an address |
| Every claimed request gets a response | A claimed request with no reply leaves the UI waiting forever |
| A failed LLM call is never stored as an assistant turn | It gets replayed to the model on every later turn as though it said it |
| `textContent`, never `innerHTML` | Block content is model output |
| History never crosses the queue | The server owns context window 2; the app must not get a vote |

If the API document forces you to break one of these, stop and say so. It means
the API has a requirement the design did not anticipate, and that is a
conversation, not a patch.

---

## Task 1 — Wire the real LLM  **[blocking; everything else waits on this]**

Right now `server/llm_client.py` has a complete, tested HTTP transport pointed
at nothing, and the server answers with a stub. The transport is done: connect
and read timeouts kept separate, retry with backoff, `Retry-After`, error
classification, key redaction. **Do not rewrite it.**

What is missing is only the request/response *shape*, which is what your API
document describes. It is isolated in two methods marked `ADAPTER`.

### Steps

1. **Read the API document and write down four things** before editing
   anything: the full URL including path, the auth header, the exact request
   body, and the exact success response body. Paste a real captured response
   into the test in step 5 — do not work from the document's example alone, they
   drift.

2. **`server/config.json`, `llm` block only.** Set `enabled`, `endpoint` (full
   URL, not a base), `model`, and the timeouts if the document states different
   ones. Leave `api_key` **empty** and set the env var named by `api_key_env`.
   A key in `config.json` is a key in the repo.

3. **`LLMClient.build_payload(messages)`** — return the body the document
   specifies. `messages` always arrives as
   `[{"role": "system"|"user"|"assistant", "content": str}, ...]` with the
   system message first. If the API wants a flat prompt string, flatten it
   *here*; never push that back onto the caller.

4. **`LLMClient.extract_text(payload)`** — return the reply as a string. If the
   shape is not what you expect, `raise LLMError("bad_response", detail)`.
   Never return `""` or `None`: an empty assistant turn is stored in the
   context and re-sent on every later turn, so one bad parse quietly corrupts
   the whole conversation.

5. **`LLMClient.build_headers()`** — only if the auth scheme is not
   `Authorization: Bearer`. If the API just needs an extra static header, put it
   in `llm.extra_headers` in the config and leave the code alone.

6. **Tests, in `tests/test_llm_client.py`.** There is a scriptable `FakeLLM`
   server already in the file. Add three:
   - `build_payload` produces the documented body (assert on the parsed dict);
   - a **real captured response body** goes through `extract_text` and the text
     comes out;
   - a malformed body raises `LLMError` with kind `bad_response`.

   Without these, the next person has no way to know what the API looks like.

7. `python -m unittest discover -s tests` — all 124 plus yours.

### Done when

- The suite is green.
- `python server/main.py` prints the endpoint, not
  `NOT CONFIGURED -- answering with the stub`.
- With the app open, the sidebar status reads **connected**, not
  **stub mode — no LLM**.
- A real answer comes back, and a second message in the same chat shows the
  model remembering the first (that proves context window 2 is being rehydrated
  and sent, not just that one call worked).

### Worked examples

`.github/skills/llm-api/SKILL.md` has ready-to-paste versions for
OpenAI-compatible, Ollama, Anthropic-style, and flat-prompt APIs. If your API
is OpenAI-compatible — vLLM, LM Studio, TGI, LiteLLM, Azure OpenAI all are —
steps 3 and 4 are **no change at all**, only the config.

---

## Task 2 — Swap in the real tokenizer

`estimate_tokens` in `server/context_store.py` guesses from character counts.
It is deliberately conservative and script-aware, but it is still a guess, and
it is the number the whole context budget is computed from. Guess low and the
API rejects the request; guess high and you waste window.

Replace the body of that one function. Options, best first:

1. The provider's own token-count endpoint, if the API document has one. Cache
   per message — do not call it once per compaction pass.
2. `tiktoken` for OpenAI-family models, if the owner approves a dependency.
   **Ask first**, the standard-library rule is real.
3. Leave the estimate and lower `context_budget_tokens` to buy headroom. This
   is a legitimate answer if neither of the above is available.

### Done when

`tests/test_context.py` still passes unchanged — those tests assert budget
*behaviour*, not specific numbers, so a better estimator must not break them.
If one fails, read it before editing it; it is probably telling you something
true.

---

## Task 3 — Real summarization on eviction

When turns fall out of the context budget, `_absorb_into_summary` in
`server/context_store.py` currently keeps a deterministic list of what the user
asked about. It preserves continuity cheaply, but it is not a summary.

Replace it with a real LLM call. Constraints, all load-bearing:

- **It runs inside the user's turn.** A slow summarization call is latency the
  user sees on an ordinary message. Bound it — a short timeout and a small
  `max_tokens`, and fall back to the current topic trail if it fails.
- **A failed summarization must not fail the message.** Catch `LLMError`, keep
  the deterministic trail, carry on.
- **The result must still fit `_summary_budget()`.** Feed it through
  `_trim_summary` regardless of what the model returns.
- **Do not recurse.** Summarizing must not itself trigger compaction.
- Ideally use a cheaper/faster model than the chat model, if the API offers one.

### Done when

`test_evicted_turns_are_summarized_not_dropped` and
`test_saturated_summary_keeps_the_recent_topics` still pass (inject a fake
summarizer in the test — do not make the suite need a network), and a long
conversation still answers questions about its own beginning.

---

## Task 4 — Look at the UI  **[nothing has ever rendered it]**

Be aware of this one. `app/web/` was written and syntax-checked, and the Python
bridge behind it has 34 tests, but **PyWebview is not installed in the
environment it was built in, so the interface has never actually been
displayed.** Expect small visual defects. There is no test that can catch them.

```
pip install pywebview
python app/main.py
```

Walk through and fix what looks wrong:

- [ ] Both themes (toggle top-right). Light is warm beige, not white.
- [ ] Send a message: user bubble, thinking pips with a live elapsed counter,
      then the reply.
- [ ] A reply containing a code fence: code block, language label, copy button.
- [ ] Stop the server, send a message, wait: error box with a working **Retry**.
- [ ] Sidebar: new chat, search, rename (pencil *or* double-click), delete.
- [ ] Composer: type past one line — it grows; past ~8 lines — it stops growing
      and *only then* shows a scrollbar, inset from the rounded border.
- [ ] Context meter in the top bar moves as the conversation grows.
- [ ] Status dot: connected / stub mode / server offline.
- [ ] Scroll up mid-conversation — the scroll-to-bottom hint appears and
      auto-scroll stops fighting you.
- [ ] Ctrl+N, Ctrl+K, Enter to send, Shift+Enter for a newline.

### Done when

Every box is ticked on a real window, and any fix you made is described in the
commit message. Do not "fix" something you have not seen misbehave.

---

## Task 5 — Cap prompt length

Nothing enforces a maximum prompt size. The context store truncates an
oversized message before it reaches the model, so the failure is graceful, but
the app will happily queue a 10 MB paste and write it to disk twice.

- Enforce in `Api.send_prompt` (`app/api.py`): refuse over a configured limit
  and return a reason the UI can show, rather than silently truncating.
- Mirror the check in `handle_request` (`server/main.py`). The app is the
  friendly check; the server is the real one. A second app instance, or a
  hand-dropped file in `queue/requests/`, must not be able to skip it.
- Put the limit in `server/config.json`. Derive the app's from it or duplicate
  it in `app/config.json` — but write down which is authoritative.

### Done when

A prompt over the limit is refused with a visible message, the file never
reaches the queue, and a hand-written oversized request file is also refused.

---

## Task 6 — Package both halves

`PROJECT-PLAN.md` calls for two `--onefile` PyInstaller executables. Not
started.

Watch for:

- **Paths.** Both halves resolve `config.json` relative to
  `os.path.dirname(os.path.abspath(__file__))`. Under PyInstaller that is the
  extraction temp directory, not the folder the exe sits in. Use
  `sys._MEIPASS` / `sys.executable` and test it — this is the classic way a
  bundled build reads a config that is not the one the user edited.
- **`app/web/`** must be bundled as data (`--add-data`).
- **`contract/queue_io.py`** is imported through a `sys.path.insert` at runtime.
  PyInstaller's static analysis will not see it; add it explicitly.
- The server already accepts a config path as `argv[1]` — use that in the
  launcher rather than inventing a second mechanism.

### Done when

Both exes run from a folder that has no Python installed, against a queue
directory the user chose, and the round trip works.

---

## Task 7 — Sweep responses for clients that no longer exist  *(optional)*

Each app deletes every response addressed to itself, including ones it is no
longer waiting for. But if an app instance is deleted — its `client_id` gone
with its `app/config.json` — replies addressed to it are never collected and
`queue/responses/` grows slowly forever.

Only that client may safely delete them, and it is gone. So this needs an age
rule, the same shape as `recover_orphans` in `server/main.py`: delete responses
older than some hours. Keep the age generous; an app that was closed for the
weekend should still get its answer back (`Api._is_unanswered` already handles
collecting it).

Low priority. It is a slow leak, not a bug.

---

## Definition of done for the whole project

- [ ] Tasks 1–6 complete, each by its own criteria above.
- [ ] `python -m unittest discover -s tests` green, including new tests for the
      real API shape.
- [ ] Two terminals, real model, a multi-turn conversation that demonstrably
      remembers earlier turns.
- [ ] Kill the server mid-answer: the app shows an error with a retry, and the
      restarted server does not reprocess or lose the request.
- [ ] No key in any committed file. `grep -ri "sk-\|api_key.*[A-Za-z0-9]\{20\}" .`
      comes back clean.

## What not to do

- **Do not put conversation history in a request.** It bloats the queue and
  hands the front end control of the model's context window.
- **Do not reintroduce a message-count cap** on the context. Twenty `hi`s is
  ~110 tokens and one pasted log is 60k; the count carries no information about
  what actually fits. This was already tried and reverted.
- **Do not add streaming** without agreement. One file in, one file out — a
  token stream has no representation in this contract, and adding it changes the
  message contract, the queue, and the front end at once.
- **Do not parse markdown in the front end.** The server sends typed blocks;
  the UI maps them to elements. That boundary is what keeps model output from
  becoming markup.
- **Do not rewrite `llm_client.py`'s transport** because the shape did not fit.
  Change the two adapter methods. If that is genuinely not enough, say why
  first.

## Where things live

| Question | File |
|---|---|
| What goes on the wire | `.github/skills/message-contract/SKILL.md` |
| How the queue is safe | `.github/skills/folder-queue/SKILL.md` |
| How to wire the LLM | `.github/skills/llm-api/SKILL.md` |
| What a block is and how it renders | `.github/skills/design-directives/SKILL.md` |
| Why the context is bounded the way it is | `README.md`, "Compaction budgets tokens" |
| The original plan and phases | `PROJECT-PLAN.md` |
