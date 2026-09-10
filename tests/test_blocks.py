"""Tests for the raw-text -> blocks parser.

The front-end renders blocks as plain text, so anything the parser fails to
recognise shows up as literal markdown in the chat window.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import blocks


def types(parsed):
    return [b["type"] for b in parsed]


class TestParse(unittest.TestCase):
    def test_plain_text_is_one_block(self):
        self.assertEqual(blocks.parse("just a sentence"), [
            {"type": "text", "content": "just a sentence"}
        ])

    def test_blank_lines_split_paragraphs(self):
        parsed = blocks.parse("first para\n\nsecond para")
        self.assertEqual(types(parsed), ["text", "text"])
        self.assertEqual(parsed[1]["content"], "second para")

    def test_single_newlines_stay_inside_one_paragraph(self):
        parsed = blocks.parse("line one\nline two")
        self.assertEqual(len(parsed), 1)
        self.assertIn("\n", parsed[0]["content"])

    def test_headings_carry_their_level(self):
        parsed = blocks.parse("# One\n\n## Two\n\n### Three")
        self.assertEqual(types(parsed), ["heading"] * 3)
        self.assertEqual([b["level"] for b in parsed], [1, 2, 3])

    def test_code_fence_keeps_language_and_indentation(self):
        source = "```python\ndef f():\n    return 1\n```"
        parsed = blocks.parse(source)
        self.assertEqual(types(parsed), ["code"])
        self.assertEqual(parsed[0]["language"], "python")
        self.assertIn("    return 1", parsed[0]["content"])

    def test_code_fence_without_language(self):
        parsed = blocks.parse("```\nraw\n```")
        self.assertEqual(parsed[0]["type"], "code")
        self.assertNotIn("language", parsed[0])

    def test_unclosed_fence_still_yields_the_code(self):
        # Models get truncated mid-block. Dropping it loses the answer.
        parsed = blocks.parse("here:\n\n```js\nconsole.log(1)")
        self.assertEqual(types(parsed), ["text", "code"])
        self.assertIn("console.log(1)", parsed[1]["content"])

    def test_markdown_inside_a_fence_is_not_reparsed(self):
        parsed = blocks.parse("```\n# not a heading\n---\n```")
        self.assertEqual(types(parsed), ["code"])
        self.assertIn("# not a heading", parsed[0]["content"])

    def test_divider(self):
        self.assertEqual(types(blocks.parse("a\n\n---\n\nb")), ["text", "divider", "text"])

    def test_quote_becomes_an_info_box(self):
        parsed = blocks.parse("> just so you know")
        self.assertEqual(parsed[0], {
            "type": "box", "content": "just so you know", "style": "info"
        })

    def test_quote_keyword_selects_the_style(self):
        self.assertEqual(blocks.parse("> warning: careful")[0]["style"], "warning")
        self.assertEqual(blocks.parse("> Error: it broke")[0]["style"], "error")
        self.assertEqual(blocks.parse("> tip: try this")[0]["style"], "success")

    def test_multiline_quote_is_one_box(self):
        parsed = blocks.parse("> line one\n> line two")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["content"], "line one\nline two")

    def test_fully_bold_paragraph(self):
        parsed = blocks.parse("**pay attention**")
        self.assertTrue(parsed[0]["bold"])
        self.assertEqual(parsed[0]["content"], "pay attention")

    def test_partially_bold_paragraph_is_left_alone(self):
        parsed = blocks.parse("**this** and **that**")
        self.assertNotIn("bold", parsed[0])

    def test_empty_input_never_returns_zero_blocks(self):
        # An empty blocks array renders as a blank bubble with no explanation.
        for value in ("", "   \n\n  ", None):
            self.assertEqual(len(blocks.parse(value)), 1)

    def test_non_ascii_passes_through(self):
        parsed = blocks.parse("שלום עולם")
        self.assertEqual(parsed[0]["content"], "שלום עולם")

    def test_mixed_document(self):
        source = (
            "## Result\n\nIt worked.\n\n```sh\nls -la\n```\n\n"
            "> note: rerun to confirm\n\n---\n\nDone."
        )
        self.assertEqual(
            types(blocks.parse(source)),
            ["heading", "text", "code", "box", "divider", "text"],
        )


class TestInlineSpans(unittest.TestCase):
    def test_partial_bold_becomes_spans(self):
        parsed = blocks.parse("**this** and **that**")
        self.assertEqual(
            parsed[0]["spans"],
            [
                {"text": "this", "bold": True},
                {"text": " and "},
                {"text": "that", "bold": True},
            ],
        )

    def test_content_stays_plain_text(self):
        # Copy, search and the sidebar preview all read `content`, so the
        # markers have to be gone from it even though styling survives.
        parsed = blocks.parse("run **now** please")
        self.assertEqual(parsed[0]["content"], "run now please")

    def test_inline_code_becomes_a_code_span(self):
        parsed = blocks.parse("try `git status` first")
        self.assertIn({"text": "git status", "code": True}, parsed[0]["spans"])

    def test_unstyled_text_has_no_spans(self):
        # An unstyled block keeps exactly the shape it had before spans existed.
        self.assertNotIn("spans", blocks.parse("nothing special here")[0])

    def test_headings_and_boxes_carry_spans_too(self):
        heading = blocks.parse("## A **bold** heading")[0]
        box = blocks.parse("> note: check **this**")[0]
        self.assertEqual(heading["content"], "A bold heading")
        self.assertIn({"text": "bold", "bold": True}, heading["spans"])
        self.assertIn({"text": "this", "bold": True}, box["spans"])

    def test_asterisks_inside_code_do_not_become_bold(self):
        parsed = blocks.parse("`a ** b` end")
        self.assertEqual(parsed[0]["spans"][0], {"text": "a ** b", "code": True})

    def test_lone_asterisks_are_left_alone(self):
        parsed = blocks.parse("2 * 3 * 4")
        self.assertEqual(parsed[0]["content"], "2 * 3 * 4")
        self.assertNotIn("spans", parsed[0])

    def test_rtl_text_keeps_its_styling(self):
        parsed = blocks.parse("שלום **עולם**")
        self.assertEqual(parsed[0]["content"], "שלום עולם")
        self.assertEqual(parsed[0]["spans"][-1], {"text": "עולם", "bold": True})


class TestErrorBlocks(unittest.TestCase):
    def test_error_is_a_red_box(self):
        self.assertEqual(
            blocks.error_blocks("it broke"),
            [{"type": "box", "content": "it broke", "style": "error"}],
        )


if __name__ == "__main__":
    unittest.main()
