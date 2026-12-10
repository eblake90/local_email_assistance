"""Tool errors that say what went wrong.

The MCP library hides the text of any exception a tool did not raise as ToolError: the app would only see
"Error executing tool get_email". `tool(server)` registers tools like `server.tool()`, but turns any other exception
into a ToolError carrying its type and message (for example "OperationalError: no such column: from_first"), so the
run's problem message and the trace show the real cause. Messages are cut short; they never carry email text, because
the tools do not put any into their exceptions.
"""
from __future__ import annotations

import functools
import sqlite3
from typing import Callable

from mcp.server.mcpserver.exceptions import ToolError

STALE = " The database file is older than the code. Restart the app so it can update the file."


def explain(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"[:300]
    if isinstance(exc, sqlite3.OperationalError) and "no such" in str(exc):
        text += STALE
    return text


def tool(server, check: Callable[[], str] | None = None):
    """Use as `@tool()` in place of `@server.tool()`. check() returning a message refuses every call with it."""
    def factory(*args, **kwargs):
        register = server.tool(*args, **kwargs)

        def decorate(fn):
            @functools.wraps(fn)
            def wrapper(*a, **k):
                problem = check() if check else ""
                if problem:
                    raise ToolError(problem)
                try:
                    return fn(*a, **k)
                except ToolError:
                    raise
                except Exception as exc:
                    raise ToolError(explain(exc)) from exc
            return register(wrapper)
        return decorate
    return factory
