"""The app was updated while it ran (git pull, the PC's auto-sync): runs are held and every error says why."""
import asyncio
import sqlite3

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import health
from backend import broker, codeprint, config, db, mcp_errors, mcp_hub
from backend.agent import Agent


def test_new_code_on_disk_holds_runs_and_fails_the_health_checks(data_folder, monkeypatch):
    agent = Agent(data_folder)
    assert codeprint.AT_START and agent.updated_while_running() == ""
    monkeypatch.setattr(codeprint, "AT_START", "the code the app started with")
    assert agent.updated_while_running() == codeprint.RESTART
    with pytest.raises(broker.AgentError, match="Restart it"):
        agent.process({"subject": "Hi", "body": "Hello", "from": "a@example.com"}, lambda s: None, {})
    with pytest.raises(broker.AgentError, match="Restart it"):
        agent.decide("some-run", "approve", "text", {})
    check = health.run("database", {}, agent)
    assert check["state"] == "fail" and check["detail"] == codeprint.RESTART


def test_one_file_build_never_asks_for_a_restart(monkeypatch):
    monkeypatch.setattr(config, "frozen", lambda: True)
    assert codeprint.fingerprint() == ""


def test_tool_errors_carry_the_real_cause():
    server = MCPServer("test")
    tool = mcp_errors.tool(server)

    @tool()
    def boom(email_id: str) -> dict:
        raise sqlite3.OperationalError("no such column: from_first")

    with pytest.raises(ToolError) as caught:
        asyncio.run(server.call_tool("boom", {"email_id": "x"}))
    assert "OperationalError: no such column: from_first" in str(caught.value)
    assert "Restart the app" in str(caught.value)


def test_database_file_older_than_the_code_is_named(loaded, data_folder):
    db.forget(data_folder)                       # an older app made this file: no first-name column yet
    con = sqlite3.connect(data_folder / config.FILTERED_DB_NAME)
    con.execute("ALTER TABLE emails_filtered DROP COLUMN from_first")
    con.commit()
    con.close()
    hub = mcp_hub.get(data_folder)
    try:
        with pytest.raises(mcp_hub.McpError) as caught:
            hub.call("database", "get_email", {"email_id": "any"})
    finally:
        mcp_hub.forget(data_folder)
    assert "missing emails_filtered.from_first" in str(caught.value) and "Restart the app" in str(caught.value)
    db.get(data_folder)                          # opening it with the app adds the column back
    assert mcp_hub.get(data_folder).call("database", "get_email", {"email_id": "nope"}) == {"found": False}
    mcp_hub.forget(data_folder)
