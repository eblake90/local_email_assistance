"""Gmail MCP server: the drafts door.

    python -m backend.mcp_gmail demo      # drafts are kept in memory (no mailbox is connected)
    python -m backend.mcp_gmail real      # the person's Gmail (create drafts only)

Tools: create_draft, send_draft.
  create_draft  used by the agent flow's Save draft step, after a person approved.
  send_draft    sends one saved draft exactly as it is. Only the app calls it, outside the sandbox, after a person
                clicked "Approve and send"; the gatekeeper refuses it from the sandbox (it is on no step's allowlist).
It cannot read mail (new emails reach the app through the plain sync script and are filtered once when they arrive;
Fetch email reads that filtered copy through the Database MCP), cannot write a new email and send it in one go, and has
no delete tool and no way to open or attach a file.
"""
from __future__ import annotations

import base64
import sys
from email.message import EmailMessage

from mcp.server.mcpserver import MCPServer

from . import mcp_errors
from .gmail_parse import header as _header

server = MCPServer("email-assistant-gmail", instructions="Save reply drafts, and send a saved draft when the app asks.")
tool = mcp_errors.tool(server)
MODE = "demo"
_demo_drafts: list[dict] = []
API = "https://gmail.googleapis.com/gmail/v1/users/me"


# --- real mode: Gmail's own API ------------------------------------------------------------------------------------
def _google(method: str, path: str, body: dict | None = None, params: dict | None = None) -> dict:
    from . import google_api
    return google_api.call("gmail", method, API + path, body, params)


# --- the tools -----------------------------------------------------------------------------------------------------
@tool()
def create_draft(to: str, subject: str, body: str, in_reply_to: str = "", cc: str = "",
                 attachments: list[dict] | None = None) -> dict:
    """Saves a reply as a draft (cc: addresses separated by commas). attachments: files a person added, as
    [{name, type, data (base64)}]; only the app's own code fills this in, and nothing about them is kept here.
    It is not sent here: the app may send it with send_draft after a person's click."""
    files = [{"name": str(a.get("name") or "attachment"), "type": str(a.get("type") or "application/octet-stream"),
              "data": base64.b64decode(a.get("data") or "")} for a in attachments or []]
    listed = [{"name": f["name"], "type": f["type"], "size": len(f["data"])} for f in files]
    if MODE == "demo":                  # the files are dropped here: "attached (demo)", nothing kept
        draft = {"draft_id": f"demo-draft-{len(_demo_drafts) + 1}", "to": to, "cc": cc, "subject": subject,
                 "in_reply_to": in_reply_to, "chars": len(body), "attachments": listed}
        _demo_drafts.append(draft)
        return {"saved": True, "mode": MODE, "where": "the demo mailbox (test emails never use the real Gmail)", **draft}
    message = EmailMessage()
    message["To"], message["Subject"] = to, subject
    if cc:
        message["Cc"] = cc
    payload: dict = {}
    if in_reply_to:
        original = _google("GET", f"/messages/{in_reply_to}",
                           params={"format": "metadata", "metadataHeaders": ["Message-ID"]})
        if _header(original, "Message-ID"):
            message["In-Reply-To"] = message["References"] = _header(original, "Message-ID")
        payload["threadId"] = original.get("threadId", "")
    message.set_content(body)
    for f in files:
        main, _, sub_type = f["type"].partition("/")
        message.add_attachment(f["data"], maintype=main or "application", subtype=sub_type or "octet-stream",
                               filename=f["name"])
    payload["raw"] = base64.urlsafe_b64encode(message.as_bytes()).decode()
    made = _google("POST", "/drafts", body={"message": payload})
    return {"saved": True, "mode": MODE, "where": "Gmail Drafts", "draft_id": made.get("id", ""), "to": to, "cc": cc,
            "attachments": listed, "subject": subject, "in_reply_to": in_reply_to, "chars": len(body)}


@tool()
def send_draft(draft_id: str) -> dict:
    """Sends one saved draft exactly as it is: the recipient and text were fixed when it was saved. Only the app calls
    this, after a person clicked Approve and send. In demo mode nothing leaves this computer."""
    if MODE == "demo":
        draft = next((d for d in _demo_drafts if d["draft_id"] == draft_id), None)
        if not draft:
            return {"sent": False, "error": "there is no saved draft with that id"}
        if draft.get("sent_id"):
            return {"sent": False, "error": "that draft was already sent", "message_id": draft["sent_id"]}
        draft["sent_id"] = f"demo-sent-{sum(1 for d in _demo_drafts if d.get('sent_id')) + 1}"
        return {"sent": True, "mode": MODE, "message_id": draft["sent_id"], "to": draft["to"],
                "where": "demo mode: marked as sent, nothing left this computer"}
    message = _google("POST", "/drafts/send", body={"id": draft_id})
    return {"sent": True, "mode": MODE, "message_id": message.get("id", ""), "thread_id": message.get("threadId", ""),
            "where": "sent from Gmail"}


def main() -> None:
    global MODE
    MODE = sys.argv[1] if len(sys.argv) > 1 else "demo"
    server.run("stdio")


if __name__ == "__main__":
    main()
