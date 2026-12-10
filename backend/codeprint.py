"""Notices when the app's code on disk changed while the app was running.

A git pull (or the PC's auto-sync) can replace backend/*.py while app.py keeps the old code in memory. Each agent run
and MCP server starts a fresh process from the files on disk, so new and old code would meet and fail in odd ways
(for example a column the old code never made). The fingerprint taken when the app started is compared with the files
now; if they differ, new runs are held and the page asks the person to restart. The one-file build cannot change, so it
has no fingerprint.
"""
from __future__ import annotations

import hashlib

from . import config

RESTART = "The app was updated while running. Restart it to use the new version."


def fingerprint() -> str:
    if config.frozen():
        return ""
    root = config.app_dir()
    files = sorted(root.joinpath("backend").glob("*.py")) + [root / "app.py"]
    h = hashlib.sha1()
    for path in files:
        try:
            st = path.stat()
        except OSError:
            continue
        h.update(f"{path.name}:{st.st_mtime_ns}:{st.st_size};".encode())
    return h.hexdigest()


AT_START = fingerprint()       # taken once, when the app imports the backend


def changed() -> str:
    """RESTART when the code on disk is not the code this process started with, else ""."""
    return RESTART if AT_START and fingerprint() != AT_START else ""
