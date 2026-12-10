"""Files on a reply: the warning that one is expected, and the files a person adds before approving.

Warning (result.attachment_expected): plain code reads the incoming email and the draft for words that mean a file
belongs with the reply ("see attached", "please find attached", "can you send me the contract"), and Agent 2 says
whether the reply needs one. Either is enough. It is only a warning, so a false alarm costs nothing.

Files: a person drops them on the Emails tab. They are held in memory only and go straight into the Gmail draft as
attachments: never written to raw.sqlite, filtered.sqlite, trace.jsonl, the LangGraph checkpoint or any file, and the
agents and the LLM never see them. Only their name, type and size are kept for the audit line.
"""
from __future__ import annotations

import re

MAX_BYTES = 25 * 1024 * 1024        # Gmail's limit for the attachments of one email
MAX_FILES = 20

_FILE = r"(file|document|doc|contract|invoice|report|copy|form|pdf|spreadsheet|slides|statement|receipt|cv|photo|scan)s?"
DRAFT_SAYS = re.compile(
    r"\b(see attached|please find (the )?attached|attached (is|are|you will find|please find|herewith)|"
    r"i('ve| have) attached|we('ve| have) attached|attaching|please find enclosed|enclosed (is|are|please find)|"
    r"in the attachment|the attached \w+|"
    rf"(i'?ll|i will|we'?ll|we will) (send|share|forward) (you )?(the|a|an|our|my|your)( \w+)? {_FILE})\b",
    re.IGNORECASE)
EMAIL_ASKS = re.compile(
    rf"\b(please|can you|could you|would you|kindly|pls)\b[^.?!\n]{{0,60}}\b(send|share|forward|attach)\b"
    rf"[^.?!\n]{{0,60}}\b{_FILE}\b", re.IGNORECASE)


def expected(email_body: str, draft_body: str, agent: dict | None) -> dict:
    """{"needed", "why", "what"}: whether the reply should carry a file, and why the app thinks so."""
    why = []
    said = DRAFT_SAYS.search(draft_body or "")
    if said:
        why.append(f"the draft says “{said.group(0)}”")
    asked = EMAIL_ASKS.search(email_body or "")
    if asked:
        why.append(f"the email asks: “{asked.group(0)[:80]}”")
    agent = agent or {}
    what = str(agent.get("what") or "").strip()[:120]
    if agent.get("needed"):
        why.append("Agent 2 says the reply needs a file" + (f": {what}" if what else ""))
    return {"needed": bool(why), "why": "; ".join(why), "what": what}


def check(files: list[dict] | None) -> list[dict]:
    """Files from the app: [{"name", "type", "data" (bytes)}]. Raises ValueError with a plain message when they
    cannot go on an email. Returns them with clean names."""
    out, total = [], 0
    for f in files or []:
        data = f.get("data") or b""
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("A file could not be read.")
        name = re.sub(r"[\\/\r\n\x00]+", "_", str(f.get("name") or "attachment")).strip()[:150] or "attachment"
        kind = str(f.get("type") or "application/octet-stream").strip()[:100]
        if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", kind):
            kind = "application/octet-stream"
        total += len(data)
        out.append({"name": name, "type": kind, "data": bytes(data)})
    if len(out) > MAX_FILES:
        raise ValueError(f"At most {MAX_FILES} files can go on one email.")
    if total > MAX_BYTES:
        raise ValueError(f"The files add up to {total / 1048576:.1f} MB; Gmail takes at most 25 MB per email.")
    return out


def described(files: list[dict]) -> list[dict]:
    """What is kept about the files: name, type and size, never the content."""
    return [{"name": f["name"], "type": f["type"], "size": len(f["data"])} for f in files]
