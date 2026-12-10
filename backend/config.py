"""Settings every part of the backend shares. Nothing here is secret."""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Quiet console for the model downloads (read by huggingface_hub and pip when they start): no symlink warning on
# Windows (the cache simply copies files), no token hint (the models are public), no progress bars of their own (the
# app shows its own progress), no pip upgrade notice.
for _name, _value in (("HF_HUB_DISABLE_SYMLINKS_WARNING", "1"), ("HF_HUB_DISABLE_PROGRESS_BARS", "1"),
                      ("HF_HUB_VERBOSITY", "error"), ("PIP_DISABLE_PIP_VERSION_CHECK", "1")):
    os.environ.setdefault(_name, _value)

DB_NAME = "raw.sqlite"               # the app's own file; the agents never get its path
FILTERED_DB_NAME = "filtered.sqlite"  # the only file the Database MCP is given, read-only

# Local embedding (runs on this computer, never at a provider)
EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384
EMBED_CHARS = 2000          # how much of an email is embedded (the model reads about 512 tokens)

TOP_K = 5                   # past emails handed to the agents
HISTORY_LIMIT = 5           # earlier emails of the same conversation handed to agent 1
MAX_PAIRS = 5000            # default cap on email + reply pairs taken from a big archive
FILTERED_CHARS = 4000       # the filtered copy keeps this much of each body
RUN_TIMEOUT = 240           # seconds before a stuck agent run is stopped
LLM_TIMEOUT = 90
LLM_TRIES = 4               # first try plus three retries when the provider says "slow down" (HTTP 429)

# What may cross the sandbox edge. The LLM steps may only ask for ChatGPT; each fixed code step may only call its
# own MCP tool. Anything else is refused and logged by the broker.
LLM_AGENTS = ("identify", "write")
ALLOWED_MCP = {
    # step               (server,    tool)
    "fetch_email":       [("database", "get_email")],     # the filtered copy, made once when the email arrived
    "load_history":      [("database", "get_thread_history")],
    "retrieve":          [("database", "search_similar")],
    "load_memory":       [("database", "get_memory")],
    "check_calendar":    [("calendar", "check_time")],    # read only: is the invite's time free?
    "suggest_follow_up": [("calendar", "find_free_slots"), ("calendar", "propose_event")],
    "save_draft":        [("gmail", "create_draft")],
}
# The one tool agent 2 may choose by itself. Fixed code checks its request against this list before running it.
AGENT_TOOLS = ("suggest_follow_up",)
MAX_REWRITES = 3            # "Rewrite with a note": at most this many rewrites per email
# Tools only app code may call, after a person's click. The broker refuses them from the sandbox whatever the step.
APP_ONLY_TOOLS = {"send_draft": "only the app may send, after a person clicks Approve and send; never the agents",
                  "create_event": "only the app may add to the calendar, after a person clicks Add to calendar; "
                                  "never the agents"}

SERVER_NAMES = {"gmail": "Gmail MCP", "calendar": "Calendar MCP", "database": "Database MCP"}


def data_dir() -> Path:
    """The per-user data folder; the same one app.py uses."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    d = base / "email-assistant"
    d.mkdir(parents=True, exist_ok=True)
    return d


def app_dir() -> Path:
    """Folder that holds the app's code (inside the executable when packaged)."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def module_command(module: str, *args: str) -> list[str]:
    """How to start one of our own modules as a separate process, from source or from the one-file build."""
    if frozen():
        return [sys.executable, "--run", module, *args]
    return [sys.executable, "-m", module, *args]


def child_env(extra: dict | None = None) -> dict:
    """Environment for helper processes (the MCP servers): ours, plus the app folder on the import path."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(app_dir()) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra or {})
    return env
