"""Shared queue I/O primitives.

Imported by BOTH the app and the server so the atomic-write rule cannot drift
between the two halves. This is the single most safety-critical operation in
the system: if a reader ever sees a half-written file, the queue is broken.
"""

import json
import os
import time

_RETRIES = 5
_BACKOFF = 0.05


def _replace_with_retry(tmp, path):
    """os.replace, retried.

    On Windows the rename intermittently fails with PermissionError when a
    virus scanner or the search indexer briefly holds the target file open.
    The operation is still atomic -- it just needs another moment.
    """
    for attempt in range(_RETRIES):
        try:
            os.replace(tmp, path)
            return True
        except FileNotFoundError:
            return False
        except PermissionError:
            if attempt == _RETRIES - 1:
                raise
            time.sleep(_BACKOFF * (attempt + 1))
    return False


def atomic_write_json(path, data):
    """Write JSON so no reader can ever observe a half-written file.

    Always UTF-8: the default encoding is locale-dependent on Windows (cp1255,
    cp1252, ...), which would corrupt non-ASCII prompts on read-back.
    """
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    _replace_with_retry(tmp, path)


def read_json(path):
    """Read a JSON file, returning None if missing, locked, or malformed."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None


def claim(src, dst):
    """Atomically claim a queue file by moving it. True if we won the race."""
    try:
        return _replace_with_retry(src, dst)
    except PermissionError:
        return False


def list_json(directory):
    """List .json files in a queue folder, ignoring .tmp and .gitkeep."""
    try:
        return [f for f in os.listdir(directory) if f.endswith(".json")]
    except OSError:
        return []
