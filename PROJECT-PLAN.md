# Chatbot + LLM Server — Project Plan

A two-part desktop system connected by a folder-based message queue, built with
GitHub Copilot as the agent tooling and Python on both halves.

---

## 1. What we're building

**Two separate programs that talk through folders:**

1. **Chatbot front-end** — an `.exe` with a web-based chat UI. Takes a user
   prompt, wraps it into a request JSON `{session_id, prompt, ...}`, and drops it
   into a **requests** folder. Then it watches a **responses** folder and, when a
   response for *its* session appears, renders it in the UI using the design
   directives (bold, "put this in a box", etc.).

2. **Server / watcher** — continuously watches the requests folder. When a new
   request appears, it claims it, calls the **company's local LLM** over its API,
   waits for the answer, then writes a response JSON — response text **plus**
   display/design metadata — into the responses folder for the chatbot to pick up.

The two folders act as a simple message queue between the two halves. The design
metadata is a small formatting spec the front-end knows how to render.

---

## 2. Stack decisions

| Concern | Decision | Why |
|---|---|---|
| Front-end | **Python + PyWebview**, bundled with **PyInstaller `--onefile`** | Wraps an HTML/JS/CSS chat UI in a native window; ships as a single exe |
| Server / watcher | **Python**, bundled with **PyInstaller `--onefile`** | You already work in Python; single-exe deploy |
| Message contract | **Shared Python module** (`contract/messages.py`) imported by both halves | The contract becomes *code both sides use*, so it can't drift structurally |
| Agent tooling | **GitHub Copilot** | Uses the Agent Skills open standard + custom agents/subagents |

**Key payoff of one language:** because both halves are Python, the message
contract can be a shared module both import — not just a document. The skill
*documents* the contract; the shared code *enforces* it. Strongest possible
version of "must not drift."

> Node.js single-file is possible (Bun `compile`, Node SEA), but staying in
> Python for both halves is worth more than any Node advantage here.

---

## 3. Repository layout

```
chatbot-project/
├── .github/
│   ├── copilot-instructions.md         # "head" context file (facts only)
│   ├── skills/
│   │   ├── message-contract/SKILL.md    # keystone: the JSON shapes
│   │   ├── folder-queue/SKILL.md         # atomic write / claim / match / cleanup
│   │   ├── llm-api/SKILL.md              # how to call the company LLM
│   │   └── design-directives/SKILL.md    # how response blocks map to UI formatting
│   └── agents/
│       ├── explorer.agent.md             # read-only recon / quick orientation
│       ├── reviewer.agent.md             # checks a chunk vs plan + contract
│       ├── security-checker.agent.md     # read-only security pass
│       └── worker.agent.md               # general implementer (can edit)
├── contract/
│   └── messages.py                      # SHARED module: request/response models + validation
├── frontend/                             # PyWebview app + web UI (writes request, renders response)
├── server/                               # watcher (claims request, calls LLM, writes response)
├── queue/
│   ├── requests/                         # frontend writes here
│   ├── processing/                       # server moves a claimed request here (atomic claim)
│   └── responses/                        # server writes response here
└── AGENTS.md                             # optional; project-wide notes other tools also read
```

---

## 4. Configuration layers

### Head context file — `.github/copilot-instructions.md`
Facts only, kept short. What the system is, the two halves, the queue idea, the
stack ("Python + PyInstaller"), and a standing instruction: *always follow the
`message-contract` and `folder-queue` skills*. Split into nested context files
only if it grows too big.

### Skills (project-specific procedures — the real value)

1. **`message-contract`** — the request/response JSON shapes; points at
   `contract/messages.py` as the source of truth. Loads on every task that reads
   or writes a message.
2. **`folder-queue`** — the safety rules:
   - Write to a `.tmp` file, then **atomically rename** into place (no half-written
     JSON can ever be read).
   - Claim a request by **moving it to `processing/`** (prevents double-claiming).
   - Match a response back to a chat by `session_id` (+ `request_id`).
   - Who deletes processed files, and when.
3. **`llm-api`** — company LLM endpoint, auth, request body shape, and the part
   people forget: **timeout, retry policy, and the error response** to write so the
   frontend shows "something went wrong" instead of hanging forever.
4. **`design-directives`** — how the response `blocks` encode formatting
   (`{type: "box"}`, `bold: true`, ...) and how the frontend renders each type.

> **Generic skills (planning / code-review / QA):** don't hand-write these for a
> project this size. Install from `github/awesome-copilot` via `gh skill`, or skip
> them. The four skills above are where the value is.

### Agents (workers with their own isolated context)

| Agent | Tools | Role |
|---|---|---|
| `explorer` | `Read, Grep, Glob` (read-only) | Quick recon — "how does the server claim a file?" |
| `reviewer` | read-only | Checks a finished chunk against the plan + contract |
| `security-checker` | read-only | Security pass — injection, secrets, unsafe file handling |
| `worker` | *(omits `tools:`)* inherits all, incl. edit | The only agent that changes code |

**Three inspectors read-only, one worker read-write — that scoping is the whole
safety story.** An auto-delegated inspector can never accidentally edit code.

**How to run an agent (three ways, same file):**
- **Manual:** `@security-checker check server/queue.py`, or CLI
  `copilot --agent security-checker --prompt "..."`
- **Auto-delegated:** the main chat dispatches it when a task matches the agent's
  `description` (the most important line — it's the trigger).
- **Ask the main chat:** "use the security-checker agent on the server, then
  summarize." The agent runs as a **subagent** in its own context; only the
  summary returns.

---

## 5. Build order (phased — each phase testable in isolation)

### Phase 0 — Skeleton & config
Create the repo, the `.github/` config files, and the empty `queue/` folders.
Write `copilot-instructions.md`.

### Phase 1 — The seam (contract + queue)  ← highest leverage
Write `contract/messages.py` (shared models) + the `message-contract` and
`folder-queue` skills. Prove it with a tiny script: write a fake request to
`requests/`, have a stub reader claim it and drop a fake response in `responses/`.
No apps yet — just the interface, tested.

### Phase 2 — Server
Build the watcher against the contract. Call the LLM via the `llm-api` skill, but
**stub the LLM first** (return canned text) so you can test the full loop before
wiring the real endpoint.

### Phase 3 — Front-end
Build the PyWebview UI: write a request, watch for your session's response, render
it via `design-directives`. Test against a **hand-written response JSON** before
connecting to the live server.

### Phase 4 — Integrate & package
Wire both halves end-to-end through the real queue, swap in the real LLM, then
`pyinstaller --onefile` each into its exe.

**Throughout:** a format-on-write hook (black / ruff for Python); run
`security-checker` + `reviewer` between chunks.

> The pattern: because Phase 1 pins the interface, the server tests without a UI
> and the frontend tests without a server.

---

## 6. First concrete step

Create the repo skeleton, then write `contract/messages.py` + the
`message-contract` skill together — everything downstream hangs off it.

**Open question to pin the contract down:** what does one user turn look like?
A single prompt in, and a response that's a list of formatted blocks out — or is
there more to a session (history, multiple messages)?
