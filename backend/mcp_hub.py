"""The app's connections to the three MCP servers.

Each server is a separate process started by the app and spoken to over the MCP protocol (stdio). Only the app (the
broker) holds these connections; the sandboxed agent process has none. One background thread runs the connections so
that many agent runs can use them at the same time.
"""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from . import config


class McpError(RuntimeError):
    pass


DEMO_GMAIL = "gmail_demo"         # a demo Gmail server that stays on while the real Gmail is signed in
DEMO_CALENDAR = "calendar_demo"   # a demo calendar that stays on while the real Google Calendar is signed in
DEMO_DOORS = {"gmail": DEMO_GMAIL, "calendar": DEMO_CALENDAR}


def is_real_email(db, email_id: str) -> bool:
    """True only for an email that came from the real Gmail. Test emails (a dropped file, the Enron archive, the
    samples, one typed in) are never real."""
    return db.value("SELECT source FROM emails WHERE id = ?", (email_id,)) == "gmail"


def door_for(db, email_id: str, server: str) -> str:
    """Which server an email's Gmail or Calendar call goes to. Only emails that came from the real Gmail may reach the
    real Gmail or Google Calendar; test emails always use the demo mailbox and the demo calendar, so nothing about a
    test email (a draft, a sent reply, an event, a Meet link or an invite) can ever reach a real person."""
    if server not in DEMO_DOORS or is_real_email(db, email_id):
        return server
    return DEMO_DOORS[server]


def gmail_for(db, email_id: str) -> str:
    """Which Gmail server an email's draft and send go to (see door_for)."""
    return door_for(db, email_id, "gmail")


def calendar_for(db, email_id: str) -> str:
    """Which calendar an email's checks, free times and Add to calendar go to (see door_for)."""
    return door_for(db, email_id, "calendar")


class Hub:
    def __init__(self, folder: Path | None = None, modes: dict | None = None) -> None:
        self.folder = Path(folder or config.data_dir())
        self.modes = {"gmail": "demo", "calendar": "demo", **(modes or {})}
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="mcp-hub", daemon=True)
        self.thread.start()
        self.lock = threading.Lock()
        self.servers: dict[str, dict] = {}       # name -> {"client", "stop", "task"}

    # --- which program is behind each door --------------------------------------------------------------------------
    def command(self, name: str) -> list[str]:
        if name == "database":                   # the only file it is given: filtered.sqlite, never raw.sqlite
            return config.module_command("backend.mcp_database", str(self.folder / config.FILTERED_DB_NAME))
        if name == DEMO_GMAIL:
            return config.module_command("backend.mcp_gmail", "demo")
        if name == "gmail":
            mode = self.modes["gmail"]
            return config.module_command("backend.mcp_gmail", mode)
        if name == DEMO_CALENDAR:
            return config.module_command("backend.mcp_calendar", "demo")
        if name == "calendar":
            return config.module_command("backend.mcp_calendar", self.modes["calendar"])
        raise McpError(f"There is no MCP server called {name}.")

    def set_mode(self, name: str, mode: str) -> None:
        """Switches Gmail or Calendar between "demo" and "real"; the server restarts on its next use."""
        if self.modes.get(name) != mode:
            self.modes[name] = mode
            self.stop(name)

    # --- starting and stopping --------------------------------------------------------------------------------------
    async def _keep(self, name: str, ready: asyncio.Future) -> None:
        cmd = self.command(name)
        params = StdioServerParameters(command=cmd[0], args=cmd[1:], env=config.child_env(),
                                       cwd=str(config.app_dir()) if not config.frozen() else None)
        stop = asyncio.Event()
        try:
            async with Client(params) as client:
                ready.set_result((client, stop))
                await stop.wait()
        except BaseException as exc:      # the server could not start, or died
            if not ready.done():
                ready.set_exception(McpError(f"{config.SERVER_NAMES.get(name, name)} could not start: {exc}"))
        finally:
            self.servers.pop(name, None)

    def _server(self, name: str) -> dict:
        with self.lock:
            entry = self.servers.get(name)
            if entry:
                return entry

            async def start():
                ready = self.loop.create_future()
                task = self.loop.create_task(self._keep(name, ready))
                client, stop = await ready
                return {"client": client, "stop": stop, "task": task}
            entry = asyncio.run_coroutine_threadsafe(start(), self.loop).result(timeout=120)
            self.servers[name] = entry
            return entry

    def stop(self, name: str) -> None:
        entry = self.servers.pop(name, None)
        if entry:
            self.loop.call_soon_threadsafe(entry["stop"].set)

    def close(self) -> None:
        for name in list(self.servers):
            self.stop(name)

    # --- using a door -----------------------------------------------------------------------------------------------
    def call(self, name: str, tool: str, args: dict | None = None, timeout: float = 120) -> dict:
        """Calls one tool and returns its JSON answer."""
        entry = self._server(name)
        try:
            result = asyncio.run_coroutine_threadsafe(entry["client"].call_tool(tool, args or {}),
                                                      self.loop).result(timeout=timeout)
        except Exception as exc:
            self.stop(name)               # start fresh next time
            raise McpError(f"{config.SERVER_NAMES.get(name, name)} did not answer {tool}: {exc}") from exc
        text = " ".join(getattr(c, "text", "") for c in (result.content or []))
        if result.is_error:
            raise McpError(f"{config.SERVER_NAMES.get(name, name)} refused {tool}: {text[:300]}")
        if isinstance(result.structured_content, dict):
            return result.structured_content
        try:
            data = json.loads(text)
        except ValueError:
            data = {"text": text}
        return data if isinstance(data, dict) else {"result": data}

    def tools(self, name: str) -> list[str]:
        entry = self._server(name)
        listed = asyncio.run_coroutine_threadsafe(entry["client"].list_tools(), self.loop).result(timeout=60)
        return sorted(t.name for t in listed.tools)


_hubs: dict[str, Hub] = {}
_hubs_lock = threading.Lock()


def get(folder: Path | None = None) -> Hub:
    key = str(folder or config.data_dir())
    with _hubs_lock:
        if key not in _hubs:
            _hubs[key] = Hub(folder)
        return _hubs[key]


def forget(folder: Path | None = None) -> None:
    with _hubs_lock:
        hub = _hubs.pop(str(folder or config.data_dir()), None)
    if hub:
        hub.close()
