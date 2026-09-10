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

### `divider`
Horizontal rule. No properties beyond `type`. Renders as `<hr>`.

---

## Server-side block generation

`server/blocks.py` implements the parsed strategy. It recognises exactly four
markers, chosen because they are the ones models emit unprompted:

| Input | Block |
|---|---|
| ` ```lang ` fenced region | `code` with `language` |
| `#`, `##`, `###` at line start | `heading` with `level` |
| `---`, `***`, `___` alone on a line | `divider` |
| `> ` quoted region | `box`, style from the leading word |
| anything else | `text` |

Callout styles come from the first word of a quote: `note`/`info` → `info`,
`tip`/`success` → `success`, `warning`/`caution` → `warning`,
`danger`/`error` → `error`. A quote with no such word is `info`.

Deliberate omissions:

- **Lists are not a block type.** They survive as text with their bullets
  intact, which reads correctly with `pre-wrap`.
- **An unclosed code fence runs to the end of the reply.** A truncated answer
  ending mid-fence should still show its code as code.
- **Italic is not a span.** A single `*` or `_` appears too often in ordinary
  prose, paths and identifiers to promote to markup safely -- only `**bold**`
  and `` `code` `` are recognised.

---

## Inline spans

`text`, `heading` and `box` may carry a `spans` array alongside `content` --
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
- Boxes: tinted background plus a left border accent in the same hue. The
  border is what carries the meaning at a glance.
- Code: darker than the surrounding surface in both themes, monospace,
  horizontal scroll rather than wrapping -- wrapped code is misread code.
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
