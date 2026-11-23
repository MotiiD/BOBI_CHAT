"""Files sent with one turn, folded into the user message the model sees.

The app sends `attachments: [{name, size, text}]` beside the prompt (see the
message-contract skill). Here they become part of that turn's user message in
context window 2, so a later "and what does line 40 do?" still has the file in
front of the model until the turn is evicted like any other.

Each file is wrapped in a <file name="..."> tag rather than a code fence. A
`</file` inside the file itself is escaped, so nothing in a file -- a
downloaded log, someone else's code -- can end its wrapper early and pass
for text outside it.

The files of one turn share a slice of the context budget. Big ones are cut,
and both the model (in the tag) and the user (in a note under the answer) are
told how much was left out -- an answer about a file the model only half saw
is worse than one that says so.
"""

import re

from context_store import estimate_tokens

MAX_FILES = 10
MAX_NAME_LENGTH = 120

# "</file", and the near-misses a model might still read as one: "</ file",
# "< /file". Escaped by putting a backslash after the "<".
_CLOSING_TAG = re.compile(r"<(\s*/\s*file)", re.IGNORECASE)

# Of what is left after the reply is reserved, the most one turn's files may
# take. The rest is the conversation the files are being asked about.
ATTACHMENT_BUDGET_FRACTION = 0.5
MIN_ATTACHMENT_BUDGET = 200


def clean(attachments):
    """The well-formed entries of whatever a client sent. Never raises."""
    if not isinstance(attachments, list):
        return []
    files = []
    for item in attachments:
        if len(files) == MAX_FILES:
            break
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        name = str(item.get("name") or "")
        # Characters that could end the tag's attribute are dropped, so a
        # file name cannot pass for the end of the file.
        name = "".join(c for c in name if c.isprintable() and c not in '"<>')
        files.append({"name": name.strip()[:MAX_NAME_LENGTH] or "file.txt",
                      "text": item["text"]})
    return files


def budget_for(store):
    """Tokens one turn's attachments may take, from the store's own budget."""
    history = store.budget_tokens - store.reserve_output_tokens
    return max(int(history * ATTACHMENT_BUDGET_FRACTION), MIN_ATTACHMENT_BUDGET)


def _probe(text, budget):
    """A prefix of `text` long enough to tell whether it fits `budget`.

    estimate_tokens() counts at least a quarter of a token per character, so
    anything past budget * 4 characters cannot fit -- and walking all of a
    10 MB file character by character in Python, to keep a few thousand
    tokens of it, would hold up every other request in the queue.
    """
    return text[: max(budget, 0) * 4 + 4]


def _cost(text, budget):
    """Tokens `text` would cost, exactly up to `budget`; past it, some
    number above `budget`."""
    return estimate_tokens(_probe(text, budget))


def _fit(text, budget):
    """The longest start of `text` within `budget` tokens, preferring to end
    at a line break."""
    probe = _probe(text, budget)
    tokens = estimate_tokens(probe)
    if tokens <= budget and len(probe) == len(text):
        return text
    if budget <= 0:
        return ""
    text = probe
    cut = int(len(text) * budget / max(tokens, 1))
    while cut > 0 and estimate_tokens(text[:cut]) > budget:
        cut = int(cut * 0.9)
    line_end = text.rfind("\n", 0, cut)
    if line_end > cut * 0.8:
        cut = line_end
    return text[:cut]


def _allocate(files, budget):
    """Split the budget so small files are never cut to make room for one big
    one: smallest first, each taking at most an even share of what is left."""
    costs = [_cost(f["text"], budget) for f in files]
    shares = [0] * len(files)
    remaining = budget
    order = sorted(range(len(files)), key=lambda i: costs[i])
    for position, index in enumerate(order):
        share = remaining // (len(files) - position)
        shares[index] = min(costs[index], share)
        remaining -= shares[index]
    return shares


def render(prompt, attachments, budget_tokens):
    """The user message for this turn, and the names of files that were cut.

    With no usable attachments this is exactly `prompt`, so a turn without
    files reaches the model unchanged.
    """
    files = clean(attachments)
    if not files:
        return prompt, []

    parts, shortened = [prompt], []
    for file, share in zip(files, _allocate(files, budget_tokens)):
        text = file["text"]
        body = _fit(text, share)
        note = ""
        if len(body) < len(text):
            shortened.append(file["name"])
            note = f' truncated="showing the first {len(body)} of {len(text)} characters"'
        body = _CLOSING_TAG.sub(r"<\\\1", body)
        parts.append(f'<file name="{file["name"]}"{note}>\n{body}\n</file>')
    return "\n\n".join(parts), shortened


def shortened_note(names):
    """The block shown under the answer when files did not fit whole."""
    listed = ", ".join(names)
    return {
        "type": "box",
        "style": "info",
        "content": f"Only the beginning of {listed} fit in the model's context, "
        "so the answer is based on that part.",
    }
