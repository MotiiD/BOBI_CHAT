"""The Code tools as the MODEL sees them (HANDOFF Task 23).

The tools run in the app, on the computer where the folder is
(app/tools.py). The server only offers them to the model and relays the
calls, so all it needs is their definitions -- kept here as a copy, because
the two halves share no code but the queue. tests/test_code_runner.py fails
if this copy and app/tools.py drift apart.
"""

TOOL_SPECS = {
    "list_dir": {
        "description": "List the files and folders in a folder of the workspace.",
        "parameters": {
            "path": {"type": "string", "description": "Folder, relative to the workspace. Default: the workspace itself."},
            "depth": {"type": "integer", "description": "How many levels to expand, 1-3. Default 1."},
        },
        "required": [],
    },
    "read_file": {
        "description": (
            "Read a text file with line numbers, up to 2000 lines at a time. "
            "Use offset to continue a long file. The line numbers are for reference only: "
            "they are not part of the file, so never copy them into edit_file."
        ),
        "parameters": {
            "path": {"type": "string", "description": "File, relative to the workspace."},
            "offset": {"type": "integer", "description": "First line to read (1-based). Default 1."},
            "limit": {"type": "integer", "description": "How many lines. Default 400."},
        },
        "required": ["path"],
    },
    "search": {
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
        "description": (
            "Run one shell command line (the shell named in the system prompt) in the "
            "workspace folder and return its output. The app asks the user to allow it; do not ask in your reply, just call it. "
            "Nothing can be typed into it, and anything it starts is stopped when it "
            "finishes, so do not run interactive programs or background servers."
        ),
        "parameters": {
            "command": {"type": "string", "description": "One command line, at most 2000 characters."},
            "timeout": {"type": "integer", "description": "Seconds before it is stopped, up to 300. Default 60."},
        },
        "required": ["command"],
    },
}


def definitions():
    """The tools, as the OpenAI function definitions an LLM client sends."""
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
        for name, spec in TOOL_SPECS.items()
    ]
