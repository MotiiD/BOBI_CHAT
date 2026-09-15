"""Context window 2: the Server <-> LLM conversation context.

This is deliberately SEPARATE from the app's display history (context window 1,
in history/<session_id>.json) because the two have different jobs:

  - The app's history is the verbatim transcript the user reads. It is never
    truncated and never contains a system prompt.
  - This context is the `messages` array we hand to the LLM. It is bounded by
    the model's TOKEN budget, it starts with a system prompt the user never
    sees, and older turns are summarized away as the conversation grows.

The server owns these files. The app never reads or writes them.

INVARIANT: after any append(), the stored context fits the budget. Compaction
is not something a caller has to remember to do.
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "contract")
)
from queue_io import atomic_write_json, read_json

# Per-message overhead in a chat API: role marker plus delimiters.
TOKENS_PER_MESSAGE = 4

# The running summary must not itself eat the window. It gets at most this
# fraction of the budget, and never more than MAX_SUMMARY_TOKENS in absolute
# terms. An absolute-only cap is a trap: 1500 characters is a rounding error
# in a 200k window but is 94% of a 400-token one.
SUMMARY_BUDGET_FRACTION = 0.25
MAX_SUMMARY_TOKENS = 400

# Evicting turns grows the summary, which shrinks the budget, which can force
# another eviction. Bounded because the summary cap makes the loop converge.
MAX_COMPACT_PASSES = 6


def estimate_tokens(text):
    """Rough token count.

    Deliberately conservative: over-estimating compacts slightly early, while
    under-estimating gets the whole request rejected by the API. Latin text
    runs about 4 characters per token, but Cyrillic, Hebrew and CJK pack far
    fewer characters into each token, so they are counted separately.

    This is the ONLY place that needs to change when the real LLM is wired up
    -- swap in the provider's tokenizer (tiktoken, or Anthropic's count_tokens
    endpoint) for exact numbers.
    """
    if not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    other_chars = len(text) - ascii_chars
    return int(ascii_chars / 4 + other_chars / 1.5) + 1


def _message_cost(message):
    return estimate_tokens(message["content"]) + TOKENS_PER_MESSAGE


def _first_line(text, limit=80):
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line[:limit] + ("..." if len(line) > limit else "")


class ContextStore:
    def __init__(
        self, context_dir, system_prompt, budget_tokens, reserve_output_tokens
    ):
        self.context_dir = context_dir
        self.system_prompt = system_prompt
        self.budget_tokens = budget_tokens
        self.reserve_output_tokens = reserve_output_tokens
        os.makedirs(context_dir, exist_ok=True)

    # -- Persistence --

    def _path(self, session_id):
        return os.path.join(self.context_dir, f"{session_id}.json")

    def load(self, session_id):
        """Return this session's LLM context, creating a fresh one if absent."""
        return read_json(self._path(session_id)) or {
            "session_id": session_id,
            "system_prompt": self.system_prompt,
            "summary": "",
            "messages": [],
            "dropped_count": 0,
        }

    def save(self, context):
        atomic_write_json(self._path(context["session_id"]), context)

    def append(self, context, role, content, request_id=None):
        """Add a message and immediately re-bound the context.

        The model's reply has to be budgeted too. Compacting only before the
        LLM call leaves the reply unaccounted for, so the stored context drifts
        past the budget one turn at a time and the overflow only shows up on
        the request after the one that caused it.

        `request_id` tags the message with the turn that produced it, which is
        what lets truncate_from() find a turn again later. It costs nothing at
        request time -- _message_cost() budgets `content` only -- and it is the
        only handle on a context message that survives compaction, since
        position shifts every time an older turn is evicted.
        """
        message = {"role": role, "content": content}
        if request_id:
            message["request_id"] = request_id
        context["messages"].append(message)
        self.compact(context)

    def truncate_from(self, context, request_id):
        """Drop the turn `request_id` produced, and everything after it.

        Editing a message halfway up a conversation has to unmake the future
        that grew out of it: the old wording, the answer it drew, and every
        exchange that followed were all downstream of a question the user is
        now asking differently. Leaving them in context window 2 would have the
        model answer the new wording while still remembering the old one and
        its own replies to it.

        Returns True if anything was dropped. False means the turn is no longer
        in the window at all -- it was evicted into the summary -- and the
        caller should carry on rather than fail: there is nothing downstream of
        a turn the model can no longer see.
        """
        if not request_id:
            return False
        messages = context["messages"]
        for index, message in enumerate(messages):
            if message.get("request_id") == request_id:
                context["messages"] = messages[:index]
                return True
        return False

    # -- Budget --

    def _system_message(self, context):
        """The system prompt, with the running summary of evicted turns."""
        system = context.get("system_prompt") or self.system_prompt
        summary = context.get("summary", "")
        if summary:
            system += (
                f"\n\nEarlier in this conversation (summarized, "
                f"{context.get('dropped_count', 0)} turns omitted):\n{summary}"
            )
        return system

    def _summary_budget(self):
        """Tokens the running summary is allowed to occupy."""
        by_budget = int(self.budget_tokens * SUMMARY_BUDGET_FRACTION)
        return max(40, min(MAX_SUMMARY_TOKENS, by_budget))

    def _history_budget(self, context):
        """Tokens left for conversation history after fixed costs."""
        fixed = (
            estimate_tokens(self._system_message(context))
            + TOKENS_PER_MESSAGE
            + self.reserve_output_tokens
        )
        return self.budget_tokens - fixed

    def compact(self, context):
        """Evict oldest turns until the context fits the model's token budget.

        Message COUNT is the wrong unit. Twenty "hi"s is ~110 tokens -- capping
        there throws away 99.9% of a 200k window. Two pasted logs is only two
        messages but 60k tokens -- capping there comes far too late. So we
        budget tokens, and we reserve room for the model's reply.
        """
        for _ in range(MAX_COMPACT_PASSES):
            if not self._compact_once(context):
                return

    def _compact_once(self, context):
        """One eviction pass. Returns True if the budget must be recomputed."""
        messages = context["messages"]
        if not messages:
            return False

        available = self._history_budget(context)

        # A single message can exceed the whole budget on its own -- a pasted
        # log, say. Truncate it rather than evicting everything around it.
        newest = messages[-1]
        if available > 0 and _message_cost(newest) > available:
            newest["content"] = self._truncate(newest["content"], available)

        # Walk newest -> oldest, keeping whatever fits.
        kept, used = [], 0
        for message in reversed(messages):
            cost = _message_cost(message)
            if kept and used + cost > available:
                break
            kept.append(message)
            used += cost
        kept.reverse()

        # Most chat APIs reject a history that opens on an assistant turn.
        while len(kept) > 1 and kept[0]["role"] == "assistant":
            kept.pop(0)

        evicted = messages[: len(messages) - len(kept)]
        context["messages"] = kept
        if not evicted:
            return False

        # Eviction feeds the summary, which enlarges the system message and so
        # shrinks the history budget. Signal that another pass is needed.
        self._absorb_into_summary(context, evicted)
        return True

    def _truncate(self, text, budget):
        """Hard-truncate one oversized message to fit the budget."""
        marker = "\n...[truncated]"
        tokens = estimate_tokens(text)
        if tokens <= budget:
            return text
        ratio = max(budget - TOKENS_PER_MESSAGE, 1) / tokens
        cut = max(int(len(text) * ratio) - len(marker), 1)
        return text[:cut] + marker

    def _absorb_into_summary(self, context, evicted):
        """Fold evicted turns into a running summary.

        Dropping turns silently loses the thread -- the model forgets what the
        conversation was about. A production deployment summarizes with the LLM
        itself; until that is wired up we keep a deterministic topic trail,
        which costs nothing and preserves continuity.

        THIS is the method to replace with a real summarization call.
        """
        topics = [_first_line(m["content"]) for m in evicted if m["role"] == "user"]
        if topics:
            existing = context.get("summary", "")
            addition = "\n".join(f"- user asked: {t}" for t in topics)
            combined = (existing + "\n" + addition).strip() if existing else addition
            context["summary"] = self._trim_summary(combined)
        context["dropped_count"] = context.get("dropped_count", 0) + len(evicted)

    def _trim_summary(self, summary):
        """Keep the most recent entries; the oldest topics fall off the front."""
        cap = self._summary_budget()
        if estimate_tokens(summary) <= cap:
            return summary
        # Proportional first cut, then shave until it actually fits -- the
        # char/token ratio varies with script, so one pass is not enough.
        ratio = cap / estimate_tokens(summary)
        summary = summary[-max(int(len(summary) * ratio), 1) :]
        while summary and estimate_tokens(summary) > cap:
            summary = summary[len(summary) // 10 + 1 :]
        return "..." + summary if summary else ""

    # -- Output --

    def to_llm_messages(self, context):
        """Build the exact `messages` array to send to the LLM API."""
        return [
            {"role": "system", "content": self._system_message(context)}
        ] + context["messages"]

    def count_tokens(self, context):
        """Estimated tokens the next request will consume (excluding output)."""
        return sum(_message_cost(m) for m in self.to_llm_messages(context))

    def turn_count(self, context):
        return sum(1 for m in context["messages"] if m["role"] == "user")
