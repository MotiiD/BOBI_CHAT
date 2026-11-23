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


class TestLists(unittest.TestCase):
    def test_bullets_become_one_list_block(self):
        parsed = blocks.parse("- one\n- two\n- three")
        self.assertEqual(types(parsed), ["list"])
        self.assertFalse(parsed[0]["ordered"])
        self.assertEqual([i["content"] for i in parsed[0]["items"]], ["one", "two", "three"])

    def test_numbers_become_an_ordered_list(self):
        for source in ("1. one\n2. two", "1) one\n2) two"):
            parsed = blocks.parse(source)
            self.assertTrue(parsed[0]["ordered"], source)
            self.assertEqual(len(parsed[0]["items"]), 2)

    def test_indent_becomes_a_level(self):
        parsed = blocks.parse("- top\n  - nested\n    - deeper")
        self.assertEqual([i["level"] for i in parsed[0]["items"]], [0, 1, 2])

    def test_level_is_capped(self):
        parsed = blocks.parse("- top\n" + " " * 12 + "- very deep")
        self.assertEqual(parsed[0]["items"][1]["level"], blocks.MAX_LIST_LEVEL)

    def test_blank_line_between_items_keeps_one_list(self):
        # Models write loose lists; splitting on the gap would double the
        # bullets' spacing and restart the numbering.
        parsed = blocks.parse("1. one\n\n2. two\n\nafter")
        self.assertEqual(types(parsed), ["list", "text"])
        self.assertEqual(len(parsed[0]["items"]), 2)

    def test_switching_marker_starts_a_new_list(self):
        parsed = blocks.parse("- a\n- b\n1. c")
        self.assertEqual(types(parsed), ["list", "list"])
        self.assertEqual([b["ordered"] for b in parsed], [False, True])

    def test_wrapped_item_folds_into_the_one_above(self):
        parsed = blocks.parse("- a line that is **too**\n  long to fit")
        self.assertEqual(len(parsed[0]["items"]), 1)
        self.assertEqual(parsed[0]["items"][0]["content"], "a line that is too long to fit")
        self.assertIn({"text": "too", "bold": True}, parsed[0]["items"][0]["spans"])

    def test_items_carry_inline_spans(self):
        parsed = blocks.parse("- run `ls` first")
        self.assertIn({"text": "ls", "code": True}, parsed[0]["items"][0]["spans"])

    def test_list_carries_flat_content_for_search(self):
        # plain_text() in app/api.py reads `content`; a block without one is
        # invisible to search and to the sidebar preview.
        self.assertEqual(blocks.parse("- one\n- two")[0]["content"], "one two")

    def test_divider_is_not_a_list(self):
        self.assertEqual(types(blocks.parse("---")), ["divider"])

    def test_a_list_inside_a_fence_stays_code(self):
        self.assertEqual(types(blocks.parse("```\n- not a list\n```")), ["code"])


class TestTables(unittest.TestCase):
    SIMPLE = "| Flag | Meaning |\n|------|---------|\n| -x   | extra   |"

    def test_pipe_table_becomes_a_table_block(self):
        parsed = blocks.parse(self.SIMPLE)
        self.assertEqual(types(parsed), ["table"])
        self.assertEqual([c["content"] for c in parsed[0]["head"]], ["Flag", "Meaning"])
        self.assertEqual([c["content"] for c in parsed[0]["rows"][0]], ["-x", "extra"])

    def test_alignment_markers_are_accepted(self):
        parsed = blocks.parse("| a | b |\n|:--|--:|\n| 1 | 2 |")
        self.assertEqual(types(parsed), ["table"])

    def test_pipes_without_a_separator_stay_prose(self):
        # A single line with a pipe in it is far more often prose than a table.
        self.assertEqual(types(blocks.parse("choose a | b for the shell")), ["text"])

    def test_short_row_is_padded_to_the_header(self):
        parsed = blocks.parse("| a | b |\n|---|---|\n| 1 |")
        self.assertEqual([c["content"] for c in parsed[0]["rows"][0]], ["1", ""])

    def test_long_row_is_trimmed_to_the_header(self):
        parsed = blocks.parse("| a | b |\n|---|---|\n| 1 | 2 | 3 |")
        self.assertEqual(len(parsed[0]["rows"][0]), 2)

    def test_escaped_pipe_stays_inside_the_cell(self):
        parsed = blocks.parse("| a | b |\n|---|---|\n| x \\| y | 2 |")
        self.assertEqual(parsed[0]["rows"][0][0]["content"], "x | y")

    def test_cells_carry_inline_spans(self):
        parsed = blocks.parse("| a | b |\n|---|---|\n| `code` | **bold** |")
        self.assertIn({"text": "code", "code": True}, parsed[0]["rows"][0][0]["spans"])

    def test_table_ends_at_the_first_non_row(self):
        parsed = blocks.parse(self.SIMPLE + "\n\nafter the table")
        self.assertEqual(types(parsed), ["table", "text"])

    def test_table_carries_flat_content_for_search(self):
        self.assertEqual(blocks.parse(self.SIMPLE)[0]["content"], "Flag Meaning -x extra")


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


class TestCodeBlocks(unittest.TestCase):
    """The two block types the Code agent loop emits (design-directives)."""

    def test_a_tool_step(self):
        self.assertEqual(
            blocks.tool_block("read_file", "Read app.py", True, "1  x = 1"),
            {"type": "tool", "name": "read_file", "content": "Read app.py",
             "ok": True, "output": "1  x = 1"},
        )

    def test_tool_output_is_kept_short(self):
        block = blocks.tool_block("run_command", "Ran `x`", False, "y" * 10_000)
        self.assertLessEqual(len(block["output"]), blocks.TOOL_OUTPUT_SHOWN + 40)
        self.assertIn("more characters", block["output"])
        self.assertIs(block["ok"], False)

    def test_an_approval_card(self):
        card = {"title": "Edit a.py", "kind": "diff", "body": "-x\n+y", "fingerprint": "f", "call": "c"}
        block = blocks.approval_block(card, "call_1", "req_1")
        self.assertEqual(block, {"type": "approval", "content": "Edit a.py", "kind": "diff",
                                 "body": "-x\n+y", "call_id": "call_1", "resume_of": "req_1"})

    def test_the_card_never_carries_what_the_server_checks_against(self):
        # The fingerprint and call digest stay in the server's checkpoint; the
        # page only needs what to show and which ids to send back.
        card = {"title": "t", "kind": "command", "body": "ls", "note": "n",
                "fingerprint": "secret-ish", "call": "digest"}
        block = blocks.approval_block(card, "c", "r")
        self.assertEqual(block["note"], "n")
        self.assertNotIn("fingerprint", block)
        self.assertNotIn("call", block)

    def test_both_have_content_for_search_and_old_renderers(self):
        for block in (blocks.tool_block("list_dir", "Listed .", True),
                      blocks.approval_block({"title": "Run", "kind": "command", "body": "ls"}, "c", "r")):
            self.assertIsInstance(block["content"], str)
            self.assertTrue(block["content"])


if __name__ == "__main__":
    unittest.main()
