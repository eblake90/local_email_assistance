"""How the one-file build starts its helper processes.

The MCP servers and the sandboxed agent are separate processes. From source they start with `python -m <module>`.
The one-file build has no Python to call, so it starts itself again with `--run <module>`, and the starters
(packaging/app_linux.py, packaging/app_windows.py) hand over to this file before doing anything else. Only the backend's own modules
can be started this way.
"""
from __future__ import annotations

import sys

HELPER_MODULES = ("backend.child", "backend.mcp_database", "backend.mcp_gmail", "backend.mcp_calendar")


def run_helper() -> bool:
    """Runs the helper named on the command line and returns True; returns False for a normal start of the app."""
    if len(sys.argv) < 2 or sys.argv[1] not in ("--run", "--run-probe"):
        return False
    if sys.argv[1] == "--run-probe":           # the sandbox health check: what can a process in the sandbox reach?
        from . import sandbox
        sys.argv = ["probe", *sys.argv[2:]]
        exec(compile(sandbox.PROBE, "<sandbox probe>", "exec"), {"__name__": "__main__"})
        return True
    module = sys.argv[2] if len(sys.argv) > 2 else ""
    if module not in HELPER_MODULES:
        sys.exit("not a module this app starts")
    import runpy
    sys.argv = [module, *sys.argv[3:]]
    runpy.run_module(module, run_name="__main__")
    return True
