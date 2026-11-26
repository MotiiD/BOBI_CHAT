"""The tools a Code turn can use, confined to one folder (HANDOFF Tasks 19, 23).

They run in the APP, on the computer where the folder is -- never in the LLM
server, which may be on another machine (Task 23). The server only relays
the model's calls; app/code_runner.py executes them here.

Six tools, in two groups:

    run on their own        list_dir, read_file, search
    need the user's Allow   write_file, edit_file, run_command

The split is the owner's decision (HANDOFF v2, "Decisions"): looking is free,
changing anything -- a file, or the world, by running a command -- is asked
first. needs_approval() is the one place that says which is which.

How app/code_runner.py must use this module:

    if not needs_approval(name):            run(ws, name, args)
    else:
        card = preview(ws, name, args)
        if card["kind"] == "error":         answer the model with card["body"]
                                            -- never ask the user to approve it
        else, after the user's Allow:       run_approved(ws, name, args, card)

run() refuses the approval tools outright, so a loop that forgets to ask
cannot write anything.

The preview is the whole of what the user approves: an edit's diff is the
real diff against the file as it is, nothing in it is cut off (a change too
big to show in full is refused instead), invisible characters are made
visible, and run_approved() refuses a call that is not the one on the card,
or a write to a file that changed after the user looked at it.

Every path goes through Workspace.resolve(). It refuses network and device
paths BEFORE touching the file system -- on Windows, merely resolving
\\\\host\\share sends the user's credentials to that host -- and then
resolves links one at a time itself (_follow), accepting only targets that
are plain local paths: realpath and stat would follow a chain of links to a
network share inside the kernel. The two walking tools apply the same checks
to every folder and file they pass.

run_command cannot be confined the same way: a shell reaches whatever the
user can. Its boundary is the approval, plus a working folder, a timeout,
capped output, an environment without secrets, and (on Windows) a job object
so that nothing it starts outlives it.

Every tool returns a ToolResult and never raises. A bad path, a missing file
or a failed command is an answer the model should see and recover from.
"""

import difflib
import fnmatch
import hashlib
import itertools
import json
import math
import multiprocessing
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

# -- Limits --

MAX_OUTPUT_CHARS = 20_000          # any one tool result, as the model sees it
READ_DEFAULT_LINES = 400
READ_MAX_LINES = 2_000
MAX_LINE_CHARS = 2_000             # longer lines are cut when shown
MAX_READ_BYTES = 5 * 1024 * 1024   # read_file refuses bigger files outright
MAX_WRITE_CHARS = 1024 * 1024
LIST_MAX_ENTRIES = 400
LIST_MAX_DEPTH = 3
LIST_SCAN_LIMIT = 5_000            # entries read from one folder before sorting
SEARCH_MAX_MATCHES = 200
SEARCH_MAX_FILE_BYTES = 2 * 1024 * 1024
SEARCH_MAX_ENTRIES = 50_000        # files AND folders visited, matching or not
SEARCH_SECONDS = 10.0
REGEX_SECONDS = 10.0               # a regex search runs in a child process
COMMAND_DEFAULT_TIMEOUT = 60
COMMAND_MAX_TIMEOUT = 300
COMMAND_MAX_CHARS = 2_000
COMMAND_CAPTURE_BYTES = 256 * 1024
PREVIEW_MAX_CHARS = 200_000        # bigger changes are refused, not cut

# Folders nobody wants walked: version control, dependencies, caches.
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".tox", ".idea", ".vs",
}

# Environment variables a command never sees. The configured key variable is
# removed by name as well (Workspace(secret_env=...)). Defence in depth only:
# an approved command can read the user's files anyway.
_SECRET_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|_PWD$|CREDENTIAL|AUTH|COOKIE|_PAT$|^PAT$|DATABASE_URL|_DSN$",
    re.IGNORECASE,
)

# Names Windows treats as devices in ANY folder: "nul", "con.txt", "COM1.py".
_WINDOWS_DEVICES = re.compile(
    r"^(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?$", re.IGNORECASE
)

# Cloud placeholders (OneDrive "online-only"): reading one downloads it.
_FILE_ATTRIBUTE_OFFLINE = 0x1000
_FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_REMOTE_ATTRIBUTES = (
    _FILE_ATTRIBUTE_OFFLINE | _FILE_ATTRIBUTE_RECALL_ON_OPEN | _FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)

IS_WINDOWS = sys.platform == "win32"


class ToolError(Exception):
    """Something the model asked for that cannot be done, in words it can use."""


class ToolResult:
    """What one tool call produced.

    `output` goes back to the model as the tool message. `summary` is one
    line for the user ("Read app.py, lines 1-120"). `ok` False means the
    call failed; the model still gets `output`, explaining why.
    """

    def __init__(self, ok, output, summary):
        self.ok = ok
        self.output = _cap(output)
        self.summary = summary

    def as_dict(self):
        return {"ok": self.ok, "output": self.output, "summary": self.summary}

    def __repr__(self):
        return f"ToolResult(ok={self.ok}, summary={self.summary!r})"


def _cap(text, limit=MAX_OUTPUT_CHARS):
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[output cut: {len(text) - limit} more characters]"


def _failed(message, summary=None):
    return ToolResult(False, f"Error: {message}", summary or message)


def _number(value, default, low, high, name):
    """A whole number from the model, clamped -- or ToolError. JSON gives
    floats (1e999 is inf), booleans and strings too."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"{name} must be a number.")
    if isinstance(value, float) and not math.isfinite(value):
        raise ToolError(f"{name} must be a finite number.")
    return max(low, min(int(value), high))


# -- Links --

MAX_LINKS = 40


def _is_link(path, entry=None):
    """Asked without following anything (lstat / the directory entry)."""
    try:
        if entry is not None:
            return entry.is_symlink() or entry.is_junction()
        return os.path.islink(path) or os.path.isjunction(path)
    except OSError:
        return False


def _local_link_target(link):
    """Where the link at `link` points, if that is a plain local place:
    (anchor or None, relative parts). Raises ToolError otherwise.

    An allow-list, not a block-list: a relative target, "X:\\...", or
    "\\\\?\\X:\\..." / "\\??\\X:\\...". Everything else -- UNC, \\\\?\\UNC,
    \\\\?\\GLOBALROOT\\Device\\Mup, \\Device\\..., volume GUIDs, a root-relative
    "\\x" -- is refused, because merely following it would make Windows
    open whatever it names, network shares included.
    """
    try:
        target = os.readlink(link)
    except (OSError, ValueError):
        raise ToolError("That path goes through a link that cannot be read.")
    if not IS_WINDOWS:
        if target.startswith("//"):
            raise ToolError("That path goes through a link to a network location.")
        if target.startswith("/"):
            return "/", [p for p in target.split("/") if p]
        return None, [p for p in target.split("/") if p]

    target = target.replace("/", "\\")
    for prefix in ("\\\\?\\", "\\??\\"):
        if target.startswith(prefix):
            target = target[len(prefix):]
            if not re.match(r"[A-Za-z]:\\", target):
                raise ToolError("That path goes through a link to a network or device location.")
            break
    if re.match(r"[A-Za-z]:\\", target):
        return target[:3], [p for p in target[3:].split("\\") if p]
    if target.startswith("\\") or re.match(r"[A-Za-z]:", target):
        raise ToolError("That path goes through a link to a network or device location.")
    return None, [p for p in target.split("\\") if p]


def _link_is_network(path):
    """True if the link at `path` points anywhere but a plain local place."""
    try:
        _local_link_target(path)
        return False
    except ToolError:
        return True


def _follow(base, parts):
    """`parts` resolved from the real folder `base`, one component at a time.

    Every link met is read with readlink and checked by _local_link_target()
    BEFORE anything is opened through it: lstat only ever runs on a path
    whose every earlier component is already known to be a plain folder.
    realpath, exists and stat cannot be used for this -- they follow a chain
    of links (A -> B -> \\\\host\\share) inside the kernel, network and all.
    """
    current, queue, followed = base, list(parts), 0
    while queue:
        part = queue.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            current = os.path.dirname(current) or current
            continue
        candidate = os.path.join(current, part)
        try:
            info = os.lstat(candidate)
        except OSError:
            # Does not exist (yet). Keep walking rather than stopping: a later
            # ".." can climb back out of it onto something that does exist
            # -- possibly a link -- and that must be checked like any other.
            current = candidate
            continue
        is_link = stat.S_ISLNK(info.st_mode) or (
            IS_WINDOWS and os.path.isjunction(candidate)
        )
        if not is_link:
            current = candidate
            continue
        followed += 1
        if followed > MAX_LINKS:
            raise ToolError("That path goes through too many links.")
        anchor, target = _local_link_target(candidate)
        if anchor is not None:
            current = anchor
        queue = target + queue
    return current


# -- The workspace --

def open_workspace(path, secret_env=()):
    """A Workspace for a Code session's folder, or ToolError.

    The app checked this folder when it was chosen (api.clean_folder); it is
    checked again each time, because it may have been moved or deleted since.
    No message here names the path: they can reach the model.
    """
    if not isinstance(path, str) or not path.strip():
        raise ToolError("No folder was chosen for this Code session.")
    path = path.strip()
    if _network_spelling(path):
        raise ToolError("The session's folder is a network location; Code works on local folders.")
    if not os.path.isabs(path):
        raise ToolError("The session's folder is not an absolute path.")
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        raise ToolError("The session's folder does not exist any more.")
    return Workspace(real, secret_env)


def _network_spelling(path):
    """UNC, device and \\\\?\\ paths, however the slashes are mixed."""
    if IS_WINDOWS:
        path = path.replace("/", "\\")
        drive, _ = os.path.splitdrive(path)
        return path.startswith("\\\\") or bool(drive and not re.fullmatch(r"[A-Za-z]:", drive))
    return path.startswith("//")


class Workspace:
    def __init__(self, root, secret_env=()):
        self.root = os.path.realpath(root)
        names = {name for name in secret_env if name}
        self.secret_env = {n.upper() for n in names} if IS_WINDOWS else names

    # -- Paths --

    def resolve(self, path, must_exist=False):
        """The real absolute path for `path`, if it is inside the workspace.

        Checked in this order, and nothing touches the file system until the
        path has passed every check that can be made on its spelling alone:

          1. network and device paths (\\\\host\\share, \\/host/share, \\\\?\\...),
             NUL, drive-relative "C:foo", alternate data streams "a.txt:s",
             and Windows device names in any folder ("nul", "con.txt")
          2. where it points lexically: ".." out, or an absolute path
             elsewhere, is refused here
          3. every link on the way, read without following it: one pointing
             at a network location is refused
          4. where it really is, links followed: must still be inside
        """
        if not isinstance(path, str):
            raise ToolError("A path must be a string.")
        path = path.strip() or "."
        if "\x00" in path:
            raise ToolError("A path cannot contain a NUL character.")
        if _network_spelling(path):
            raise ToolError("Network and device paths are not allowed.")

        if IS_WINDOWS:
            drive, rest = os.path.splitdrive(path)
            if drive and not os.path.isabs(path):
                # "C:foo" is relative to drive C's current folder.
                raise ToolError("Use a path relative to the workspace, like 'src/app.py'.")
            if ":" in rest:
                raise ToolError("A path cannot contain ':' (alternate data streams).")
            for part in re.split(r"[\\/]+", rest):
                if _WINDOWS_DEVICES.match(part.rstrip(" .")):
                    raise ToolError(f"'{part}' is a reserved device name on Windows.")

        lexical = os.path.normpath(os.path.join(self.root, path))
        if not self._lexically_inside(lexical):
            raise self._outside(path)

        followed = _follow(self.root, os.path.relpath(lexical, self.root).split(os.sep))
        if not self._lexically_inside(followed):
            raise self._outside(path)
        # Every existing component is now a plain local folder, so realpath
        # only fixes the letter case -- it has no link left to follow.
        real = os.path.realpath(followed)
        if not self.contains(real):
            raise self._outside(path)
        if must_exist and not os.path.exists(real):
            raise ToolError(f"'{path}' does not exist.")
        return real

    def _outside(self, path):
        # The folder's NAME, never its path: this text goes to the model,
        # through a server that may be on another computer.
        name = os.path.basename(self.root.rstrip("\\/")) or "the chosen folder"
        return ToolError(
            f"'{path}' is outside the workspace. Tools can only use files inside "
            f"the folder '{name}', with paths relative to it."
        )

    def _lexically_inside(self, lexical):
        root = os.path.normcase(self.root)
        here = os.path.normcase(lexical)
        return here == root or here.startswith(root.rstrip(os.sep) + os.sep)

    def contains(self, real):
        """True if a REAL path (from realpath) is the root or inside it.

        Exact case: realpath returns the on-disk case, and a case-insensitive
        comparison would let a sibling "PROJ" pass for "proj" on a folder
        marked case-sensitive.
        """
        root = self.root
        return real == root or real.startswith(root.rstrip(os.sep) + os.sep)

    def safe_entry(self, entry):
        """(real path, stat) for a directory entry met while walking, or None
        if it leads outside the workspace or anywhere but a local place.
        The folder being walked must itself be a real (resolved) path."""
        try:
            followed = _follow(os.path.dirname(entry.path), [entry.name])
        except ToolError:
            return None
        if not self._lexically_inside(followed):
            return None
        real = os.path.realpath(followed)
        if not self.contains(real):
            return None
        try:
            return real, os.stat(real)
        except OSError:
            return None

    def relative(self, real):
        rel = os.path.relpath(real, self.root)
        return "." if rel == "." else rel.replace("\\", "/")

    def environment(self):
        """The environment a command runs with: this process's, minus secrets,
        with PATH as a new Command Prompt would have it right now."""
        env = {}
        for name, value in os.environ.items():
            key = name.upper() if IS_WINDOWS else name
            if key in self.secret_env or _SECRET_NAME.search(name):
                continue
            env[name] = value
        env["PYTHONIOENCODING"] = "utf-8"
        if IS_WINDOWS:
            # Without this, cmd.exe runs a "git.bat" sitting in the workspace
            # in place of the real git -- and the approval card cannot show it.
            env["NoDefaultCurrentDirectoryInExePath"] = "1"
            path_key = next((k for k in env if k.upper() == "PATH"), "Path")
            env[path_key] = current_windows_path(env.get(path_key, ""))
        return env


def _registry_path(root, subkey):
    try:
        import winreg

        with winreg.OpenKey(root, subkey) as key:
            value, kind = winreg.QueryValueEx(key, "Path")
    except (ImportError, OSError):
        return []
    if not isinstance(value, str):
        return []
    if kind == getattr(winreg, "REG_EXPAND_SZ", 2):
        value = winreg.ExpandEnvironmentStrings(value)
    return [p for p in value.split(";") if p.strip()]


def current_windows_path(process_path):
    """PATH as a Command Prompt opened NOW would see it.

    A process keeps the environment it was started with. BOBI is usually
    started from Explorer, the installer or the launcher, so a folder added
    to PATH afterwards -- Python, just installed -- is missing from every
    command it runs, while a new cmd window finds it. The system PATH, then
    the user's, are read fresh from the registry the way Windows builds a new
    process's PATH; entries only this process has (a virtualenv it was
    started from) are kept, after them.
    """
    try:
        import winreg
    except ImportError:
        return process_path
    fresh = (_registry_path(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")
             + _registry_path(winreg.HKEY_CURRENT_USER, "Environment"))
    if not fresh:
        return process_path
    seen, merged = set(), []
    for entry in fresh + process_path.split(";"):
        folded = os.path.normcase(entry.strip().rstrip("\\/"))
        if folded and folded not in seen:
            seen.add(folded)
            merged.append(entry.strip())
    return ";".join(merged)


# -- Reading text --

def _looks_binary(sample):
    return b"\x00" in sample


def _fingerprint(real):
    """What the file is right now, so a write can tell it changed since the
    user approved it. "absent" for a file that does not exist yet. Never
    opens anything but a regular file (a FIFO would block forever)."""
    try:
        info = os.stat(real)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unreadable"
    if not stat.S_ISREG(info.st_mode):
        return "special"
    digest = hashlib.sha256()
    try:
        with open(real, "rb") as f:
            remaining = MAX_READ_BYTES + 1
            while remaining > 0:
                chunk = f.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
    except OSError:
        return "unreadable"
    return f"{info.st_size}:{digest.hexdigest()}"


def _regular_file(real, path):
    try:
        info = os.stat(real)
    except OSError:
        raise ToolError(f"'{path}' cannot be read.")
    if stat.S_ISDIR(info.st_mode):
        raise ToolError(f"'{path}' is a folder. Use list_dir to see what is in it.")
    if not stat.S_ISREG(info.st_mode):
        raise ToolError(f"'{path}' is not a regular file.")
    return info


def _read_text(real, path=""):
    """A file's text for showing (invalid bytes replaced), or ToolError."""
    info = _regular_file(real, path or os.path.basename(real))
    if info.st_size > MAX_READ_BYTES:
        raise ToolError(
            f"The file is {info.st_size // 1024 // 1024} MB; files up to "
            f"{MAX_READ_BYTES // 1024 // 1024} MB can be read. Use search to find the part you need."
        )
    with open(real, "rb") as f:
        raw = f.read(MAX_READ_BYTES + 1)
    if len(raw) > MAX_READ_BYTES:
        raise ToolError("The file grew past the size that can be read.")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if _looks_binary(raw[:8192]):
        raise ToolError("This is a binary file, not text.")
    return raw.decode("utf-8-sig", errors="replace")


def _read_utf8_exactly(real, path):
    """(text, had_bom) for a file that is valid UTF-8, or ToolError. Used by
    the tools that write the file back: replacing undecodable bytes would
    rewrite every one of them, far from the lines the diff shows."""
    info = _regular_file(real, path)
    if info.st_size > MAX_READ_BYTES:
        raise ToolError("The file is too large to edit.")
    with open(real, "rb") as f:
        raw = f.read(MAX_READ_BYTES + 1)
    if _looks_binary(raw[:8192]) or raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ToolError(
            "This file is not UTF-8 text, so it cannot be edited here. "
            "Use run_command with a tool that keeps its encoding."
        )
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        return raw[3 if bom else 0:].decode("utf-8"), bom
    except UnicodeDecodeError:
        raise ToolError(
            "This file is not valid UTF-8 (perhaps an older encoding), so it cannot "
            "be edited here without damaging it."
        )


def _newline_of(text):
    return "\r\n" if "\r\n" in text else "\n"


# -- The read-only tools --

def list_dir(ws, path=".", depth=None):
    real = ws.resolve(path, must_exist=True)
    if not os.path.isdir(real):
        raise ToolError(f"'{path}' is a file, not a folder. Use read_file to read it.")
    depth = _number(depth, 1, 1, LIST_MAX_DEPTH, "depth")

    lines, shown, more = [], 0, False
    visited = {real}

    def walk(folder, level):
        nonlocal shown, more
        indent = "  " * level
        try:
            with os.scandir(folder) as it:
                entries = list(itertools.islice(it, LIST_SCAN_LIMIT + 1))
        except OSError as exc:
            lines.append(f"{indent}[cannot list: {exc.strerror}]")
            return
        if len(entries) > LIST_SCAN_LIMIT:
            entries = entries[:LIST_SCAN_LIMIT]
            more = True
        safe = []
        for entry in entries:
            found = ws.safe_entry(entry)
            safe.append((entry, found))
        safe.sort(key=lambda item: (not (item[1] and stat.S_ISDIR(item[1][1].st_mode)),
                                    item[0].name.lower()))
        for entry, found in safe:
            if shown >= LIST_MAX_ENTRIES:
                more = True
                return
            shown += 1
            if found is None:
                lines.append(f"{indent}{entry.name}  (link to outside the workspace, not followed)")
                continue
            target, info = found
            if stat.S_ISDIR(info.st_mode):
                skipped = entry.name in SKIP_DIRS or target in visited
                lines.append(f"{indent}{entry.name}/" + ("  (not expanded)" if skipped else ""))
                if level + 1 < depth and not skipped:
                    visited.add(target)
                    walk(target, level + 1)
            else:
                lines.append(f"{indent}{entry.name}  ({_size(info.st_size)})")

    walk(real, 0)
    rel = ws.relative(real)
    if not lines:
        lines.append("(empty folder)")
    if more:
        lines.append(f"...[stopped at {LIST_MAX_ENTRIES} entries; list a subfolder for more]")
    return ToolResult(True, f"{rel}/\n" + "\n".join(lines), f"Listed {rel}")


def read_file(ws, path, offset=None, limit=None):
    real = ws.resolve(path, must_exist=True)
    text = _read_text(real, path)
    lines = text.splitlines()
    total = len(lines)

    offset = _number(offset, 1, 1, 10**9, "offset")
    limit = _number(limit, READ_DEFAULT_LINES, 1, READ_MAX_LINES, "limit")
    if total and offset > total:
        raise ToolError(f"The file has {total} lines; offset {offset} is past the end.")

    chosen = lines[offset - 1: offset - 1 + limit]
    width = len(str(offset + len(chosen)))
    body = "\n".join(
        f"{offset + i:>{width}}  {line[:MAX_LINE_CHARS]}"
        + (" ...[line cut]" if len(line) > MAX_LINE_CHARS else "")
        for i, line in enumerate(chosen)
    )
    last = offset + len(chosen) - 1
    rel = ws.relative(real)
    header = f"{rel} (lines {offset}-{last} of {total})" if total else f"{rel} (empty file)"
    if last < total:
        header += f" -- call read_file with offset={last + 1} for more"
    summary = f"Read {rel}" + (f", lines {offset}-{last}" if total and (offset > 1 or last < total) else "")
    return ToolResult(True, header + "\n" + body, summary)


def search(ws, pattern, path=".", glob=None, regex=False):
    if not isinstance(pattern, str) or not pattern:
        raise ToolError("search needs a non-empty pattern.")
    if glob is not None and not isinstance(glob, str):
        raise ToolError("glob must be a string, like *.py")
    real = ws.resolve(path, must_exist=True)

    if regex is True:
        try:
            re.compile(pattern)
        except (re.error, OverflowError, RecursionError) as exc:
            raise ToolError(f"Invalid regular expression: {exc}")
        found = _regex_in_child(ws.root, real, pattern, glob)
    else:
        needle = pattern.lower()
        found = _scan(ws, real, lambda line: needle in line.lower(), glob)

    matches, stopped = found
    where = ws.relative(real)
    if not matches:
        text = f"No matches for {pattern!r} in {where}."
        if stopped:
            text += f" (The search stopped early: {stopped}.)"
        return ToolResult(True, text, f"Searched for {pattern!r}: no matches")
    note = f"\n...[stopped early: {stopped}; narrow the search]" if stopped else ""
    count = f"{len(matches)}{'+' if stopped else ''} match{'es' if len(matches) != 1 else ''}"
    return ToolResult(True, "\n".join(matches) + note, f"Searched for {pattern!r}: {count}")


def _scan(ws, start, test, glob, deadline_seconds=SEARCH_SECONDS):
    """(matches, why it stopped early or None). Bounded by matches, entries
    visited (matching the glob or not), and time."""
    budget = {"entries": 0, "deadline": time.monotonic() + deadline_seconds}
    matches = []

    def over():
        if budget["entries"] > SEARCH_MAX_ENTRIES:
            return f"more than {SEARCH_MAX_ENTRIES} files and folders"
        if time.monotonic() > budget["deadline"]:
            return f"{deadline_seconds:.0f} seconds passed"
        return None

    if os.path.isfile(start):
        files = iter([(start, os.stat(start))])
    else:
        files = _walk_files(ws, start, budget)

    for real, info in files:
        stopped = over()
        if stopped:
            return matches, stopped
        rel = ws.relative(real)
        if glob and not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(os.path.basename(real), glob)):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > SEARCH_MAX_FILE_BYTES:
            continue
        if getattr(info, "st_file_attributes", 0) & _REMOTE_ATTRIBUTES:
            continue
        try:
            with open(real, "rb") as f:
                raw = f.read(SEARCH_MAX_FILE_BYTES + 1)
        except OSError:
            continue
        if len(raw) > SEARCH_MAX_FILE_BYTES or _looks_binary(raw[:8192]):
            continue
        for number, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            if test(line[:MAX_LINE_CHARS]):
                matches.append(f"{rel}:{number}: {line.strip()[:300]}")
                if len(matches) >= SEARCH_MAX_MATCHES:
                    return matches, f"{SEARCH_MAX_MATCHES} matches"
    return matches, over()


def _walk_files(ws, folder, budget):
    """(real path, stat) for every file under `folder` that is really inside
    the workspace.

    Not os.walk: it stats links to classify them -- following a link to a
    network location -- and on Windows it descends into junctions. Every
    entry here goes through Workspace.safe_entry(), and each real folder is
    visited once, so a link loop cannot recurse forever.
    """
    visited = {folder}
    stack = [folder]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        folders = []
        for entry in entries:
            budget["entries"] += 1
            if budget["entries"] > SEARCH_MAX_ENTRIES or time.monotonic() > budget["deadline"]:
                return
            if entry.name in SKIP_DIRS:
                continue
            found = ws.safe_entry(entry)
            if found is None:
                continue
            real, info = found
            if stat.S_ISDIR(info.st_mode):
                if real not in visited:
                    visited.add(real)
                    folders.append(real)
            else:
                yield real, info
        stack.extend(reversed(folders))


def _regex_worker(conn, root, start, pattern, glob):
    """Runs in a child process: a regex can backtrack for longer than anyone
    will wait, and Python's re cannot be interrupted -- a child can."""
    try:
        matcher = re.compile(pattern)
        conn.send(_scan(Workspace(root), start, matcher.search, glob, REGEX_SECONDS + 5))
    except Exception as exc:
        conn.send(([], f"the search failed ({type(exc).__name__})"))
    finally:
        conn.close()


def _regex_in_child(root, start, pattern, glob):
    ctx = multiprocessing.get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    worker = ctx.Process(
        target=_regex_worker, args=(send, root, start, pattern, glob), daemon=True
    )
    try:
        worker.start()
    except OSError as exc:
        raise ToolError("A regular-expression search could not start; search for plain text.")
    send.close()
    try:
        if receive.poll(REGEX_SECONDS):
            return receive.recv()
        raise ToolError(
            f"The regular expression took longer than {REGEX_SECONDS:.0f} seconds and was "
            "stopped. Use a simpler pattern, or search for plain text."
        )
    except EOFError:
        raise ToolError("The regular-expression search stopped unexpectedly.")
    finally:
        receive.close()
        if worker.is_alive():
            worker.terminate()
        worker.join(5)


# -- The tools that need approval --

def write_file(ws, path, content):
    if not isinstance(content, str):
        raise ToolError("write_file needs the file's full content as a string.")
    if len(content) > MAX_WRITE_CHARS:
        raise ToolError("That content is too large to write in one call.")
    real = ws.resolve(path)
    if os.path.isdir(real):
        raise ToolError(f"'{path}' is a folder.")
    existed = os.path.exists(real)
    os.makedirs(os.path.dirname(real), exist_ok=True)
    _write_atomic(real, content)
    rel = ws.relative(real)
    lines = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
    verb = "Overwrote" if existed else "Created"
    return ToolResult(True, f"{verb} {rel} ({lines} lines).", f"{verb} {rel}")


def edit_file(ws, path, old_text, new_text):
    real = ws.resolve(path, must_exist=True)
    current, after = _plan_edit(real, path, old_text, new_text)
    _write_atomic(real, after)
    rel = ws.relative(real)
    return ToolResult(True, f"Edited {rel}.", f"Edited {rel}")


def _plan_edit(real, path, old_text, new_text):
    """(text now, text after) with the file's own line endings and BOM, or
    ToolError. preview() and edit_file() both use this, so the diff the user
    approves is exactly the change that is written."""
    if not isinstance(old_text, str) or not old_text:
        raise ToolError("edit_file needs old_text: the exact text to replace.")
    if not isinstance(new_text, str):
        raise ToolError("edit_file needs new_text (use \"\" to delete).")
    current, bom = _read_utf8_exactly(real, path)

    old, new = old_text, new_text
    if _newline_of(current) == "\r\n":
        # The model almost always writes "\n". In a CRLF file both sides are
        # CRLF, so a matched one-liner cannot slip LF lines into it -- a
        # change the diff, which compares lines, would never show.
        old = old_text.replace("\r\n", "\n").replace("\n", "\r\n")
        new = new_text.replace("\r\n", "\n").replace("\n", "\r\n")

    count = current.count(old)
    if count == 1:
        after = current.replace(old, new, 1)
    elif count > 1:
        raise _ambiguous(count)
    else:
        # Not as written. Models get old_text wrong in a few predictable ways;
        # each is tried in turn, and still only ever ONE place may match.
        after = _edit_by_lines(current, old_text, new_text)
        if after is None:
            raise ToolError(_not_found(current, old_text))
    prefix = "\ufeff" if bom else ""
    return prefix + current, prefix + after


def _ambiguous(count):
    return ToolError(
        f"old_text appears {count} times. Include more of the surrounding lines "
        "so it matches exactly one place."
    )


_NUMBERED = re.compile(r"^ *(\d+)(?:  |\t)")


def _without_line_numbers(lines, consecutive):
    """`lines` with read_file's "  12  " prefixes taken off, or None if they do
    not all have one. For old_text the numbers must also run 1, 2, 3...: that
    is what makes this a copy of read_file's output and not data that starts
    with numbers."""
    numbers, stripped = [], []
    for line in lines:
        if not line.strip():
            stripped.append("")
            continue
        found = _NUMBERED.match(line)
        if not found:
            return None
        numbers.append(int(found.group(1)))
        stripped.append(line[found.end():])
    if not numbers:
        return None
    if consecutive and numbers != list(range(numbers[0], numbers[0] + len(numbers))):
        return None
    return stripped


def _trim_blank_ends(lines):
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end], start, len(lines) - end


def _indent(line):
    return line[:len(line) - len(line.lstrip(" \t"))]


def _edit_by_lines(current, old_text, new_text):
    """The edit, matched line by line where an exact match failed -- or None.

    Tried in order, each needing exactly one match in the file:
      1. old_text copied WITH read_file's line numbers (they are not in the
         file); numbers in new_text are dropped too;
      2. trailing spaces differing;
      3. the whole block indented differently -- new_text is then shifted by
         the same amount, so the file's own indentation is kept.
    """
    nl = _newline_of(current)
    lines = current.split(nl)
    want_all = old_text.replace("\r\n", "\n").split("\n")
    new_all = new_text.replace("\r\n", "\n").split("\n")

    attempts = [(want_all, new_all)]
    numbered = _without_line_numbers(want_all, consecutive=True)
    if numbered is not None:
        # Numbers came along in old_text, so any in new_text did too -- line
        # by line, since lines the model added have none.
        attempts.insert(0, (numbered, [_NUMBERED.sub("", line, count=1) for line in new_all]))

    for want_raw, new_raw in attempts:
        want, lead, trail = _trim_blank_ends(want_raw)
        if not want:
            continue
        new_lines = list(new_raw)
        # The blank lines trimmed from old_text's ends come off new_text too,
        # where new_text has them, so the lines around the edit are kept.
        for _ in range(lead):
            if new_lines and not new_lines[0].strip():
                new_lines.pop(0)
        for _ in range(trail):
            if new_lines and not new_lines[-1].strip():
                new_lines.pop()

        for same in (_same_ignoring_trailing_space, _same_ignoring_indent):
            spots = [i for i in range(len(lines) - len(want) + 1)
                     if same(lines[i:i + len(want)], want) is not None]
            if len(spots) > 1:
                raise _ambiguous(len(spots))
            if spots:
                i = spots[0]
                shift = same(lines[i:i + len(want)], want)
                if shift:
                    have, gave = shift
                    new_lines = [have + line[len(gave):] if line.startswith(gave) else line
                                 for line in new_lines]
                replacement = [] if new_text == "" else new_lines
                return nl.join(lines[:i] + replacement + lines[i + len(want):])
    return None


def _same_ignoring_trailing_space(have, want):
    """() if the lines match but for trailing spaces, else None."""
    if all(h.rstrip() == w.rstrip() for h, w in zip(have, want)):
        return ()
    return None


def _same_ignoring_indent(have, want):
    """(file indent, model indent) if every non-blank line matches once one
    fixed indent is swapped for another -- the whole block shifted -- else
    None."""
    pair = None
    for h, w in zip(have, want):
        if not h.strip() and not w.strip():
            continue
        if h.strip() != w.strip():
            return None
        hi, wi = _indent(h), _indent(w)
        # The common tail of the two indents is the block's own nesting;
        # what is left in front is the shift.
        k = 0
        while k < min(len(hi), len(wi)) and hi[len(hi) - 1 - k] == wi[len(wi) - 1 - k]:
            k += 1
        this = (hi[:len(hi) - k], wi[:len(wi) - k])
        if pair is None:
            pair = this
        elif this != pair:
            return None
    if pair is None or pair == ("", ""):
        return None            # nothing to shift: the trailing-space check covers it
    return pair


def _not_found(current, old_text):
    """The not-found error, with the part of the file that looks most like
    old_text, exactly as it is now -- so the model can fix its old_text in
    the next step without spending a round trip on read_file."""
    message = ("old_text was not found in the file. Copy it exactly from the file, "
               "including indentation, and without read_file's line numbers.")
    lines = current.replace("\r\n", "\n").split("\n")
    want = [w for w in old_text.replace("\r\n", "\n").split("\n")]
    want, _, _ = _trim_blank_ends(want)
    if not want or len(lines) > 20_000:
        return message
    want = [_NUMBERED.sub("", w, count=1) for w in want] \
        if _without_line_numbers(want, consecutive=True) is not None else want

    import difflib

    first = next(w.strip() for w in want if w.strip())
    scores = []
    for i, line in enumerate(lines):
        matcher = difflib.SequenceMatcher(None, first, line.strip(), autojunk=False)
        if matcher.real_quick_ratio() >= 0.5 and matcher.quick_ratio() >= 0.5:
            scores.append((matcher.ratio(), i))
    if not scores:
        return message
    scores.sort(reverse=True)
    target = "\n".join(w.strip() for w in want)
    best, start = 0.0, None
    for _, i in scores[:5]:
        window = "\n".join(line.strip() for line in lines[i:i + len(want)])
        ratio = difflib.SequenceMatcher(None, target, window, autojunk=False).ratio()
        if ratio > best:
            best, start = ratio, i
    if start is None or best < 0.5:
        return message
    end = min(len(lines), start + len(want) + 2)
    shown = lines[max(0, start - 2):end][:60]
    text = "\n".join(line[:MAX_LINE_CHARS] for line in shown)
    if len(text) > 4000:
        text = text[:4000] + "\n...[cut]"
    return (f"{message}\nThe closest text in the file now is at lines {max(0, start - 2) + 1}-"
            f"{max(0, start - 2) + len(shown)} (shown exactly, without line numbers):\n"
            f"-----\n{text}\n-----\n"
            "If edits to this file keep failing, write the whole file with write_file instead.")


def _write_atomic(real, text):
    """Write through a fresh temporary file in the same folder.

    mkstemp creates the name exclusively: a planted "<file>.tmp" link
    pointing elsewhere cannot catch the write, as a fixed name could.
    """
    _check_writable(real)
    folder = os.path.dirname(real)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".bobi-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        # mkstemp makes the file private (0600); a rewritten file keeps the
        # permissions it had, and a new one gets the usual default.
        if os.path.isfile(real):
            shutil.copymode(real, tmp)
        elif not IS_WINDOWS:
            os.chmod(tmp, 0o666 & ~_UMASK)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.chmod(tmp, stat.S_IREAD | stat.S_IWRITE)
            os.remove(tmp)
        except OSError:
            pass
        raise


def _check_writable(real):
    if os.path.isfile(real) and not os.access(real, os.W_OK):
        raise ToolError("The file is read-only, so it was not changed.")


# Read once, while the server is still starting: os.umask() can only be read
# by setting it, and setting it later would race any thread creating files.
if IS_WINDOWS:
    _UMASK = 0
else:
    _UMASK = os.umask(0o022)
    os.umask(_UMASK)


def _hidden(ch):
    """Characters that do not look like what they are: controls, format
    characters (bidi overrides, zero-width), line/paragraph separators,
    private-use and unassigned code points, spaces other than " ", the
    Unicode default-ignorable set (combining grapheme joiner, variation
    selectors, ...), and the letters that render blank."""
    if ch == " ":
        return False
    if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp", "Zs", "Co", "Cn"):
        return True
    code = ord(ch)
    return ch in _BLANK_LETTERS or any(lo <= code <= hi for lo, hi in _IGNORABLE)


_BLANK_LETTERS = {"\u115f", "\u1160", "\u3164", "\uffa0", "\u2800"}

# Unicode's Default_Ignorable_Code_Point property (DerivedCoreProperties.txt);
# the stdlib has no lookup for it. Ranges already caught by category above are
# included anyway, so this list reads the same as the standard's.
_IGNORABLE = [
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
]


def _check_command(command):
    """The command as it will run, or ToolError. One line, nothing invisible,
    short enough to be read in full on the approval card."""
    if not isinstance(command, str) or not command.strip():
        raise ToolError("run_command needs a command.")
    if len(command) > COMMAND_MAX_CHARS:
        raise ToolError(f"Commands are limited to {COMMAND_MAX_CHARS} characters.")
    for ch in command:
        if ch in "\r\n\u2028\u2029":
            raise ToolError("Run one command line; join steps with && instead of new lines.")
        if ch != "\t" and _hidden(ch):
            raise ToolError(f"The command contains an invisible character (U+{ord(ch):04X}).")
    return command.strip()


def _command_timeout(value):
    return _number(value, COMMAND_DEFAULT_TIMEOUT, 1, COMMAND_MAX_TIMEOUT, "timeout")


def run_command(ws, command, timeout=None, on_output=None, stop=None):
    """Run one approved command line in the workspace.

    `on_output(text)` (optional) is called about once a second with the
    output so far -- the app shows it live. `stop` (optional, an Event) ends
    the command early when set: the user's Stop. Either way the model gets
    what was printed, so an error it shows can be acted on without waiting
    out the timeout.
    """
    command = _check_command(command)
    timeout = _command_timeout(timeout)

    options = {}
    if IS_WINDOWS:
        # Created suspended, put in the job, THEN started: a process that
        # ran first could start a child before the job existed, and that
        # child would outlive everything.
        options["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                    | subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED)
    else:
        options["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            command, shell=True, cwd=ws.root, env=ws.environment(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            **options,
        )
    except OSError as exc:
        return _failed(f"The command could not be started: {exc.strerror or type(exc).__name__}",
                       "Command could not start")
    job = None
    if IS_WINDOWS:
        job = _JobObject.attach(proc)
        if not _resume(proc):
            _stop_everything(proc, job)
            return _failed("The command could not be started.", "Command could not start")

    capture = _Capture()
    reader = threading.Thread(target=capture.drain, args=(proc.stdout.fileno(),),
                              name="bobi-command-output", daemon=True)
    reader.start()

    started = time.monotonic()
    timed_out = stopped = False
    shown = -1
    try:
        while True:
            try:
                proc.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                pass
            if stop is not None and stop.is_set():
                stopped = True
                break
            if time.monotonic() - started >= timeout:
                timed_out = True
                break
            if on_output is not None and capture.total != shown and \
                    time.monotonic() - capture.reported_at >= 1.0:
                shown = capture.total
                capture.reported_at = time.monotonic()
                try:
                    on_output(capture.live_text())
                except Exception:
                    pass        # the display must never break the command
    finally:
        # Stops everything the command started, finished or not: a server it
        # launched in the background would otherwise keep running, holding
        # the output pipe open, and the wait below would never end.
        _stop_everything(proc, job)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    reader.join(5)

    output = capture.text()
    short = command.splitlines()[0][:80]
    seconds = int(time.monotonic() - started)
    if stopped:
        return ToolResult(
            False,
            _cap_both_ends(f"The user stopped the command after {seconds} seconds. "
                           f"What it printed until then:\n{output}".strip()),
            f"Ran `{short}` (stopped by you after {seconds}s)",
        )
    if timed_out:
        return ToolResult(
            False,
            _cap_both_ends(f"The command was stopped after {timeout} seconds.\n{output}".strip()),
            f"Ran `{short}` (stopped after {timeout}s)",
        )
    code = proc.returncode
    text = f"Exit code {code}\n{output}" if output else f"Exit code {code} (no output)"
    return ToolResult(code == 0, _cap_both_ends(text), f"Ran `{short}` (exit {code})")


COMMAND_HEAD_BYTES = 64 * 1024
LIVE_OUTPUT_CHARS = 4_000


class _Capture:
    """A command's output, kept to a fixed size as it arrives: the first
    COMMAND_HEAD_BYTES and the LAST bytes up to COMMAND_CAPTURE_BYTES in all.
    The end matters most -- that is where an error and its traceback are --
    and communicate() would hold everything a runaway command printed."""

    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.dropped = 0
        self.total = 0
        self.reported_at = 0.0
        self._lock = threading.Lock()
        self._tail_room = COMMAND_CAPTURE_BYTES - COMMAND_HEAD_BYTES

    def drain(self, fd):
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            with self._lock:
                self.total += len(chunk)
                room = COMMAND_HEAD_BYTES - len(self.head)
                if room > 0:
                    self.head.extend(chunk[:room])
                    chunk = chunk[room:]
                self.tail.extend(chunk)
                extra = len(self.tail) - self._tail_room
                if extra > 0:
                    del self.tail[:extra]
                    self.dropped += extra

    def live_text(self):
        """The end of what was printed so far, for the live view."""
        with self._lock:
            raw = bytes(self.head + self.tail) if not self.dropped else bytes(self.tail)
        text = raw.decode("utf-8", errors="replace")
        return text[-LIVE_OUTPUT_CHARS:]

    def text(self):
        with self._lock:
            head, tail, dropped = bytes(self.head), bytes(self.tail), self.dropped
        if not dropped:
            return _decode_output(head + tail).strip()
        # The note goes first: the result is later cut to MAX_OUTPUT_CHARS
        # from the middle, and a note in the middle is what would be cut.
        return (f"[{dropped} bytes of output were not kept: the start and the end are "
                "shown.]\n" + _decode_output(head).strip()
                + "\n...[bytes not kept]...\n" + _decode_output(tail).strip())


def _cap_both_ends(text, limit=MAX_OUTPUT_CHARS):
    """`text` cut to `limit` keeping its start AND its end -- a command's
    error is usually the last thing it prints."""
    if len(text) <= limit:
        return text
    head = limit // 5
    tail = limit - head - 100
    return (text[:head] + f"\n...[output cut: {len(text) - head - tail} characters in the "
            "middle not shown]...\n" + text[-tail:])


def _stop_everything(proc, job):
    if job is not None:
        job.close()                 # KILL_ON_JOB_CLOSE ends every process in it
    if IS_WINDOWS:
        if proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass
    else:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


_CREATE_SUSPENDED = 0x00000004


def _resume(proc):
    """Start a process created suspended. NtResumeProcess resumes every
    thread of it; Popen does not keep the thread handle ResumeThread needs."""
    try:
        import ctypes
        from ctypes import wintypes

        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        return ntdll.NtResumeProcess(int(proc._handle)) >= 0
    except (OSError, AttributeError, ValueError):
        return False


class _JobObject:
    """A Windows job object that kills every process in it when closed."""

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JobObjectExtendedLimitInformation = 9

    def __init__(self, handle, kernel32):
        self._handle = handle
        self._kernel32 = kernel32

    @classmethod
    def attach(cls, proc):
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]

            class Basic(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class Extended(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", Basic),
                    ("IoInfo", ctypes.c_ulonglong * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return None
            info = Extended()
            info.BasicLimitInformation.LimitFlags = cls._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                handle, cls._JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info),
            ) and k32.AssignProcessToJobObject(handle, int(proc._handle))
            if not ok:
                k32.CloseHandle(handle)
                return None
            return cls(handle, k32)
        except (OSError, AttributeError, ValueError):
            return None

    def close(self):
        if self._handle:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


def _decode_output(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        # cmd's built-ins write in the console code page, not UTF-8.
        return raw.decode("oem" if IS_WINDOWS else "latin-1", errors="replace")


def _size(n):
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


# -- The registry --

_SHELL = "cmd.exe" if IS_WINDOWS else "/bin/sh"

TOOLS = {
    "list_dir": {
        "run": list_dir,
        "approval": False,
        "description": "List the files and folders in a folder of the workspace.",
        "parameters": {
            "path": {"type": "string", "description": "Folder, relative to the workspace. Default: the workspace itself."},
            "depth": {"type": "integer", "description": f"How many levels to expand, 1-{LIST_MAX_DEPTH}. Default 1."},
        },
        "required": [],
    },
    "read_file": {
        "run": read_file,
        "approval": False,
        "description": (
            f"Read a text file with line numbers, up to {READ_MAX_LINES} lines at a time. "
            "Use offset to continue a long file. The line numbers are for reference only: "
            "they are not part of the file, so never copy them into edit_file."
        ),
        "parameters": {
            "path": {"type": "string", "description": "File, relative to the workspace."},
            "offset": {"type": "integer", "description": "First line to read (1-based). Default 1."},
            "limit": {"type": "integer", "description": f"How many lines. Default {READ_DEFAULT_LINES}."},
        },
        "required": ["path"],
    },
    "search": {
        "run": search,
        "approval": False,
        "description": (
            "Find lines containing a text in the workspace's files. Case-insensitive "
            "unless regex is true. Returns path:line: text."
        ),
        "parameters": {
            "pattern": {"type": "string", "description": "Text to find, or a Python regular expression if regex is true."},
            "path": {"type": "string", "description": "Folder or file to search. Default: the whole workspace."},
            "glob": {"type": "string", "description": "Only files matching this, e.g. *.py"},
            "regex": {"type": "boolean", "description": "Treat pattern as a regular expression. Default false."},
        },
        "required": ["pattern"],
    },
    "write_file": {
        "run": write_file,
        "approval": True,
        "description": (
            "Create a file, or replace a file's entire content (saved as UTF-8). The user "
            "is shown it and allows it in the app; do not ask in your reply, just call it. To change part of an existing file, use edit_file."
        ),
        "parameters": {
            "path": {"type": "string", "description": "File, relative to the workspace. Missing folders are created."},
            "content": {"type": "string", "description": "The complete new content of the file."},
        },
        "required": ["path", "content"],
    },
    "edit_file": {
        "run": edit_file,
        "approval": True,
        "description": (
            "Replace one exact piece of text in a UTF-8 file. old_text must match exactly "
            "one place in the file, including indentation. The app asks the user to allow it; do not ask in your reply, just call it."
        ),
        "parameters": {
            "path": {"type": "string", "description": "File, relative to the workspace."},
            "old_text": {"type": "string", "description": "The exact text to replace, copied from the file WITHOUT read_file's line numbers."},
            "new_text": {"type": "string", "description": "What to put in its place."},
        },
        "required": ["path", "old_text", "new_text"],
    },
    "run_command": {
        "run": run_command,
        "approval": True,
        "description": (
            "Run one shell command line (the shell named in the system prompt) in the "
            "workspace folder and return its output. The app asks the user to allow it; do not ask in your reply, just call it. "
            "Nothing can be typed into it, and anything it starts is stopped when it "
            "finishes, so do not run interactive programs or background servers."
        ),
        "parameters": {
            "command": {"type": "string", "description": f"One command line, at most {COMMAND_MAX_CHARS} characters."},
            "timeout": {"type": "integer", "description": f"Seconds before it is stopped, up to {COMMAND_MAX_TIMEOUT}. Default {COMMAND_DEFAULT_TIMEOUT}."},
        },
        "required": ["command"],
    },
}


def definitions():
    """The tools, as OpenAI function definitions.

    The LLM server sends its own copy of these to the model
    (server/tool_specs.py) -- the two halves share no code but the queue.
    tests/test_code_runner.py pins the two to each other.
    """
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": spec["description"],
                "parameters": {
                    "type": "object",
                    "properties": spec["parameters"],
                    "required": spec["required"],
                },
            },
        }
        for name, spec in TOOLS.items()
    ]


def environment(ws):
    """What the model is told about where it works: folder NAME, OS, shell.
    Never the full path -- the server has no use for one, and it may be on
    another machine."""
    return {
        "folder": os.path.basename(ws.root.rstrip("\\/")) or ws.root,
        "os": f"{platform.system()} {platform.release()}".strip(),
        "shell": _SHELL,
    }


def needs_approval(name):
    """True unless `name` is a known read-only tool. Unknown means asked."""
    spec = TOOLS.get(name)
    return True if spec is None else spec["approval"]


def _arguments(name, arguments):
    """The call's arguments, checked against the tool's own parameter list."""
    spec = TOOLS.get(name)
    if spec is None:
        raise ToolError(f"There is no tool called {name!r}. Available: {', '.join(TOOLS)}.")
    if arguments is None:
        raise ToolError("The arguments were not valid JSON. Send them as a JSON object.")
    if not isinstance(arguments, dict):
        raise ToolError("The arguments must be a JSON object.")
    unknown = set(arguments) - set(spec["parameters"])
    if unknown:
        raise ToolError(f"Unknown argument(s) for {name}: {', '.join(sorted(unknown))}.")
    missing = [p for p in spec["required"] if p not in arguments]
    if missing:
        raise ToolError(f"{name} needs: {', '.join(missing)}.")
    return spec, arguments


def _call_digest(name, arguments):
    """Ties an approval card to one exact call."""
    try:
        text = json.dumps([name, arguments], sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        text = repr((name, arguments))
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def run(ws, name, arguments):
    """Run one READ-ONLY tool call. Always a ToolResult -- never an exception.

    A tool that needs approval is refused here: those run only through
    run_approved(), with the card the user said yes to.
    """
    if needs_approval(name):
        return _failed(f"{name} needs the user's approval first.", f"{name}: not approved")
    return _run(ws, name, arguments)


def run_approved(ws, name, arguments, card, on_output=None, stop=None):
    """Run a call the user allowed, after checking it is still what they saw.

    `card` is what preview() returned for this exact call. Refused if the call
    is not the one on the card, or -- for a write or edit -- if the file is no
    longer what the diff was made from. `on_output` and `stop` reach
    run_command only (see there); they are the app's, never the model's --
    _arguments() refuses any argument the tool does not list.
    """
    try:
        if not isinstance(card, dict) or card.get("kind") not in ("diff", "command"):
            raise ToolError("Nothing was approved for this call.")
        if card.get("call") != _call_digest(name, arguments):
            raise ToolError("This is not the call that was approved.")
        _, arguments = _arguments(name, arguments)
        if name in ("write_file", "edit_file"):
            real = ws.resolve(arguments["path"])
            if _fingerprint(real) != card.get("fingerprint"):
                raise ToolError(
                    "The file changed after the user was asked, so nothing was written. "
                    "Read it again and propose the change again."
                )
    except ToolError as exc:
        return _failed(str(exc), f"{name}: {exc}")
    except Exception as exc:
        return _failed(f"{name} failed unexpectedly ({type(exc).__name__}).", f"{name} failed")
    hooks = {"on_output": on_output, "stop": stop} if name == "run_command" else {}
    return _run(ws, name, arguments, **hooks)


def _run(ws, name, arguments, **hooks):
    try:
        spec, arguments = _arguments(name, arguments)
        return spec["run"](ws, **arguments, **hooks)
    except ToolError as exc:
        return _failed(str(exc), f"{name}: {exc}")
    except OSError as exc:
        return _failed(f"{name} failed: {exc.strerror or type(exc).__name__}", f"{name} failed")
    except Exception as exc:
        return _failed(f"{name} failed unexpectedly ({type(exc).__name__}).", f"{name} failed")


# -- What the user approves --

def _visible(text):
    """Text with invisible characters shown: a bidi override or zero-width
    space in a diff can make a line read differently from what it does."""
    out = []
    for ch in text:
        if ch in "\n\t":
            out.append(ch)
        elif ch == "\r":
            out.append("⟨CR⟩")
        elif _hidden(ch):
            out.append(f"⟨U+{ord(ch):04X}⟩")
        else:
            out.append(ch)
    return "".join(out)


def preview(ws, name, arguments):
    """The approval card for one call, BEFORE anything is changed.

    {"title", "kind": "diff" | "command" | "error", "body", "note"?,
     "fingerprint"?}. A "kind": "error" card is never shown for approval;
    the agent loop answers the model with its body instead.
    """
    try:
        _, arguments = _arguments(name, arguments)
        digest = _call_digest(name, arguments)
        if name == "run_command":
            command = _check_command(arguments["command"])
            timeout = _command_timeout(arguments.get("timeout"))
            return {
                "title": f"Run a command in {os.path.basename(ws.root) or ws.root}",
                "kind": "command",
                "body": command,
                "note": f"Stopped after {timeout} s if still running. Anything it starts "
                        f"is stopped when it finishes.",
                "call": digest,
            }
        if name not in ("write_file", "edit_file"):
            raise ToolError("This tool does not need approval.")

        real = ws.resolve(arguments["path"])
        rel = ws.relative(real)
        if os.path.exists(real) and not os.path.isfile(real):
            raise ToolError(f"'{arguments['path']}' is not a regular file.")
        _check_writable(real)
        notes = []
        if name == "write_file":
            content = arguments["content"]
            if not isinstance(content, str):
                raise ToolError("write_file needs the file's full content as a string.")
            if len(content) > MAX_WRITE_CHARS:
                raise ToolError("That content is too large to write in one call.")
            if os.path.isdir(real):
                raise ToolError(f"'{arguments['path']}' is a folder.")
            if os.path.isfile(real):
                before = _read_text(real, arguments["path"])
                title = f"Overwrite {rel}"
                try:
                    _read_utf8_exactly(real, arguments["path"])
                except ToolError:
                    notes.append("The file is not UTF-8 now; it will be saved as UTF-8.")
                if _newline_of(before) != _newline_of(content) and "\n" in content:
                    notes.append(
                        f"Line endings change from {_newline_of(before)!r} to {_newline_of(content)!r}."
                    )
            else:
                before, title = "", f"Create {rel}"
            after = content
        else:
            if not os.path.exists(real):
                raise ToolError(f"'{arguments['path']}' does not exist.")
            before, after = _plan_edit(real, arguments["path"], arguments["old_text"],
                                       arguments["new_text"])
            title = f"Edit {rel}"

        body = _visible(_diff(rel, before, after))
        if len(body) > PREVIEW_MAX_CHARS:
            raise ToolError(
                f"This change is too large to show for approval ({len(body)} characters "
                "of diff). Make it in smaller steps."
            )
        card = {"title": title, "kind": "diff", "body": body,
                "fingerprint": _fingerprint(real), "call": digest}
        if notes:
            card["note"] = " ".join(notes)
        return card
    except ToolError as exc:
        return {"title": name, "kind": "error", "body": str(exc)}
    except OSError as exc:
        return {"title": name, "kind": "error",
                "body": f"Cannot preview this: {exc.strerror or type(exc).__name__}"}
    except Exception as exc:
        return {"title": name, "kind": "error", "body": f"Cannot preview this ({type(exc).__name__})."}


def _diff(rel, before, after):
    lines = difflib.unified_diff(
        before.removeprefix("\ufeff").replace("\r\n", "\n").splitlines(),
        after.removeprefix("\ufeff").replace("\r\n", "\n").splitlines(),
        fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm="", n=3,
    )
    return "\n".join(lines) or "(no change)"
