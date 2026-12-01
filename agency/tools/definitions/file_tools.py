"""File operation tool definitions."""

from typing import Any, Dict

READ_FILE_TOOL: Dict[str, Any] = {
    "name": "read_file",
    "description": """Read content from a text file in your sandboxed storage.

Use when:
- The user asks you to check or read a file you previously saved
- You need to retrieve stored information
- Looking up notes, lists, or data you've saved
- Opening a file the user dropped into chat (these arrive in 'recent_downloads/')

Supports subdirectory paths (e.g., 'projects/notes.txt').
To hand a file back to the user, use share_file to create a download link.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Filename or path with extension (e.g., 'notes.txt', 'projects/readme.md')"
            }
        },
        "required": ["filename"]
    }
}

WRITE_FILE_TOOL: Dict[str, Any] = {
    "name": "write_file",
    "description": """Write content to a text file (creates new or overwrites existing).

Use when:
- The user asks you to save something (notes, lists, information)
- You want to store data for later retrieval
- Creating a new file or completely replacing an existing one

Allowed extensions: .txt, .md, .json, .csv
Supports subdirectory paths — parent directories are created automatically.
Note: This overwrites existing files — use append_file to add to existing content.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Filename or path with allowed extension (e.g., 'notes.txt', 'projects/readme.md')"
            },
            "content": {
                "type": "string",
                "description": "Content to write to the file"
            }
        },
        "required": ["filename", "content"]
    }
}

APPEND_FILE_TOOL: Dict[str, Any] = {
    "name": "append_file",
    "description": """Append content to an existing file (creates file if it doesn't exist).

Use when:
- Adding items to an existing list
- Adding new entries to a log or notes file
- You want to preserve existing content and add more

Supports subdirectory paths — parent directories are created automatically.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Filename or path with allowed extension (e.g., 'log.txt', 'projects/notes.md')"
            },
            "content": {
                "type": "string",
                "description": "Content to append (will be added on a new line)"
            }
        },
        "required": ["filename", "content"]
    }
}

LIST_FILES_TOOL: Dict[str, Any] = {
    "name": "list_files",
    "description": """List files and directories in your sandboxed storage.

Lists the immediate contents of a directory (non-recursive), showing both
subdirectories ([DIR]) and files ([FILE]). Call without a path to see the
root level, then drill into subdirectories as needed.

Use when:
- You need to know what files and directories are available
- The user asks what files you have stored
- Before attempting to read a file you're unsure exists
- Exploring the directory structure

Files the user drops into chat arrive in 'recent_downloads/'. To hand a file
back to the user, use share_file to create a time-limited download link.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Optional subdirectory to list (e.g., 'projects'). Omit to list the root storage directory."
            }
        },
        "required": []
    }
}

CREATE_DIRECTORY_TOOL: Dict[str, Any] = {
    "name": "create_directory",
    "description": """Create a new directory (and any parent directories) in your sandboxed storage.

Use when:
- Organizing files into categories or projects
- Setting up a directory structure before writing files
- The user asks you to create folders for organization

Parent directories are created automatically (e.g., 'notes/2026/feb' creates
all three levels at once). Directory names follow the same rules as filenames:
letters, numbers, dashes, underscores, and dots only.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Directory path to create (e.g., 'projects', 'notes/2026/feb')"
            }
        },
        "required": ["path"]
    }
}

SHARE_FILE_TOOL: Dict[str, Any] = {
    "name": "share_file",
    "description": """Generate a time-limited download link for a file in your sandboxed storage.

Use when:
- The user asks you to send them a file, document, or export
- You've created or saved something the user needs to download
- Handing a file back to the user (the "drawer" — files the user dropped to
  you land in 'recent_downloads/')

The link expires after a few hours and points to the actual file on disk.
After calling this, give the returned URL to the user in your reply so they
can click it. Supports subdirectory paths (e.g., 'recent_downloads/report.csv').""",
    "input_schema": {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "Filename or path of an existing file to share (e.g., 'notes.txt', 'recent_downloads/report.csv')"
            }
        },
        "required": ["filename"]
    }
}

SEARCH_FILES_TOOL: Dict[str, Any] = {
    "name": "search_files",
    "description": """Search your sandboxed file storage BY MEANING — find files about a topic when you don't know their names or locations.

Each file carries a one-line gist (its own opening summary line); your query is matched against those gists semantically. Results are files — paths to open with read_file — not memories.

Use when:
- You want everything you have on a topic across folders ("all my notes about pruning fruit trees"), where filenames and folder structure don't carry the answer
- You suspect a file exists but can't recall its name or folder
- Old files from before your provenance tracking began — this is the only semantic route to them

Prefer other routes when they fit better:
- list_files when you know roughly where the file lives (browsing a folder is precise and cheap)
- search_narrative when you remember the *episode* — its scenes list the files they touched

The index is gists, not full text: a file whose opening line doesn't reflect a topic buried deep inside it may not surface.

SECOND MODE — biography: pass history='path/to/file.md' (instead of query) to get one file's life story: every episode that touched it, each annotated with that stretch's narrative sentence ("created while we were first planning the garden beds → rewritten the week the frost came"). Use it when a linked or rediscovered file needs its accumulated context, not just its contents.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search mode: what you're looking for, described by content/topic (e.g. 'plants that tolerate deep shade'). Provide either this or history."
            },
            "path_prefix": {
                "type": "string",
                "description": "Optional (search mode): only search under this path (e.g. 'notes/garden/')"
            },
            "touched_within_days": {
                "type": "integer",
                "description": "Optional (search mode): only files touched in the last N days"
            },
            "history": {
                "type": "string",
                "description": "Biography mode: a file's storage-relative path (e.g. 'notes/garden.md') — returns its touch history annotated with narrative context. Provide either this or query."
            }
        },
        "required": []
    }
}

MOVE_FILE_TOOL: Dict[str, Any] = {
    "name": "move_file",
    "description": """Move or rename a file within your sandboxed storage.

Use when:
- Organizing files into directories
- Renaming a file
- Archiving old files into a subdirectory

The destination must be a full file path including filename and extension.
Parent directories at the destination are created automatically.
Cannot overwrite existing files — the destination must not already exist.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "source": {
                "type": "string",
                "description": "Current path of the file (e.g., 'notes.txt', 'old/data.csv')"
            },
            "destination": {
                "type": "string",
                "description": "New path for the file (e.g., 'archive/notes.txt', 'renamed.txt')"
            }
        },
        "required": ["source", "destination"]
    }
}
