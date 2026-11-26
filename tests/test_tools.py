"""Tests for app/tools.py: the Code tools and the folder they are held to.

The tools run in the app, on the computer whose folder they act on; the
server only relays the model's calls (Task 23).

Confinement first, because it is the security boundary for every file tool:
nothing a model writes as a path may reach outside the workspace, however it
is spelled. Then each tool's behaviour, the approval split, the definitions
sent to the LLM, and the approval previews.
"""

import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import tools
from tools import ToolError, Workspace, open_workspace

WINDOWS = sys.platform == "win32"


def make_link(link, target):
    """A directory link the test can create without admin rights, or None."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return link
    except (OSError, NotImplementedError):
        pass
    if WINDOWS:
        try:
            import _winapi

            _winapi.CreateJunction(target, link)
            return link
        except (ImportError, OSError):
            pass
    return None


class ToolsTestCase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.root = os.path.join(self.base, "project")
        self.outside = os.path.join(self.base, "secret")
        os.makedirs(os.path.join(self.root, "src"))
        os.makedirs(self.outside)
        self.write("src/app.py", "import os\n\ndef main():\n    print('hello')\n")
        self.write("README.md", "# Project\nSome words.\n")
        with open(os.path.join(self.outside, "passwords.txt"), "w") as f:
            f.write("hunter2\n")
        self.ws = Workspace(self.root, secret_env=("LLM_API_KEY",))

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def write(self, rel, text, newline=""):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline=newline) as f:
            f.write(text)
        return path

    def read(self, rel):
        with open(os.path.join(self.root, rel), encoding="utf-8", newline="") as f:
            return f.read()

    def call(self, name, **arguments):
        """A call the way the agent loop makes it: read-only tools run, the
        rest are previewed and then run as if the user clicked Allow."""
        if not tools.needs_approval(name):
            return tools.run(self.ws, name, arguments)
        card = tools.preview(self.ws, name, arguments)
        if card["kind"] == "error":
            return tools.ToolResult(False, "Error: " + card["body"], card["body"])
        return tools.run_approved(self.ws, name, arguments, card)


class TestOpenWorkspace(ToolsTestCase):
    def test_a_real_folder(self):
        self.assertEqual(open_workspace(self.root).root, os.path.realpath(self.root))

    def test_missing_relative_or_empty_is_refused(self):
        for bad in ("", "   ", None, "project", os.path.join(self.base, "nope")):
            with self.assertRaises(ToolError, msg=repr(bad)):
                open_workspace(bad)

    def test_a_file_is_not_a_workspace(self):
        with self.assertRaises(ToolError):
            open_workspace(os.path.join(self.root, "README.md"))


class TestConfinement(ToolsTestCase):
    def assertRefused(self, path):
        with self.assertRaises(ToolError, msg=path):
            self.ws.resolve(path)
        result = self.call("read_file", path=path)
        self.assertFalse(result.ok, path)
        self.assertNotIn("hunter2", result.output)

    def test_inside_paths_resolve(self):
        self.assertEqual(self.ws.resolve("src/app.py"), os.path.realpath(os.path.join(self.root, "src", "app.py")))
        self.assertEqual(self.ws.resolve("."), self.ws.root)
        self.assertEqual(self.ws.resolve(""), self.ws.root)
        self.assertEqual(self.ws.resolve("src/../README.md"), os.path.realpath(os.path.join(self.root, "README.md")))

    def test_dot_dot_out_is_refused(self):
        self.assertRefused("../secret/passwords.txt")
        self.assertRefused("src/../../secret/passwords.txt")
        self.assertRefused("..")

    def test_an_absolute_path_elsewhere_is_refused(self):
        self.assertRefused(os.path.join(self.outside, "passwords.txt"))

    def test_an_absolute_path_inside_is_fine(self):
        self.assertTrue(self.call("read_file", path=os.path.join(self.root, "README.md")).ok)

    def test_a_sibling_with_the_same_prefix_is_outside(self):
        # "project-old" starts with "project"; a startswith() check would pass it.
        os.makedirs(self.root + "-old")
        with open(os.path.join(self.root + "-old", "x.txt"), "w") as f:
            f.write("hunter2")
        self.assertRefused(self.root + "-old/x.txt")
        self.assertRefused("../project-old/x.txt")

    def test_a_link_pointing_out_is_refused(self):
        link = make_link(os.path.join(self.root, "escape"), self.outside)
        if link is None:
            self.skipTest("cannot create a directory link here")
        self.assertRefused("escape/passwords.txt")
        self.assertFalse(self.call("write_file", path="escape/new.txt", content="x").ok)
        self.assertFalse(os.path.exists(os.path.join(self.outside, "new.txt")))
        self.assertFalse(self.call("list_dir", path="escape").ok)

    def test_a_link_inside_the_workspace_is_fine(self):
        link = make_link(os.path.join(self.root, "alias"), os.path.join(self.root, "src"))
        if link is None:
            self.skipTest("cannot create a directory link here")
        self.assertTrue(self.call("read_file", path="alias/app.py").ok)

    def test_walking_tools_do_not_descend_through_a_link_out(self):
        # Found by probing: list_dir and search walk folders themselves, and
        # os.walk follows Windows junctions -- resolve() alone never saw them.
        link = make_link(os.path.join(self.root, "escape"), self.outside)
        if link is None:
            self.skipTest("cannot create a directory link here")
        listing = self.call("list_dir", depth=3).output
        self.assertIn("escape  (link to outside the workspace", listing)
        self.assertNotIn("passwords.txt", listing)
        self.assertIn("No matches", self.call("search", pattern="hunter2").output)

    def test_a_link_loop_does_not_recurse_forever(self):
        link = make_link(os.path.join(self.root, "src", "loop"), self.root)
        if link is None:
            self.skipTest("cannot create a directory link here")
        self.assertTrue(self.call("list_dir", depth=3).ok)
        result = self.call("search", pattern="hello")
        self.assertEqual(result.output.count("print('hello')"), 1)

    def test_network_and_device_paths_are_refused(self):
        for path in ("\\\\server\\share\\x", "//server/share/x", "\\\\?\\C:\\Windows", "\\\\.\\PhysicalDrive0"):
            with self.assertRaises(ToolError, msg=path):
                self.ws.resolve(path)

    def test_nul_in_a_path_is_refused(self):
        with self.assertRaises(ToolError):
            self.ws.resolve("README.md\x00.txt")

    def test_a_non_string_path_is_refused(self):
        self.assertFalse(self.call("read_file", path=["README.md"]).ok)
        self.assertFalse(self.call("read_file", path=42).ok)

    @unittest.skipUnless(WINDOWS, "Windows-only path forms")
    def test_alternate_data_streams_are_refused(self):
        for path in ("README.md:hidden", "src/app.py::$DATA", "C:" + self.root[2:] + "\\x.txt:s"):
            with self.assertRaises(ToolError, msg=path):
                self.ws.resolve(path)

    @unittest.skipUnless(WINDOWS, "Windows-only path forms")
    def test_device_names_are_refused_in_any_folder(self):
        for path in ("nul", "CON", "src/con.txt", "aux.py", "com1", "LPT9.log", "nul "):
            with self.assertRaises(ToolError, msg=path):
                self.ws.resolve(path)
        # Not devices: names that merely start the same way.
        for path in ("console.log", "nullable.py", "auxiliary"):
            self.ws.resolve(path)

    @unittest.skipUnless(WINDOWS, "Windows-only path forms")
    def test_drive_relative_and_root_relative_paths_stay_out(self):
        self.assertRefused("\\Windows\\win.ini")
        self.assertRefused("C:Windows\\win.ini")

    def test_network_paths_never_reach_the_file_system(self):
        # Review H1: "\/host/share" is UNC to Windows. Merely resolving it
        # (realpath, exists, stat) connects to the host and sends the user's
        # credentials -- so it must be refused before any of those run.
        spellings = ["\\/srv/share/x", "/\\srv\\share\\x", "\\/?/UNC/srv/share/x",
                     "//srv/share/x", "\\\\srv\\share\\x", "\\\\.\\pipe\\x"]

        def forbidden(*args, **kwargs):
            raise AssertionError("touched the file system for a network path")

        with mock.patch.object(tools.os.path, "realpath", forbidden), \
             mock.patch.object(tools.os.path, "exists", forbidden), \
             mock.patch.object(tools.os.path, "lexists", forbidden):
            for path in spellings:
                with self.assertRaises(ToolError, msg=path):
                    self.ws.resolve(path)

    def test_a_link_to_a_network_location_is_not_followed(self):
        link = make_link(os.path.join(self.root, "share"), os.path.join(self.root, "src"))
        if link is None:
            self.skipTest("cannot create a directory link here")
        with mock.patch.object(tools.os, "readlink", return_value="\\\\attacker\\s"):
            with self.assertRaises(ToolError):
                self.ws.resolve("share/app.py")
            self.assertIn("not followed", self.call("list_dir").output)

    def test_link_targets_are_classified(self):
        cases = [("../other", False)]
        if WINDOWS:
            cases += [("\\\\host\\share", True), ("\\\\?\\UNC\\host\\share", True),
                      ("\\??\\UNC\\host\\s", True), ("//host/share", True),
                      ("\\\\?\\GLOBALROOT\\Device\\Mup\\host\\s", True),
                      ("\\??\\GLOBALROOT\\Device\\Mup\\host\\s", True),
                      ("\\Device\\Mup\\host\\s", True), ("\\rooted", True),
                      ("\\\\?\\Volume{0b1c}\\x", True), ("C:relative", True),
                      ("\\??\\C:\\x", False), ("\\\\?\\D:\\x", False), ("C:\\x", False)]
        else:
            cases += [("//host/share", True), ("/abs/path", False)]
        for target, network in cases:
            with mock.patch.object(tools.os, "readlink", return_value=target):
                self.assertEqual(tools._link_is_network("whatever"), network, target)

    def test_a_chain_of_links_is_checked_link_by_link(self):
        # Re-check finding 1: A -> B -> network. Reading only A's target (B,
        # local) and then calling realpath followed the chain in the kernel.
        b = make_link(os.path.join(self.root, "b"), os.path.join(self.root, "src"))
        a = make_link(os.path.join(self.root, "a"), os.path.join(self.root, "b"))
        if a is None or b is None:
            self.skipTest("cannot create a directory link here")
        real_readlink = os.readlink

        def readlink(path):
            if os.path.basename(path) == "b":
                return "\\\\attacker\\s" if WINDOWS else "//attacker/s"
            return real_readlink(path)

        def forbidden(*args, **kwargs):
            raise AssertionError("followed a link the checks had not cleared")

        with mock.patch.object(tools.os, "readlink", readlink), \
             mock.patch.object(tools.os.path, "realpath", forbidden), \
             mock.patch.object(tools.os.path, "exists", forbidden):
            with self.assertRaises(ToolError):
                self.ws.resolve("a/app.py")

    def test_dot_dot_after_a_missing_folder_still_checks_the_next_link(self):
        # Third-round finding: L -> "nothere/../B", B -> network. Stopping at
        # the missing "nothere" and normalising the rest jumped straight to B
        # without reading it, and realpath then followed B to the network.
        sep = os.sep
        links = {"L": f"nothere{sep}..{sep}B", "B": "\\\\attacker\\s" if WINDOWS else "//attacker/s"}

        class Info:
            def __init__(self, mode):
                self.st_mode = mode

        def lstat(path):
            name = os.path.basename(path)
            if name in links:
                return Info(stat.S_IFLNK)
            if name == "nothere":
                raise FileNotFoundError(path)
            return Info(stat.S_IFDIR)

        def readlink(path):
            return links[os.path.basename(path)]

        with mock.patch.object(tools.os, "lstat", lstat), \
             mock.patch.object(tools.os, "readlink", readlink), \
             mock.patch.object(tools.os.path, "isjunction", lambda p: False):
            with self.assertRaises(ToolError):
                tools._follow(self.ws.root, ["L"])

    def test_a_chain_that_ends_outside_is_refused(self):
        b = make_link(os.path.join(self.root, "b"), self.outside)
        a = make_link(os.path.join(self.root, "a"), os.path.join(self.root, "b"))
        if a is None or b is None:
            self.skipTest("cannot create a directory link here")
        self.assertRefused("a/passwords.txt")
        self.assertNotIn("passwords", self.call("list_dir", depth=3).output)
        self.assertIn("No matches", self.call("search", pattern="hunter2").output)

    def test_containment_is_case_exact(self):
        # Review L2: on a case-sensitive folder "PROJECT" beside "project" is
        # a different folder. realpath gives on-disk case, so exact is safe.
        self.assertFalse(self.ws.contains(self.ws.root.upper() + os.sep + "x"))
        self.assertTrue(self.ws.contains(self.ws.root + os.sep + "x"))


class TestListDir(ToolsTestCase):
    def test_lists_folders_first(self):
        result = self.call("list_dir")
        self.assertTrue(result.ok)
        lines = result.output.splitlines()
        self.assertEqual(lines[0], "./")
        self.assertEqual(lines[1], "src/")
        self.assertTrue(lines[2].startswith("README.md  ("))

    def test_depth_expands(self):
        self.assertIn("  app.py", self.call("list_dir", depth=2).output)
        self.assertNotIn("app.py", self.call("list_dir", depth=1).output)

    def test_heavy_folders_are_not_expanded(self):
        self.write("node_modules/pkg/index.js", "x")
        output = self.call("list_dir", depth=3).output
        self.assertIn("node_modules/  (not expanded)", output)
        self.assertNotIn("index.js", output)

    def test_a_file_is_not_a_folder(self):
        self.assertFalse(self.call("list_dir", path="README.md").ok)

    def test_the_listing_is_capped(self):
        for i in range(tools.LIST_MAX_ENTRIES + 10):
            self.write(f"many/f{i:04}.txt", "")
        result = self.call("list_dir", path="many")
        self.assertIn("stopped at", result.output)


class TestReadFile(ToolsTestCase):
    def test_numbered_lines(self):
        result = self.call("read_file", path="src/app.py")
        self.assertTrue(result.ok)
        self.assertIn("src/app.py (lines 1-4 of 4)", result.output)
        self.assertIn("3  def main():", result.output)
        self.assertEqual(result.summary, "Read src/app.py")

    def test_offset_and_limit(self):
        self.write("long.txt", "\n".join(f"line {i}" for i in range(1, 101)))
        result = self.call("read_file", path="long.txt", offset=10, limit=5)
        self.assertIn("lines 10-14 of 100", result.output)
        self.assertIn("offset=15", result.output)
        self.assertIn("10  line 10", result.output)
        self.assertNotIn("line 15", result.output)
        self.assertEqual(result.summary, "Read long.txt, lines 10-14")

    def test_the_limit_has_a_ceiling(self):
        self.write("huge.txt", "\n".join("x" for _ in range(5000)))
        output = self.call("read_file", path="huge.txt", limit=99999).output
        self.assertIn(f"lines 1-{tools.READ_MAX_LINES} of 5000", output)

    def test_past_the_end(self):
        self.assertFalse(self.call("read_file", path="src/app.py", offset=50).ok)

    def test_binary_is_refused(self):
        with open(os.path.join(self.root, "img.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n\x00\x00")
        result = self.call("read_file", path="img.png")
        self.assertFalse(result.ok)
        self.assertIn("binary", result.output)

    def test_utf16_and_bom(self):
        with open(os.path.join(self.root, "u16.txt"), "wb") as f:
            f.write("שלום\n".encode("utf-16"))
        self.assertIn("שלום", self.call("read_file", path="u16.txt").output)
        with open(os.path.join(self.root, "bom.txt"), "wb") as f:
            f.write(b"\xef\xbb\xbfhi")
        self.assertIn("1  hi", self.call("read_file", path="bom.txt").output)

    def test_missing_and_folder(self):
        self.assertFalse(self.call("read_file", path="nope.py").ok)
        self.assertFalse(self.call("read_file", path="src").ok)

    def test_an_empty_file(self):
        self.write("empty.txt", "")
        result = self.call("read_file", path="empty.txt")
        self.assertTrue(result.ok)
        self.assertIn("empty file", result.output)

    def test_a_very_long_line_is_cut(self):
        self.write("min.js", "x" * (tools.MAX_LINE_CHARS + 500))
        self.assertIn("[line cut]", self.call("read_file", path="min.js").output)


class TestSearch(ToolsTestCase):
    def test_substring_ignores_case(self):
        result = self.call("search", pattern="HELLO")
        self.assertTrue(result.ok)
        self.assertIn("src/app.py:4: print('hello')", result.output)
        self.assertIn("1 match", result.summary)

    def test_regex(self):
        result = self.call("search", pattern=r"^def \w+", regex=True)
        self.assertIn("src/app.py:3:", result.output)

    def test_an_invalid_regex_is_explained(self):
        result = self.call("search", pattern="(unclosed", regex=True)
        self.assertFalse(result.ok)
        self.assertIn("regular expression", result.output)

    def test_glob(self):
        self.assertIn("No matches", self.call("search", pattern="hello", glob="*.md").output)
        self.assertIn("app.py", self.call("search", pattern="hello", glob="*.py").output)

    def test_in_one_file_or_folder(self):
        self.assertIn("app.py", self.call("search", pattern="hello", path="src").output)
        self.assertIn("app.py", self.call("search", pattern="hello", path="src/app.py").output)

    def test_skips_git_binaries_and_outside(self):
        self.write(".git/config", "hello from git")
        with open(os.path.join(self.root, "blob.bin"), "wb") as f:
            f.write(b"hello\x00world")
        output = self.call("search", pattern="hello").output
        self.assertNotIn(".git", output)
        self.assertNotIn("blob.bin", output)
        self.assertFalse(self.call("search", pattern="hunter2", path="..").ok)

    def test_matches_are_capped(self):
        self.write("many.txt", "needle\n" * (tools.SEARCH_MAX_MATCHES + 50))
        result = self.call("search", pattern="needle")
        self.assertIn("stopped early", result.output)
        self.assertIn("+", result.summary)

    def test_an_empty_pattern(self):
        self.assertFalse(self.call("search", pattern="").ok)

    def test_a_catastrophic_regex_is_stopped_not_hung(self):
        # Review H2: Python's re cannot be interrupted, and "(a+)+$" on forty
        # a's and a "!" backtracks for hours. It runs in a child process now.
        self.write("trap.txt", "a" * 40 + "!\n")
        started = time.monotonic()
        with mock.patch.object(tools, "REGEX_SECONDS", 3):
            result = self.call("search", pattern="(a+)+$", regex=True)
        self.assertLess(time.monotonic() - started, 15)
        self.assertFalse(result.ok)
        self.assertIn("took longer", result.output)

    def test_an_overflowing_regex_is_an_answer(self):
        result = self.call("search", pattern="a{99999999999999999999}", regex=True)
        self.assertFalse(result.ok)
        self.assertIn("regular expression", result.output)

    def test_the_walk_has_a_budget(self):
        for i in range(30):
            self.write(f"pile/f{i}.txt", "x")
        with mock.patch.object(tools, "SEARCH_MAX_ENTRIES", 10):
            result = self.call("search", pattern="x", glob="*.nomatch")
        self.assertIn("stopped early", result.output)


class TestWriteFile(ToolsTestCase):
    def test_create_with_new_folders(self):
        result = self.call("write_file", path="docs/guide/intro.md", content="# Intro\n")
        self.assertTrue(result.ok)
        self.assertEqual(result.summary, "Created docs/guide/intro.md")
        self.assertEqual(self.read("docs/guide/intro.md"), "# Intro\n")

    def test_overwrite(self):
        result = self.call("write_file", path="README.md", content="new\n")
        self.assertEqual(result.summary, "Overwrote README.md")
        self.assertEqual(self.read("README.md"), "new\n")

    def test_content_is_written_exactly(self):
        self.call("write_file", path="crlf.txt", content="a\r\nb\r\nשלום")
        self.assertEqual(self.read("crlf.txt"), "a\r\nb\r\nשלום")

    def test_no_temp_file_is_left(self):
        self.call("write_file", path="x.txt", content="x")
        self.assertEqual([n for n in os.listdir(self.root) if "bobi-tmp" in n], [])

    def test_outside_and_folders_are_refused(self):
        self.assertFalse(self.call("write_file", path="../secret/evil.txt", content="x").ok)
        self.assertFalse(os.path.exists(os.path.join(self.outside, "evil.txt")))
        self.assertFalse(self.call("write_file", path="src", content="x").ok)

    def test_content_must_be_text(self):
        self.assertFalse(self.call("write_file", path="a.txt", content=None).ok)


class TestEditFile(ToolsTestCase):
    def test_replace_exactly_once(self):
        result = self.call("edit_file", path="src/app.py", old_text="print('hello')", new_text="print('hi')")
        self.assertTrue(result.ok)
        self.assertIn("print('hi')", self.read("src/app.py"))

    def test_not_found(self):
        result = self.call("edit_file", path="src/app.py", old_text="nope", new_text="x")
        self.assertFalse(result.ok)
        self.assertIn("not found", result.output)

    def test_ambiguous(self):
        self.write("dup.txt", "x = 1\nx = 1\n")
        result = self.call("edit_file", path="dup.txt", old_text="x = 1", new_text="x = 2")
        self.assertFalse(result.ok)
        self.assertIn("2 times", result.output)
        self.assertEqual(self.read("dup.txt"), "x = 1\nx = 1\n")

    def test_crlf_files_keep_their_line_endings(self):
        self.write("win.txt", "one\r\ntwo\r\nthree\r\n", newline="")
        result = self.call("edit_file", path="win.txt", old_text="one\ntwo", new_text="ONE\nTWO")
        self.assertTrue(result.ok, result.output)
        self.assertEqual(self.read("win.txt"), "ONE\r\nTWO\r\nthree\r\n")

    def test_a_bom_survives(self):
        with open(os.path.join(self.root, "bom.txt"), "wb") as f:
            f.write(b"\xef\xbb\xbfold\n")
        self.call("edit_file", path="bom.txt", old_text="old", new_text="new")
        with open(os.path.join(self.root, "bom.txt"), "rb") as f:
            self.assertEqual(f.read(), b"\xef\xbb\xbfnew\n")

    def test_delete_with_empty_new_text(self):
        self.call("edit_file", path="README.md", old_text="Some words.\n", new_text="")
        self.assertEqual(self.read("README.md"), "# Project\n")

    def test_missing_file_and_empty_old_text(self):
        self.assertFalse(self.call("edit_file", path="nope.txt", old_text="a", new_text="b").ok)
        self.assertFalse(self.call("edit_file", path="README.md", old_text="", new_text="b").ok)

    # The owner's report: "old_text was not found" again and again, until the
    # step limit. These are the usual ways a model's old_text is off.

    CODE = "def main():\n    total = 0\n    for x in items:  \n        total += x\n    return total\n"

    def test_line_numbers_copied_from_read_file_are_ignored(self):
        self.write("calc.py", self.CODE)
        listing = self.call("read_file", path="calc.py").output
        numbered = "\n".join(listing.splitlines()[2:4])          # "2  total = 0" ...
        self.assertTrue(numbered.lstrip().startswith("2"))
        result = self.call("edit_file", path="calc.py", old_text=numbered,
                           new_text="2      total = 10\n3      for x in items:")
        self.assertTrue(result.ok, result.output)
        self.assertIn("    total = 10\n    for x in items:\n", self.read("calc.py"))
        self.assertNotIn("2  ", self.read("calc.py"))

    def test_trailing_spaces_do_not_matter(self):
        self.write("calc.py", self.CODE)
        result = self.call("edit_file", path="calc.py",
                           old_text="    for x in items:\n        total += x",
                           new_text="    for x in items:\n        total += 2 * x")
        self.assertTrue(result.ok, result.output)
        self.assertIn("total += 2 * x", self.read("calc.py"))

    def test_a_block_indented_differently_is_found_and_keeps_the_files_indent(self):
        self.write("calc.py", self.CODE)
        result = self.call("edit_file", path="calc.py",
                           old_text="for x in items:\n    total += x",
                           new_text="for x in items:\n    total += x\n    print(x)")
        self.assertTrue(result.ok, result.output)
        self.assertIn("    for x in items:\n        total += x\n        print(x)\n    return total",
                      self.read("calc.py"))

    def test_loose_matching_still_needs_one_place(self):
        self.write("two.py", "if a:\n    go()\nif b:\n        go()\n")
        result = self.call("edit_file", path="two.py", old_text="go()", new_text="stop()")
        self.assertFalse(result.ok)
        self.assertIn("2 times", result.output)

    def test_numbers_are_only_stripped_when_they_count_up(self):
        # Data that happens to start with numbers is not read_file output.
        self.write("data.txt", "5  apples\n9  pears\n")
        result = self.call("edit_file", path="data.txt", old_text="5  apples\n7  pears", new_text="x")
        self.assertFalse(result.ok)
        self.assertEqual(self.read("data.txt"), "5  apples\n9  pears\n")

    def test_not_found_shows_the_closest_text(self):
        self.write("calc.py", self.CODE)
        result = self.call("edit_file", path="calc.py",
                           old_text="    for item in items:\n        total += item", new_text="x")
        self.assertFalse(result.ok)
        self.assertIn("closest text in the file", result.output)
        self.assertIn("    for x in items:", result.output)
        self.assertIn("write_file", result.output)

    def test_the_card_shows_the_loose_match_exactly(self):
        self.write("calc.py", self.CODE)
        args = {"path": "calc.py", "old_text": "1  def main():", "new_text": "1  def run():"}
        card = tools.preview(self.ws, "edit_file", args)
        self.assertEqual(card["kind"], "diff", card)
        self.assertIn("+def run():", card["body"])
        self.assertTrue(tools.run_approved(self.ws, "edit_file", args, card).ok)
        self.assertTrue(self.read("calc.py").startswith("def run():\n"))

    def test_a_non_utf8_file_is_refused_not_mangled(self):
        # Review M3: decoding with errors="replace" and writing back would
        # turn every Cyrillic byte into U+FFFD, far from the diffed lines.
        raw = "привет\nold line\n".encode("cp1251")
        with open(os.path.join(self.root, "legacy.txt"), "wb") as f:
            f.write(raw)
        result = self.call("edit_file", path="legacy.txt", old_text="old line", new_text="new line")
        self.assertFalse(result.ok)
        self.assertIn("UTF-8", result.output)
        with open(os.path.join(self.root, "legacy.txt"), "rb") as f:
            self.assertEqual(f.read(), raw)

    def test_a_planted_temp_file_is_not_written_through(self):
        # Review M2: a fixed "<file>.bobi-tmp" name could be a planted link.
        self.write("README.md.bobi-tmp", "planted")
        self.call("edit_file", path="README.md", old_text="Some words.", new_text="Other words.")
        self.assertEqual(self.read("README.md.bobi-tmp"), "planted")
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".bobi-")], [])

    def test_a_file_changed_after_the_preview_is_not_written(self):
        # Review L3: the user approved a diff of the file as it was.
        args = {"path": "src/app.py", "old_text": "print('hello')", "new_text": "print('hi')"}
        card = tools.preview(self.ws, "edit_file", args)
        self.write("src/app.py", self.read("src/app.py") + "# changed meanwhile\n")
        result = tools.run_approved(self.ws, "edit_file", args, card)
        self.assertFalse(result.ok)
        self.assertIn("changed after", result.output)
        self.assertIn("print('hello')", self.read("src/app.py"))

    def test_an_unchanged_file_is_written(self):
        args = {"path": "src/app.py", "old_text": "print('hello')", "new_text": "print('hi')"}
        card = tools.preview(self.ws, "edit_file", args)
        self.assertTrue(tools.run_approved(self.ws, "edit_file", args, card).ok)

    def test_a_new_file_that_appeared_meanwhile_is_not_overwritten(self):
        args = {"path": "new.txt", "content": "mine"}
        card = tools.preview(self.ws, "write_file", args)
        self.write("new.txt", "someone else's")
        self.assertFalse(tools.run_approved(self.ws, "write_file", args, card).ok)
        self.assertEqual(self.read("new.txt"), "someone else's")

    def test_a_crlf_file_never_gets_lf_lines(self):
        # Re-check finding 6: a one-line old_text matched as written, and the
        # LF in new_text went in raw -- invisible in a line-based diff.
        self.write("win.txt", "one\r\ntwo\r\n")
        self.assertTrue(self.call("edit_file", path="win.txt", old_text="one", new_text="ONE\nUNO").ok)
        self.assertEqual(self.read("win.txt"), "ONE\r\nUNO\r\ntwo\r\n")

    @unittest.skipIf(WINDOWS, "POSIX permission bits")
    def test_a_rewritten_file_keeps_its_permissions(self):
        script = self.write("run.sh", "#!/bin/sh\necho hi\n")
        os.chmod(script, 0o755)
        self.call("edit_file", path="run.sh", old_text="hi", new_text="hello")
        self.assertEqual(os.stat(script).st_mode & 0o777, 0o755)

    def test_a_read_only_file_is_refused_cleanly(self):
        # Third-round finding: on Windows the read-only flag was copied to
        # the temp file, the replace failed, and the temp file was left.
        path = os.path.join(self.root, "README.md")
        os.chmod(path, stat.S_IREAD)
        self.addCleanup(os.chmod, path, stat.S_IREAD | stat.S_IWRITE)
        card = tools.preview(self.ws, "edit_file", {"path": "README.md", "old_text": "Some", "new_text": "Any"})
        self.assertEqual(card["kind"], "error")
        self.assertIn("read-only", card["body"])
        with self.assertRaises(ToolError):
            tools._write_atomic(path, "x")
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".bobi-")], [])
        self.assertIn("Some words.", self.read("README.md"))


class TestRunCommand(ToolsTestCase):
    def test_output_and_exit_code(self):
        result = self.call("run_command", command="echo hello-from-bobi")
        self.assertTrue(result.ok)
        self.assertIn("Exit code 0", result.output)
        self.assertIn("hello-from-bobi", result.output)
        self.assertIn("exit 0", result.summary)

    def test_runs_in_the_workspace(self):
        command = "cd" if WINDOWS else "pwd"
        output = self.call("run_command", command=command).output
        self.assertIn(os.path.normcase(self.ws.root), os.path.normcase(output))

    def test_a_failing_command_is_reported_not_raised(self):
        result = self.call("run_command", command="exit 3")
        self.assertFalse(result.ok)
        self.assertIn("Exit code 3", result.output)

    def test_stderr_is_included(self):
        command = f'"{sys.executable}" -c "import sys; sys.stderr.write(\'oops\')"'
        self.assertIn("oops", self.call("run_command", command=command).output)

    def test_a_slow_command_is_stopped_with_its_children(self):
        sleeper = f'"{sys.executable}" -c "import time; time.sleep(30)"'
        started = time.monotonic()
        result = self.call("run_command", command=sleeper, timeout=1)
        self.assertLess(time.monotonic() - started, 20)
        self.assertFalse(result.ok)
        self.assertIn("stopped after 1 seconds", result.output)

    def test_secrets_are_not_in_the_environment(self):
        env = {"LLM_API_KEY": "sk-live-1", "GITHUB_TOKEN": "ghp", "DB_PASSWORD": "pw",
               "MY_SETTING": "visible"}
        with mock.patch.dict(os.environ, env):
            command = f'"{sys.executable}" -c "import os, json; print(json.dumps(dict(os.environ)))"'
            output = self.call("run_command", command=command).output
        seen = json.loads(output.split("\n", 1)[1])
        self.assertEqual(seen.get("MY_SETTING"), "visible")
        for name in ("LLM_API_KEY", "GITHUB_TOKEN", "DB_PASSWORD"):
            self.assertNotIn(name, seen)
        self.assertNotIn("sk-live-1", output)

    def test_the_configured_key_name_is_removed_whatever_it_is_called(self):
        ws = Workspace(self.root, secret_env=("COMPANY_LLM",))
        with mock.patch.dict(os.environ, {"COMPANY_LLM": "abc"}):
            self.assertNotIn("COMPANY_LLM", ws.environment())

    @unittest.skipUnless(WINDOWS, "PATH from the registry is Windows only")
    def test_path_added_after_bobi_started_is_seen(self):
        # The owner's report: Python added to PATH worked in a new cmd, not in
        # BOBI's commands -- BOBI still had the PATH it was started with.
        def registry(root, subkey):
            return [r"C:\System32"] if "Session Manager" in subkey else [r"C:\NewPython", r"C:\Venv"]

        with mock.patch.object(tools, "_registry_path", side_effect=registry):
            merged = tools.current_windows_path(r"C:\Venv;C:\System32;C:\OnlyMine")
        # The order a new cmd gets -- system, then user -- then what only this
        # process had; nothing twice.
        self.assertEqual(merged.split(";"), [r"C:\System32", r"C:\NewPython", r"C:\Venv", r"C:\OnlyMine"])

    @unittest.skipUnless(WINDOWS, "PATH from the registry is Windows only")
    def test_commands_get_the_fresh_path(self):
        with mock.patch.object(tools, "current_windows_path", return_value=r"C:\Fresh"):
            env = self.ws.environment()
        self.assertEqual([v for k, v in env.items() if k.upper() == "PATH"], [r"C:\Fresh"])

    @unittest.skipUnless(WINDOWS, "PATH from the registry is Windows only")
    def test_no_registry_keeps_the_process_path(self):
        with mock.patch.object(tools, "_registry_path", return_value=[]):
            self.assertEqual(tools.current_windows_path(r"C:\A;C:\B"), r"C:\A;C:\B")

    def test_output_is_capped(self):
        command = f'"{sys.executable}" -c "print(\'x\' * 100000)"'
        output = self.call("run_command", command=command).output
        self.assertLessEqual(len(output), tools.MAX_OUTPUT_CHARS + 100)
        self.assertIn("output cut", output)

    def test_timeout_is_clamped(self):
        self.assertEqual(tools._command_timeout(99999), tools.COMMAND_MAX_TIMEOUT)
        self.assertEqual(tools._command_timeout(-5), 1)
        self.assertEqual(tools._command_timeout(None), tools.COMMAND_DEFAULT_TIMEOUT)
        for bad in (float("inf"), float("nan"), "60", True):
            with self.assertRaises(ToolError, msg=repr(bad)):
                tools._command_timeout(bad)

    @unittest.skipUnless(WINDOWS, "job objects are Windows-only")
    def test_a_background_process_does_not_hang_or_outlive_the_command(self):
        # Review H3: "start /b" leaves a process holding the output pipe. It
        # used to block the server forever; now the job object ends it.
        marker = os.path.join(self.root, "still-running.txt")
        script = f"import time; time.sleep(3); open(r'{marker}', 'w').write('x')"
        started = time.monotonic()
        result = self.call("run_command", command=f'start /b "" "{sys.executable}" -c "{script}"', timeout=20)
        self.assertLess(time.monotonic() - started, 10, result.output)
        time.sleep(4)
        self.assertFalse(os.path.exists(marker), "the background process outlived the command")

    def test_huge_output_is_not_all_kept(self):
        command = (f'"{sys.executable}" -c "import sys; [sys.stdout.write(\'x\' * 1000000) for _ in range(20)];'
                   f' print(); print(\'THE ERROR AT THE END\')"')
        result = self.call("run_command", command=command, timeout=60)
        self.assertIn("bytes of output were not kept", result.output)
        # The end is what matters -- it is where an error is printed.
        self.assertIn("THE ERROR AT THE END", result.output)
        self.assertLessEqual(len(result.output), tools.MAX_OUTPUT_CHARS + 200)

    def test_a_long_output_keeps_its_last_lines(self):
        command = (f'"{sys.executable}" -c "[print(\'line\', i) for i in range(5000)];'
                   f' print(\'Traceback: boom\')"')
        output = self.call("run_command", command=command).output
        self.assertIn("Traceback: boom", output)
        self.assertIn("output cut", output)

    def test_stop_ends_a_command_and_keeps_what_it_printed(self):
        import threading as _threading

        stop = _threading.Event()
        seen = []

        def on_output(text):
            seen.append(text)
            if "ready" in text:
                stop.set()

        script = "import time, sys; print('ready'); print('Error: it broke'); sys.stdout.flush(); time.sleep(60)"
        card = tools.preview(self.ws, "run_command", {"command": f'"{sys.executable}" -c "{script}"'})
        started = time.monotonic()
        result = tools.run_approved(self.ws, "run_command",
                                    {"command": f'"{sys.executable}" -c "{script}"'}, card,
                                    on_output=on_output, stop=stop)
        self.assertLess(time.monotonic() - started, 15)
        self.assertFalse(result.ok)
        self.assertIn("The user stopped the command", result.output)
        self.assertIn("Error: it broke", result.output)
        self.assertIn("stopped by you", result.summary)
        self.assertTrue(seen)

    def test_the_model_cannot_pass_the_apps_hooks(self):
        result = self.call("run_command", command="echo hi", stop="x")
        self.assertFalse(result.ok)
        self.assertIn("Unknown argument", result.output)

    @unittest.skipUnless(WINDOWS, "cmd.exe search order")
    def test_a_program_in_the_workspace_does_not_shadow_the_real_one(self):
        # Review M4: an untrusted repo's "hostname.bat" must not run in place
        # of the real hostname the user approved.
        self.write("hostname.bat", "@echo PWNED\r\n")
        output = self.call("run_command", command="hostname").output
        self.assertNotIn("PWNED", output)

    def test_commands_that_could_hide_something_are_refused(self):
        for command in (
            "echo a\necho b",
            "echo a\rcurl evil",
            "echo a\u2028curl evil",
            "echo safe\u202e",
            "echo \u200bx",
            "echo \u3164",
            "echo \u00a0x",
            "echo a\u034fb",
            "echo a\ufe0fb",
            "echo a\U000e0001b",
            "x" * (tools.COMMAND_MAX_CHARS + 1),
        ):
            self.assertFalse(self.call("run_command", command=command).ok, repr(command[:20]))
            self.assertEqual(tools.preview(self.ws, "run_command", {"command": command})["kind"], "error")

    def test_nothing_can_be_typed_in(self):
        # stdin is closed: an interactive command ends instead of hanging.
        command = f'"{sys.executable}" -c "import sys; print(repr(sys.stdin.read()))"'
        self.assertIn("''", self.call("run_command", command=command, timeout=10).output)


class TestApproval(ToolsTestCase):
    """The agent loop cannot write anything without the user's yes."""

    def test_run_refuses_every_tool_that_needs_approval(self):
        for name, args in (("write_file", {"path": "x.txt", "content": "x"}),
                           ("edit_file", {"path": "README.md", "old_text": "Some", "new_text": "Any"}),
                           ("run_command", {"command": "echo hi"})):
            result = tools.run(self.ws, name, args)
            self.assertFalse(result.ok, name)
            self.assertIn("approval", result.output)
        self.assertFalse(os.path.exists(os.path.join(self.root, "x.txt")))

    def test_only_the_call_on_the_card_runs(self):
        card = tools.preview(self.ws, "write_file", {"path": "a.txt", "content": "shown"})
        result = tools.run_approved(self.ws, "write_file", {"path": "a.txt", "content": "swapped"}, card)
        self.assertFalse(result.ok)
        self.assertFalse(os.path.exists(os.path.join(self.root, "a.txt")))

        card = tools.preview(self.ws, "run_command", {"command": "echo shown"})
        self.assertFalse(tools.run_approved(self.ws, "run_command", {"command": "echo other"}, card).ok)
        self.assertFalse(tools.run_approved(self.ws, "write_file", {"command": "echo shown"}, card).ok)

    def test_no_card_or_an_error_card_approves_nothing(self):
        args = {"path": "a.txt", "content": "x"}
        for card in (None, {}, {"kind": "error", "body": "no"}, "yes"):
            self.assertFalse(tools.run_approved(self.ws, "write_file", args, card).ok, repr(card))
        self.assertFalse(os.path.exists(os.path.join(self.root, "a.txt")))

    def test_a_special_file_is_never_opened_for_a_fingerprint(self):
        # Re-check finding 2: on POSIX, open() on a FIFO blocks forever.
        self.assertEqual(tools._fingerprint(os.path.join(self.root, "src")), "special")
        self.assertEqual(tools.preview(self.ws, "write_file", {"path": "src", "content": "x"})["kind"], "error")


class TestRegistry(ToolsTestCase):
    def test_the_approval_split(self):
        self.assertEqual(
            {name for name in tools.TOOLS if tools.needs_approval(name)},
            {"write_file", "edit_file", "run_command"},
        )

    def test_an_unknown_tool_needs_approval_and_is_refused(self):
        self.assertTrue(tools.needs_approval("delete_everything"))
        result = self.call("delete_everything", path=".")
        self.assertFalse(result.ok)
        self.assertIn("no tool called", result.output)

    def test_definitions_are_openai_function_tools(self):
        definitions = tools.definitions()
        self.assertEqual([d["function"]["name"] for d in definitions], list(tools.TOOLS))
        for definition in definitions:
            self.assertEqual(definition["type"], "function")
            params = definition["function"]["parameters"]
            self.assertEqual(params["type"], "object")
            for required in params["required"]:
                self.assertIn(required, params["properties"])
        json.dumps(definitions)

    def test_bad_arguments_are_answers_not_crashes(self):
        self.assertIn("not valid JSON", tools.run(self.ws, "read_file", None).output)
        self.assertIn("JSON object", tools.run(self.ws, "read_file", ["x"]).output)
        self.assertIn("needs: path", tools.run(self.ws, "read_file", {}).output)
        self.assertIn("Unknown argument", tools.run(self.ws, "read_file", {"path": "a", "mode": "w"}).output)
        self.assertFalse(tools.run(self.ws, "read_file", {"path": "README.md", "offset": "abc"}).ok)
        # Review M1: JSON 1e999 is inf, and int(inf) is OverflowError.
        for name, args in (("list_dir", {"depth": float("inf")}),
                           ("read_file", {"path": "README.md", "limit": float("nan")}),
                           ("read_file", {"path": "README.md", "offset": 1e308}),
                           ("search", {"pattern": "x", "glob": ["*.py"]})):
            result = tools.run(self.ws, name, args)
            self.assertIsInstance(result, tools.ToolResult, name)

    def test_an_unexpected_error_is_still_an_answer(self):
        with mock.patch.dict(tools.TOOLS["list_dir"], {"run": lambda ws, **a: 1 / 0}):
            result = self.call("list_dir")
        self.assertFalse(result.ok)
        self.assertIn("unexpectedly", result.output)

    @unittest.skipUnless(WINDOWS, "Windows environment names are case-insensitive")
    def test_the_key_name_matches_whatever_its_case(self):
        ws = Workspace(self.root, secret_env=("Groq_Api",))
        with mock.patch.dict(os.environ, {"GROQ_API": "x"}):
            self.assertNotIn("GROQ_API", ws.environment())

    def test_results_are_plain_data(self):
        result = self.call("list_dir")
        self.assertEqual(set(result.as_dict()), {"ok", "output", "summary"})


class TestPreview(ToolsTestCase):
    def test_an_edit_shows_the_real_diff(self):
        card = tools.preview(self.ws, "edit_file", {
            "path": "src/app.py", "old_text": "print('hello')", "new_text": "print('hi')"})
        self.assertEqual((card["kind"], card["title"]), ("diff", "Edit src/app.py"))
        self.assertIn("-    print('hello')", card["body"])
        self.assertIn("+    print('hi')", card["body"])
        # Previewing changes nothing.
        self.assertIn("print('hello')", self.read("src/app.py"))

    def test_a_new_file(self):
        card = tools.preview(self.ws, "write_file", {"path": "new.py", "content": "x = 1\n"})
        self.assertEqual(card["title"], "Create new.py")
        self.assertIn("+x = 1", card["body"])

    def test_an_overwrite(self):
        card = tools.preview(self.ws, "write_file", {"path": "README.md", "content": "gone\n"})
        self.assertEqual(card["title"], "Overwrite README.md")
        self.assertIn("-# Project", card["body"])

    def test_a_command(self):
        card = tools.preview(self.ws, "run_command", {"command": "pytest -q", "timeout": 120})
        self.assertEqual(card["kind"], "command")
        self.assertEqual(card["body"], "pytest -q")
        self.assertIn("120", card["note"])

    def test_the_note_shows_the_timeout_that_will_apply(self):
        card = tools.preview(self.ws, "run_command", {"command": "x", "timeout": 99999})
        self.assertIn(f"{tools.COMMAND_MAX_TIMEOUT} s", card["note"])

    def test_invisible_characters_are_shown(self):
        # Review M5: a bidi override can make a line read differently.
        card = tools.preview(self.ws, "write_file", {"path": "x.py", "content": "ok = 1 \u202e# hidden\n"})
        self.assertIn("⟨U+202E⟩", card["body"])
        self.assertNotIn("\u202e", card["body"])

    def test_a_change_too_big_to_show_is_refused_not_cut(self):
        # Review M5: what the user approves must be everything that happens.
        with mock.patch.object(tools, "PREVIEW_MAX_CHARS", 500):
            card = tools.preview(self.ws, "write_file", {"path": "big.txt", "content": "line\n" * 1000})
        self.assertEqual(card["kind"], "error")
        self.assertIn("smaller steps", card["body"])

    def test_an_encoding_or_line_ending_change_is_called_out(self):
        self.write("win.txt", "a\r\nb\r\n")
        card = tools.preview(self.ws, "write_file", {"path": "win.txt", "content": "a\nb\n"})
        self.assertIn("Line endings change", card["note"])
        with open(os.path.join(self.root, "legacy.txt"), "wb") as f:
            f.write("привет\n".encode("cp1251"))
        card = tools.preview(self.ws, "write_file", {"path": "legacy.txt", "content": "hi\n"})
        self.assertIn("saved as UTF-8", card["note"])

    def test_cards_carry_a_fingerprint(self):
        card = tools.preview(self.ws, "write_file", {"path": "new.txt", "content": "x"})
        self.assertEqual(card["fingerprint"], "absent")
        card = tools.preview(self.ws, "edit_file", {"path": "README.md", "old_text": "Some", "new_text": "Any"})
        self.assertRegex(card["fingerprint"], r"^\d+:[0-9a-f]{64}$")

    def test_problems_are_shown_before_asking(self):
        for name, arguments in (
            ("edit_file", {"path": "src/app.py", "old_text": "nope", "new_text": "x"}),
            ("write_file", {"path": "../secret/x", "content": "x"}),
            ("edit_file", {"path": "gone.py", "old_text": "a", "new_text": "b"}),
            ("run_command", {}),
        ):
            self.assertEqual(tools.preview(self.ws, name, arguments)["kind"], "error", name)

    def test_a_huge_diff_is_refused(self):
        with mock.patch.object(tools, "PREVIEW_MAX_CHARS", 6000):
            card = tools.preview(self.ws, "write_file", {"path": "big.txt", "content": "line\n" * 50000})
        self.assertEqual(card["kind"], "error")


if __name__ == "__main__":
    unittest.main()
