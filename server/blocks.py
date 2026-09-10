"""Turn raw LLM text into the typed `blocks` array the UI renders.

The contract lives in the `design-directives` skill. The server is the only
place that decides block types, so the front-end never has to parse markdown --
it just renders what it is handed. That keeps the rendering rules in one
language instead of two.

Scope note: this handles BLOCK structure (fences, headings, rules, quotes,
paragraphs) plus a deliberately small set of INLINE styles (`**bold**` and
`` `code` ``), emitted as a `spans` array rather than as markup.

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
