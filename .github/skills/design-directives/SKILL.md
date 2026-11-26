# Skill: Design Directives

## When to load
Every task that renders response blocks in the app, or that produces response
blocks on the server side.

---

## The rule behind all of this

**The server decides block types. The front end only renders them.**

The front end never parses markdown, never inspects text for backticks, and
never builds HTML from a string. It receives typed blocks and maps each one to
an element. That boundary is what keeps model output from becoming markup:
every block's text reaches the DOM through `textContent`, so a reply
containing `<script>` is displayed, not executed.

Producing blocks: `server/blocks.py` (`parse()` and `error_blocks()`).
Rendering blocks: `app/web/app.js` (`renderBlock()`).
Tests: `tests/test_blocks.py`.

---

## Block types

A response carries an ordered `blocks` array. The text field is always
`content` -- not `text`, not `value`.

### `text`
Plain paragraph.

| Property | Type | Default | Description |
|---|---|---|---|
| `content` | string | (required) | The text to display |
| `bold` | bool | `false` | Render the whole paragraph bold |
| `spans` | array | (none) | Inline styling; see [Inline spans](#inline-spans) below |

Renders as `<p>`, or `<p class="strong">` when `bold`. Newlines inside the
paragraph are preserved by CSS (`white-space: pre-wrap`), not by `<br>` tags.

### `heading`
Section heading.

| Property | Type | Default | Description |
|---|---|---|---|
| `content` | string | (required) | Heading text |
| `level` | int 1-3 | `2` | Maps to `h2`/`h3`/`h4` |
| `spans` | array | (none) | Inline styling; see [Inline spans](#inline-spans) below |

Level 1 renders as `<h2>`. The page already owns `<h1>`; a reply is not the
top-level heading of the document.

### `box`
Callout.

| Property | Type | Default | Description |
|---|---|---|---|
| `content` | string | (required) | The text inside the box |
| `style` | string | `"info"` | `info` / `success` / `warning` / `error` |
| `spans` | array | (none) | Inline styling; see [Inline spans](#inline-spans) below |

Renders as `<div class="box box-{style}">`. An unknown style falls back to
`info` rather than producing an unstyled box.

### `code`
Code block.

| Property | Type | Default | Description |
|---|---|---|---|
| `content` | string | (required) | The code, verbatim |
| `language` | string | `""` | Language hint from the fence |

Renders as `<pre><code>` inside a `.code-wrap` that carries a copy button and
the language label. **No syntax highlighter.** Every one of them either brings
a dependency or executes on model output, and the project runs on the standard
library plus PyWebview.

### `list`
Bulleted or numbered list.

| Property | Type | Default | Description |
|---|---|---|---|
| `items` | array | (required) | Items, each `{content, level, spans?}` |
| `ordered` | bool | `false` | Numbered when true, bulleted when false |
| `content` | string | (required) | Every item's text joined by spaces, for search |
| `items[].level` | int 0-2 | `0` | Nesting depth |

Items are **flat**, each carrying its own `level`; `renderList()` rebuilds the
nesting with a stack. A flat array cannot describe an impossible tree, so a
level that jumps from 0 to 2 degrades to one extra nesting instead of throwing.
Renders as `<ul class="md-list">` / `<ol class="md-list">`.

### `table`
Pipe table.

| Property | Type | Default | Description |
|---|---|---|---|
| `head` | array | `[]` | Header cells, each `{content, spans?}` |
| `rows` | array | `[]` | Rows of cells in the same shape |
| `content` | string | (required) | Every cell's text joined by spaces, for search |

Rows are padded and trimmed to the header's width by the parser, so the grid is
always rectangular. Renders as `<table class="md-table">` inside a
`.table-wrap` that scrolls horizontally — a wide table must not widen the
message column and take the prose around it sideways with it.

### `divider`
Horizontal rule. No properties beyond `type`. Renders as `<hr>`.

### `tool` (Code mode)
One step the agent took. Made by the APP (`code_runner.tool_block()`) when it
runs a tool, never parsed from model text and never sent by the server.

| Property | Type | Default | Meaning |
|---|---|---|---|
| `name` | string | (required) | The tool, e.g. `read_file` |
| `content` | string | (required) | One-line summary: "Read src/app.py, lines 1-120" |
| `ok` | bool | `true` | False for a failed or denied call |
| `output` | string | `""` | What the tool returned, cut to 4000 characters keeping its start AND its end (a command's error is printed last) |
| `call_id` | string | (none) | Which of the batch's calls this is |
| `running` | bool | (none) | A `run_command` still running: `output` is what it printed so far, updated about once a second |

Renders as a quiet one-line row, a ✓/✕ mark, the tool name in mono, then the
summary. With output it is a `<details class="tool-step">`, folded by default.
A turn can take a dozen steps; they are the working-out, not the answer. The
chat is redrawn on every update while tools run, so the page remembers which
steps the user opened (`openSteps`, keyed by request and call) and reopens
them. A `running` step is drawn open instead: a spinner, its live output kept
scrolled to the end, and a **Stop** button (`Api.stop_command`) that ends the
command now -- what it printed goes to the model and the batch carries on.

### `approval` (Code mode)
A change waiting for the user. Made by the APP
(`code_runner.approval_block()`) and appended to the reply whose tool calls
it is running, which then has status `needs_approval` (message-contract
skill, "Code turns: tool calls and results"). The file fingerprint and call
digest it is checked against stay in the message's `pending_card`, which the
page never receives.

| Property | Type | Default | Meaning |
|---|---|---|---|
| `content` | string | (required) | Title: "Edit src/app.py", "Run a command in demo" |
| `kind` | string | (required) | `diff` or `command` |
| `body` | string | (required) | The unified diff, or the exact command line |
| `note` | string | (none) | Extra facts: timeout, encoding or line-ending change |
| `call_id` | string | (required) | Which of the batch's calls this is |
| `decision` | string | (none) | Set by the app once answered: `allow` / `deny` |

The page updates a Code reply in place while its tools run: `poll_response()`
returns `update` objects carrying the whole changed message, and the page
replaces the message with the same `request_id` (`upsertMessage`).

Renders as a card in the warning hue, with the diff one coloured line per
element (`textContent` each) or the command in mono. **Deny** and **Allow**
(**Allow and run** for a command) appear only while it is the newest reply and
nothing is in flight. A decided card keeps its body, drops to a plain border,
and says Allowed / Denied. One that a newer message superseded says "Not
decided". Allow uses the success hue, not the accent: the accent stays on Send.

---

## Server-side block generation

`server/blocks.py` implements the parsed strategy. It recognises the markers
models emit unprompted, and nothing else:

| Input | Block |
|---|---|
| ` ```lang ` fenced region | `code` with `language` |
| `#`, `##`, `###` at line start | `heading` with `level` |
| `---`, `***`, `___` alone on a line | `divider` |
| `> ` quoted region | `box`, style from the leading word |
| `-`, `*`, `+`, `1.`, `1)` at line start | `list`, nesting from the indent |
| `\|` row over a `\|---\|` separator | `table` |
| anything else | `text` |

Callout styles come from the first word of a quote: `note`/`info` → `info`,
`tip`/`success` → `success`, `warning`/`caution` → `warning`,
`danger`/`error` → `error`. A quote with no such word is `info`.

List details worth knowing:

- **A blank line does not end a list.** Models write loose lists with a gap
  between the items; splitting there would restart an ordered list's numbering
  halfway down.
- **A changed marker starts a new list.** `1.` after `-` is a different list,
  not a stray item in the one above.
- **A wrapped line folds into the item above it.** The fold happens before
  inline styling, so a `**bold**` split across two source lines still becomes
  one span instead of two stray asterisks.

Deliberate omissions:

- **A line with a pipe in it is not a table** unless the line under it is the
  `|---|` separator. Prose contains pipes far more often than tables do.
- **An unclosed code fence runs to the end of the reply.** A truncated answer
  ending mid-fence should still show its code as code.
- **Italic is not a span.** A single `*` or `_` appears too often in ordinary
  prose, paths and identifiers to promote to markup safely -- only `**bold**`
  and `` `code` `` are recognised.

---

## Inline spans

`text`, `heading` and `box` -- and every list item and table cell -- may carry
a `spans` array alongside `content` --
inline styling as **data**, never markup. This is the one place the front end
is allowed to render something other than a flat string, and it stays safe
for the same reason blocks are: a span is `{"text": "...", "bold": true}` (or
`"code": true`), and the UI maps it straight to an element with `textContent`
set. There is no HTML anywhere in the pipeline for a stray `<script>` or
angle bracket to become live in.

```jsonc
{"type": "text",
 "content": "run now please",              // always the PLAIN text
 "spans": [{"text": "run "},
           {"text": "now", "bold": true},
           {"text": " please"}]}
```

`content` stays the plain-text version of the same line regardless of
styling, so copy, search, and the sidebar preview (`plain_text()` in
`app/api.py`) are unaffected. A block with no styling has no `spans` key at
all -- this is additive, not a replacement for the plain shape.

Produced by `split_inline()` in `server/blocks.py`, rendered by `fillStyled()`
in `app/web/app.js`. A paragraph that is *entirely* bold still collapses to
`{"type": "text", "content": "...", "bold": true}` with no `spans` -- that
shorthand predates spans and nothing depends on switching it over.

Asking the model to emit block JSON directly was considered and rejected: it
puts the UI contract inside the prompt, where a model that ignores the format
produces a broken screen instead of a plain paragraph.

---

## Rendering rules

1. **`textContent`, never `innerHTML`.** No exceptions. Block content is model
   output and may contain anything.
2. **Unknown block types render as text.** A server that gains a block type
   before the app does must degrade to readable, not to blank.
3. **A missing `content` renders as empty, not as `undefined`.**
4. Blocks render in array order with consistent vertical rhythm; spacing is
   the block's own margin, never a blank block used as a spacer.

---

## Visual language

- Dark by default, light available; both are CSS variable sets on
  `[data-theme]`. Never hard-code a colour in a rule that themes.
- **Both themes stack their surfaces in the same order**: sidebar below the
  page, `--bg-raised` above it, `--bg-code` below it. A theme that inverts one
  of those turns its cards into holes. Light keeps its page near 90% lightness
  and spends what is left of the near-white on the composer and table rows --
  a near-white canvas is glare no matter how good the text contrast is.
- **One reading column** (`--col`), shared by the transcript and the composer,
  so an answer and the box it was typed into line up on the same two edges.
  Answers set in `--reading` (15px) with a 1.7 line height; block sizes are in
  `em` so they scale with it rather than with the 14px chrome.
- The user's turn is a bubble against the end edge, the answer is unboxed body
  text. Only one of the two is a message *from* someone.
- Boxes: tinted background (`--tint-*`) plus a leading border accent in the
  same hue. The border is what carries the meaning at a glance.
- Code: a card with a header strip (language on the left, copy on the right)
  over a body that reads as a separate material from the page. Monospace,
  horizontal scroll rather than wrapping -- wrapped code is misread code.
- Motion is confirmation, not decoration: only the newest turn animates in,
  and `prefers-reduced-motion` drops all of it.
- One accent colour. It marks the send button, the active session, and focus
  rings, and nothing else.
- Errors are a box with `style: "error"`, never red body text.

---

## Extending block types

1. Emit it from `server/blocks.py` and add a case to `tests/test_blocks.py`.
2. Document it above with its properties and defaults.
3. Add a case to `renderBlock()` in `app/web/app.js` and style it.
4. Check `plain_text()` in `app/api.py` -- it flattens blocks for the sidebar
   preview and reads `content`, so a block using a different field is invisible
   to search.

Old sessions keep the blocks they were stored with, so a new type must not
change the meaning of an existing one. Add a type; do not repurpose one.
