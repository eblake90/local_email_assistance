"""What the Windows one-file build (EmailAssistant.exe) starts with (Windows 10 or newer). Also works from source:

    py packaging\\app_windows.py

The agent sandbox on Windows (AppContainer + Job Object) is built into Windows, so there is nothing to install.
"""
from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):   # from source: the app folder is one up from here
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> None:
    from backend import launch
    if launch.run_helper():   # a helper process of the one-file build (an MCP server or the sandboxed agent)
        return
    if sys.platform != "win32":
        sys.exit("This is the Windows starter. On Linux run packaging/app_linux.py (or the EmailAssistant file).")
    if sys.getwindowsversion().major < 10:
        print("This Windows version is older than Windows 10: the agent cannot be fully sandboxed here. "
              "The app will start; the Setup health check shows this.")
    import app
    app.main()


if __name__ == "__main__":
    main()
