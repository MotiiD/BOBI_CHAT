# Agents

Project-wide notes for agent tooling.

## Agent roster

| Agent | Access | Purpose |
|---|---|---|
| `explorer` | Read-only | Quick orientation, data-flow tracing, "where is X?" |
| `reviewer` | Read-only | Checks code against plan, contract, and skills |
| `security-checker` | Read-only | Security audit — injection, secrets, file safety |
| `worker` | Read-write | The only agent that creates or edits files |

**Three inspectors (read-only) + one worker (read-write).** An inspector can
never accidentally edit code.

## Running an agent

1. **Manual:** `@explorer how does the server claim a file?`
2. **Auto-delegated:** the main chat dispatches based on the agent's `description`
3. **Subagent:** "use the security-checker agent on the server, then summarize"

## Key skills (agents should follow these)

- **message-contract** — JSON shapes for requests/responses
- **folder-queue** — atomic write, claim-by-move, cleanup rules
- **llm-api** — LLM endpoint, timeout, retry, error handling, model/mode picker
- **design-directives** — how response blocks map to UI formatting, inline spans
- **packaging** — building the PyInstaller executables for `app/` and `server/`
- **planning** — how to write a task plan before editing: half, rules, files
  in order, "Done when" tied to a test

## Source of truth

`contract/queue_io.py` is the only module both halves import -- atomic write,
claim-by-move, and safe read. The message shapes themselves are enforced by
their producers (`app/api.py`, `server/main.py`) and pinned by the tests, not by
a schema module. Skills document intent; the code decides.

There is no `contract/messages.py`. Earlier drafts of the plan assumed one; it
was never needed, because both halves already agree through `queue_io` and the
end-to-end test.
