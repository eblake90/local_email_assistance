"""The backend of the Email Assistant.

    data        ingest.py, enron.py, db.py, embedder.py, redaction.py
    doors       mcp_database.py, mcp_gmail.py, mcp_calendar.py  (MCP servers), mcp_hub.py (the app's MCP client)
    agent       graph.py (LangGraph), child.py (the sandboxed process), checkpoint.py, schemas.py
    gatekeeper  broker.py (the only way out of the sandbox), llm.py, sandbox.py, win_sandbox.py
    memory      memory.py, retention.py
    logs        trace.py
    plug        agent.py (Agent: what app.py talks to)
"""
