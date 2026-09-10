# BOBI-BOT — Handoff

**For the agent picking this up.** Tasks 1, 4 and 6 below are done — the LLM
is wired, the UI has been run and fixed, both halves package into
executables. What's left is Tasks 2, 3, 5 and the optional Task 7. Each task
still states what "done" means and how to prove it.

---

## 0. Orientation — do this first, it is 15 minutes

```
python -m unittest discover -s tests      # 141 tests, must be green before you touch anything
python server/main.py                     # terminal 1
python app/main.py                        # terminal 2  (needs: pip install pywebview)
```

Read, in this order:

1. `README.md` — what the system is and the two context windows.
2. `.github/skills/message-contract/SKILL.md` — the JSON on the wire,
   including the model/mode fields.
3. `.github/skills/folder-queue/SKILL.md` — why every write is a rename.
4. `.github/skills/llm-api/SKILL.md` — how the LLM is wired, and the
   model/mode picker.
5. `.github/skills/design-directives/SKILL.md` — block types and inline spans.
6. `.github/skills/packaging/SKILL.md` — before touching the PyInstaller
   builds or `.vscode/tasks.json`.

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

## Task 1 — Wire the real LLM ✅ Done

`server/config.json`'s `llm` block points at Gemini's OpenAI-compatible
endpoint (`generativelanguage.googleapis.com/v1beta/openai/chat/completions`);
`build_payload`/`extract_text` in `server/llm_client.py` needed **no changes**
since that endpoint speaks the default OpenAI shape. The key lives in the
`LLM_API_KEY` environment variable, never in the config.

Since then, `llm.models` (a list) and a top-level `modes` array were added —
a model and mode picker in the app, both resolved server-side by name so the
app can never send a system prompt or model the server doesn't recognise. See
`.github/skills/llm-api/SKILL.md`, "Model and mode picker".

If you're pointing this at a *different* API later, the two `ADAPTER` methods
and the worked examples in that skill are still exactly where you'd start —
this task only closes out the "nothing is wired at all" state, not the
adapter mechanism itself.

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

## Task 4 — Look at the UI ✅ Done

PyWebview is installed, the window has been run and driven for real (not just
syntax-checked), and issues that only show up on a real screen got fixed:

- The `pywebviewready` race on startup (calling the API before the bridge
  attaches) — guarded in `app.js`.
- Native `<select>` popups rendering with the light UA palette on the dark
  theme — white text on a white popup, invisible on hover. Fixed with
  `color-scheme` on the theme blocks in `style.css`; see "Knowing what is
  going on" in `README.md` if this class of bug resurfaces on a new widget.
- Hebrew/RTL text: confirmed the data layer was already UTF-8-correct
  end-to-end, the actual bug was purely `dir` — fixed with `dir="auto"` on
  every element that can hold user or model text, and `border-inline-start`
  instead of `border-left` on callouts so the accent bar follows the text.

If you're extending the UI further — a new widget, a new native form control
— re-run this task's spirit: **look at it on a real window before calling it
done.** Type checking and the test suite verify code correctness, not that
something renders the way you think it does.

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

## Task 6 — Package both halves ✅ Done

Both build as `--onefile` PyInstaller executables. Full detail, including
every gotcha that cost real time getting here (a custom `--specpath` breaking
relative `--add-data`, PyInstaller not auto-adding the entry script's own
directory to its import path, the frozen-path split between `config.json`'s
location and a bundled asset's), is in
`.github/skills/packaging/SKILL.md` — read that before changing either build.

Build via VS Code (`Terminal → Run Task → PyInstaller: Build App` / `Build
Server` / `Build All`) or the commands in `README.md`, "Packaging".

### Still true, still worth knowing

- Each exe's `config.json` is copied in after the build, not bundled — it has
  to stay a real, editable, persistent file.
- Both exes want a file literally named `config.json` next to themselves, so
  they build into separate folders (`dist/app/`, `dist/server/`).
- Wherever the built folder is deployed, it has to sit as a sibling of
  `queue/` and `history/` for the relative paths in `config.json` to resolve.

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

- [x] Task 1 — real LLM wired.
- [x] Task 4 — UI run on a real window, defects fixed.
- [x] Task 6 — both halves package into executables.
- [ ] Task 2 — real tokenizer.
- [ ] Task 3 — real summarization on eviction.
- [ ] Task 5 — cap prompt length.
- [ ] Task 7 — sweep responses for dead clients *(optional)*.
- [x] `python -m unittest discover -s tests` green (141 tests).
- [x] Two terminals, real model, a multi-turn conversation that demonstrably
      remembers earlier turns.
- [x] Kill the server mid-answer: the app shows an error with a retry, and the
      restarted server does not reprocess or lose the request.
- [ ] No key in any committed file. `grep -ri "sk-\|api_key.*[A-Za-z0-9]\{20\}" .`
      comes back clean. *(True as of the last check — re-verify before any
      future commit that touches `config.json`.)*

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
| How to wire the LLM, the model/mode picker | `.github/skills/llm-api/SKILL.md` |
| What a block is, how it renders, inline spans | `.github/skills/design-directives/SKILL.md` |
| Building the executables, and why each flag is there | `.github/skills/packaging/SKILL.md` |
| Why the context is bounded the way it is | `README.md`, "Compaction budgets tokens" |
| The original plan and phases | `PROJECT-PLAN.md` |
