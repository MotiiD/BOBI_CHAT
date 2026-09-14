# Skill: Planning

## When to load
Any task that will touch more than one file, cross the app/server boundary,
change a message shape, add a config key, or that arrives as a feature request
rather than a bug with a failing test. Load it **before** opening the code you
intend to edit.

Skip it for a one-file fix with an obvious failing test. Write the test, fix
the code, done.

---

## The rule behind all of this

**A plan names the half, the rule, the test, and the proof, before any code
moves.**

This system is two programs that agree only through `contract/queue_io.py` and
the JSON on the wire. Most bugs that have cost real time here surfaced far
from their cause: a filename used as an address, a failed LLM call stored as an
assistant turn, an `--add-data` flag that didn't survive a custom
`--specpath`. Planning is how a change is checked against the standing rules
while it is still cheap to change.

The tasks in `HANDOFF.md` are the house format. Each one says what is being
changed, why, the options in order of preference, and a **Done when** that
points at a test. A plan for new work should read the same way.

---

## Step 0 — Baseline

```
git status                                # what is already in flight?
python -m unittest discover -s tests      # must be green; record the count
```

Uncommitted files in the tree are someone's in-progress work, not a blank
slate. Do not fold them into your plan and do not revert them. If your change
would collide with them, say so in the plan.

The test count is your baseline. A plan that ends with fewer tests than it
started with has deleted a pin, and needs to say which one and why.

---

## Step 1 — Which half?

| Change lives in | Touches | Load |
|---|---|---|
| App only | `app/` | design-directives if it renders blocks |
| Server only | `server/` | llm-api if it calls the model; folder-queue if it touches `queue/` |
| Both halves | a message shape or `contract/queue_io.py` | **message-contract**, and `tests/test_end_to_end.py` must change |
| Build or distribution | `.vscode/tasks.json`, PyInstaller | packaging |

"Both halves" is the expensive row. The halves import nothing from each other
except `contract/queue_io.py`, so a change that needs the app to know
something the server knows is a **contract change**, not a code change. It
goes on the wire as a name, never as a value (see the model/mode picker for
the pattern), and it gets a round-trip test.

---

## Step 2 — Which standing rules does it brush against?

Walk this table for every plan. Most changes touch none of these; the ones
that do are the ones that need a plan.

| Rule | The plan must say |
|---|---|
| Standard library only, PyWebview is the one dependency | If a dependency is wanted: **stop and ask the owner** before planning around it |
| Every JSON write is `.tmp` then `os.replace` | Which `queue_io` function does the write |
| Routing reads `client_id` / `request_id` from inside the JSON | That no filename is parsed for meaning |
| Every claimed request gets a response | What the error path writes when the new code raises |
| A failed LLM call is never stored as an assistant turn | Where the failure branch returns *before* the context store is touched |
| `textContent`, never `innerHTML` | Which block type carries the new content, or that a new block type is being added to **both** `server/blocks.py` and `renderBlock()` |
| History never crosses the queue | That the request still carries `session_id` + `prompt` and nothing from window 1 |
| Model and mode are names on the wire, never values | That the app sends a name and the server resolves it with a fallback |

If the task as stated **requires** breaking one of these, the plan stops
there. That is a conversation with the owner, not a step in the plan.

---

## Step 3 — The plan document

Write it before editing. Keep it under a screen. For a task that will outlive
the session, add it to `HANDOFF.md` as the next numbered task; otherwise it can
live in the conversation.

```
## Task N — <verb> <thing>

<Two or three sentences: what is wrong or missing, and why it matters. Name
the file and function where the change starts.>

Options, best first:
1. <preferred>  — <why>
2. <fallback>   — <what would force it>

Touches: <half>  |  Skills: <list>  |  Rules from Step 2: <list or "none">

Files, in the order they change:
- server/x.py      <what changes>
- tests/test_x.py  <which test pins it>
- app/web/app.js   <what changes>

### Done when
<A test name, or a command and its expected output. Not "works".>

### Out of scope
<What a reader might expect that this deliberately leaves alone.>
```

Rules for the document:

- **Files in the order they change.** Tests come before the code they pin
  where that is possible; contract before either half; server before app when
  a block type is added, because the app cannot render what nothing produces.
- **"Done when" is observable.** A test name, or a command with its expected
  output. If the existing tests already assert the behaviour, say so and name
  them; `tests/test_context.py` asserting budget *behaviour* rather than
  numbers is the model.
- **Options in order.** Where a choice exists, list it with the reason it is
  ranked where it is. The third option in HANDOFF Task 2, "leave the estimate
  and lower the budget", is a legitimate answer, and the plan should be able
  to say so.
- **Out of scope is not optional.** It is where the next person learns that
  the omission was deliberate.

---

## Step 4 — Sizing

A plan step is one commit. If a step needs more than five files or changes
both halves and a test in one go, split it: contract first, then the producer,
then the consumer, each green on its own.

A plan with more than about six steps is a project, not a task. Write the
first two steps in full and the rest as one line each; the later steps will
change once the first two land.

---

## Signals that the plan is wrong

Stop and re-plan, do not push through, when:

- The change needs the app to read `history/<session>.json` for something the
  server should know. Window 2 belongs to the server.
- A new field on the wire carries a value the server could look up by name.
- A test that pins behaviour fails and the fix is to edit the test. Read the
  test first; it is probably telling you something true.
- The block renderer needs to inspect text to decide how to draw it. The
  server decides block types.
- The plan has no "Done when", or its "Done when" is "the UI looks right".
  Run the app and name the thing you saw.

---

## Handing the plan to the agents

| Agent | Use it for |
|---|---|
| `explorer` | Step 1: "where does X happen?" before naming files |
| `worker` | Executing the plan, one step at a time |
| `reviewer` | Checking a finished step against the plan and the skills it named |
| `security-checker` | Any step in the "both halves" row, or that touches file paths |

Give the worker the plan document, not the task description. The plan already
names the files, the order, and the test; the task description does not.
