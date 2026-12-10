"""Turning a Gmail API message into the app's email shape, for the live Gmail sync and the one-time import
(gmail_live.py). The Gmail MCP server does not read mail; it only saves drafts."""
from __future__ import annotations

import base64
import time
from email.utils import parseaddr


def describe(files: list[dict] | None) -> list[dict]:
    """All the agents may know about attachments: name, type and size. No attachment is ever opened."""
    return [{"name": str(f.get("name") or "")[:120], "type": str(f.get("type") or "")[:80],
             "size": int(f.get("size") or 0)} for f in files or []]


def header(message: dict, name: str) -> str:
    for h in message.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def parts(payload: dict):
    yield payload
    for part in payload.get("parts", []) or []:
        yield from parts(part)


def to_email(message: dict) -> dict:
    body, files = "", []
    for part in parts(message.get("payload", {})):
        data = part.get("body", {})
        if part.get("filename"):
            files.append({"name": part["filename"], "type": part.get("mimeType", ""), "size": data.get("size", 0),
                          "id": data.get("attachmentId", "")})
        elif part.get("mimeType") == "text/plain" and data.get("data") and not body:
            body = base64.urlsafe_b64decode(data["data"] + "==").decode("utf-8", "replace")
    name, addr = parseaddr(header(message, "From"))
    return {"found": True, "id": message["id"], "thread_id": message.get("threadId", ""),
            "from_name": name or addr.split("@")[0], "from_addr": addr, "to": header(message, "To"),
            "cc": header(message, "Cc"),
            "subject": header(message, "Subject"), "body": body,
            "received": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(int(message.get("internalDate", 0)) / 1000)),
            "message_id": header(message, "Message-ID"), "attachments": describe(files),
            "files": files, "labels": message.get("labelIds", [])}
