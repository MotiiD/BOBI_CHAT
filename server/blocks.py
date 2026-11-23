"""Turn raw LLM text into the typed `blocks` array the UI renders.

The contract lives in the `design-directives` skill. The server is the only
place that decides block types, so the front-end never has to parse markdown --
it just renders what it is handed. That keeps the rendering rules in one
language instead of two.

Scope note: this handles BLOCK structure (fences, headings, rules, quotes,
lists, tables, paragraphs) plus a deliberately small set of INLINE styles
(`**bold**` and `` `code` ``), emitted as a `spans` array rather than as
markup.

The inline rule matters: the server never sends markup, only data. A span is
{"text": "...", "bold": true} -- the UI maps that to an element and sets
textContent, so a stray asterisk or an angle bracket in model output can never
become live markup. `content` always stays the plain-text version of the same
line, so copy, search and the sidebar preview are unaffected by styling.
"""

import re

FENCE = re.compile(r"^\s*(?:```|~~~)\s*([\w+.-]*)\s*$")
HEADING = re.compile(r"^(#{1,3})\s+(.*\S)\s*$")
DIVIDER = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
QUOTE = re.compile(r"^\s*>\s?(.*)$")

# `-`, `*`, `+` or `1.` / `1)` at line start. The indent decides nesting depth:
# models indent nested items by two or four spaces, so two spaces per level with
# a cap of two levels covers what they actually emit.
LIST_ITEM = re.compile(
    r"^(?P<indent>[ \t]*)(?P<marker>[-*+]|\d{1,3}[.)])[ \t]+(?P<text>.*\S)\s*$"
)
MAX_LIST_LEVEL = 2

# A pipe table is only a table when the line under the header is the
# `|---|---|` separator; a lone line with a pipe in it is just prose.
TABLE_SEPARATOR = re.compile(r"^\s*\|?[ \t]*:?-+:?[ \t]*(\|[ \t]*:?-+:?[ \t]*)+\|?\s*$")
# Split on pipes the model did not escape, so `\|` can appear inside a cell.
CELL_SPLIT = re.compile(r"(?<!\\)\|")

# A leading "warning:" style word promotes a quote to a coloured callout.
CALLOUT_STYLES = {
    "note": "info",
    "info": "info",
    "tip": "success",
    "success": "success",
    "warning": "warning",
    "caution": "warning",
    "danger": "error",
    "error": "error",
}
CALLOUT_PREFIX = re.compile(
    r"^\s*(?:\*\*)?(" + "|".join(CALLOUT_STYLES) + r")(?:\*\*)?\s*[:!]\s*(.*)$",
    re.IGNORECASE,
)


# Inline styles, matched in one pass so a `**` inside `code` cannot also match
# as bold. Italic is deliberately absent: a single * or _ appears too often in
# ordinary prose, paths and identifiers to promote to markup safely.
INLINE = re.compile(r"\*\*(?P<bold>\S(?:[^*]*\S)?)\*\*|`(?P<code>[^`\n]+)`")


def split_inline(text):
    """Split text into styled spans.

    Returns (plain_text, spans). `plain_text` is the text with the markers
    removed; `spans` is None when nothing was styled, so an unstyled block
    stays exactly the shape it has always been.
    """
    spans = []
    plain = []
    last = 0

    for match in INLINE.finditer(text):
        if match.start() > last:
            lead = text[last : match.start()]
            spans.append({"text": lead})
            plain.append(lead)

        if match.group("bold") is not None:
            body, style = match.group("bold"), "bold"
        else:
            body, style = match.group("code"), "code"
        spans.append({"text": body, style: True})
        plain.append(body)
        last = match.end()

    if not spans:
        return text, None
    if last < len(text):
        tail = text[last:]
        spans.append({"text": tail})
        plain.append(tail)
    return "".join(plain), spans


def _styled(block, content):
    """Attach inline spans to a block, keeping `content` as plain text."""
    plain, spans = split_inline(content)
    block["content"] = plain
    if spans:
        block["spans"] = spans
    return block


def text_block(content, bold=False):
    block = {"type": "text", "content": content}
    if bold:
        block["bold"] = True
    return block


def error_blocks(message):
    """The single block a failed turn renders as."""
    return [{"type": "box", "content": message, "style": "error"}]


# -- Code mode --
#
# Two block types only the agent loop (server/agent.py) produces. Like every
# other block they are data, rendered with textContent: a tool's output is
# file contents and command output, and must never become markup.

TOOL_OUTPUT_SHOWN = 4_000      # characters of a tool's output kept for display


def tool_block(name, summary, ok, output=""):
    """One step the model took: which tool, what it did, and what came back.
    `content` is the one-line summary, so a renderer that does not know this
    type still shows something sensible."""
    output = str(output or "")
    if len(output) > TOOL_OUTPUT_SHOWN:
        output = output[:TOOL_OUTPUT_SHOWN] + f"\n...[{len(output) - TOOL_OUTPUT_SHOWN} more characters]"
    return {"type": "tool", "name": name, "content": summary, "ok": bool(ok), "output": output}


def approval_block(card, call_id, resume_of):
    """A change waiting for the user's Allow or Deny.

    `card` is tools.preview()'s: title, kind ("diff" / "command"), body, and
    sometimes a note. `call_id` and `resume_of` are what the app sends back
    with the decision (message-contract skill, "Resuming a Code turn").
    """
    block = {
        "type": "approval",
        "content": card["title"],
        "kind": card["kind"],
        "body": card["body"],
        "call_id": call_id,
        "resume_of": resume_of,
    }
    if card.get("note"):
        block["note"] = card["note"]
    return block


def parse(raw):
    """Split raw model output into blocks. Always returns at least one block."""
    if not raw or not raw.strip():
        return [text_block("(the model returned nothing)")]

    blocks = []
    paragraph = []
    lines = raw.replace("\r\n", "\n").split("\n")
    index = 0

    def flush():
        if paragraph:
            blocks.append(_paragraph("\n".join(paragraph).strip()))
            paragraph.clear()

    while index < len(lines):
        line = lines[index]

        fence = FENCE.match(line)
        if fence:
            flush()
            index, block = _read_fence(lines, index, fence.group(1))
            blocks.append(block)
            continue

        heading = HEADING.match(line)
        if heading:
            flush()
            blocks.append(
                _styled(
                    {"type": "heading", "level": len(heading.group(1))},
                    heading.group(2),
                )
            )
            index += 1
            continue

        if DIVIDER.match(line):
            flush()
            blocks.append({"type": "divider"})
            index += 1
            continue

        if QUOTE.match(line):
            flush()
            index, block = _read_quote(lines, index)
            blocks.append(block)
            continue

        if _is_table_header(lines, index):
            flush()
            index, block = _read_table(lines, index)
            blocks.append(block)
            continue

        if LIST_ITEM.match(line):
            flush()
            index, block = _read_list(lines, index)
            blocks.append(block)
            continue

        if not line.strip():
            flush()
            index += 1
            continue

        paragraph.append(line)
        index += 1

    flush()
    return blocks or [text_block(raw.strip())]


def _read_fence(lines, index, language):
    """Consume a fenced code block. An unclosed fence runs to end of text --
    models truncate mid-block often enough that dropping it would be worse."""
    body = []
    index += 1
    while index < len(lines) and not FENCE.match(lines[index]):
        body.append(lines[index])
        index += 1
    index += 1  # step over the closing fence (or past the end)

    block = {"type": "code", "content": "\n".join(body).rstrip()}
    if language:
        block["language"] = language.lower()
    return index, block


def _read_quote(lines, index):
    """Consume consecutive `>` lines into one box block."""
    body = []
    while index < len(lines):
        match = QUOTE.match(lines[index])
        if not match:
            break
        body.append(match.group(1))
        index += 1

    content = "\n".join(body).strip()
    style = "info"
    callout = CALLOUT_PREFIX.match(content)
    if callout:
        style = CALLOUT_STYLES[callout.group(1).lower()]
        content = callout.group(2).strip() or content
    return index, _styled({"type": "box", "style": style}, content)


def _read_list(lines, index):
    """Consume a run of list items into one `list` block.

    Items are collected raw and styled at the end: a wrapped item is folded
    into the line above it first, so `**bold**` split across two source lines
    still becomes one span instead of two stray asterisks.
    """
    raw_items = []          # [level, raw text]
    ordered = None
    end = index             # last position that is definitely part of the list
    blank = False

    while index < len(lines):
        line = lines[index]
        match = LIST_ITEM.match(line)

        if match:
            numbered = match.group("marker")[-1] in ".)"
            indent = match.group("indent").expandtabs(2)
            if ordered is None:
                ordered = numbered
            elif numbered != ordered and not indent:
                # "1." after "-" is a different list, not a stray item in this
                # one; hand the position back so parse() opens a new block.
                break
            raw_items.append([min(len(indent) // 2, MAX_LIST_LEVEL), match.group("text")])
            index += 1
            end = index
            blank = False
            continue

        # A blank line does not end the list -- models write loose lists with a
        # gap between items. It ends only if what follows is not another item.
        if not line.strip():
            blank = True
            index += 1
            continue

        # An indented line that is not itself an item wraps the item above it.
        if raw_items and not blank and line[:1] in (" ", "\t"):
            raw_items[-1][1] += " " + line.strip()
            index += 1
            end = index
            continue

        break

    items = [_styled({"level": level}, text) for level, text in raw_items]
    block = {
        "type": "list",
        "ordered": bool(ordered),
        "items": items,
        # `content` is what plain_text() reads for search and the sidebar
        # preview, so every block type has to carry one.
        "content": " ".join(item["content"] for item in items),
    }
    return end, block


def _is_table_header(lines, index):
    return (
        "|" in lines[index]
        and index + 1 < len(lines)
        and TABLE_SEPARATOR.match(lines[index + 1])
    )


def _split_row(line):
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [cell.strip().replace("\\|", "|") for cell in CELL_SPLIT.split(line)]


def _read_table(lines, index):
    """Consume a pipe table into one `table` block.

    Rows are padded and trimmed to the header's width: a model that drops a
    cell should still render a rectangular grid rather than a ragged one.
    """
    head = [_styled({}, cell) for cell in _split_row(lines[index])]
    width = len(head)
    index += 2  # the header row and the `|---|` separator under it

    rows = []
    while index < len(lines) and lines[index].strip() and "|" in lines[index]:
        cells = [_styled({}, cell) for cell in _split_row(lines[index])]
        cells = (cells + [_styled({}, "") for _ in range(width)])[:width]
        rows.append(cells)
        index += 1

    every_cell = head + [cell for row in rows for cell in row]
    block = {
        "type": "table",
        "head": head,
        "rows": rows,
        "content": " ".join(cell["content"] for cell in every_cell if cell["content"]),
    }
    return index, block


def _paragraph(content):
    """A paragraph that is entirely bold becomes a bold text block; anything
    else keeps its inline styling as spans."""
    stripped = content.strip()
    if (
        len(stripped) > 4
        and stripped.startswith("**")
        and stripped.endswith("**")
        and "**" not in stripped[2:-2]
    ):
        return text_block(stripped[2:-2].strip(), bold=True)
    return _styled({"type": "text"}, content)
