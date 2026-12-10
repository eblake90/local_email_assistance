"""What the Ubuntu one-file build starts with (Ubuntu 22.04 or newer). Also works from source:

    python3 packaging/app_linux.py

Before the app opens, it checks the agent sandbox: bubblewrap is installed with apt if missing and allowed through
Ubuntu's AppArmor rule if needed (sandbox_setup.py). Each step asks first. Then the normal app (app.py) starts.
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
    if not sys.platform.startswith("linux"):
        sys.exit("This is the Linux starter. On Windows run packaging/app_windows.py (or EmailAssistant.exe).")
    try:
        import sandbox_setup
        sandbox_setup.ensure_bubblewrap()
    except Exception as exc:  # the app must still open; the health check explains what is missing
        print(f"Sandbox check could not finish ({exc}). Starting anyway.")
    import app
    app.main()


if __name__ == "__main__":
    main()
