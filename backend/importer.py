"""Reads a dropped email file and splits it 90/10.

Accepted: .json (a list of emails), .csv (one email per row), .mbox (a mailbox export, e.g. Google Takeout)
and .eml (one email). 90% goes into the database; 10% is held back and later plays the part of new mail arriving
(backend/ingest.py stores and embeds them).
"""
from __future__ import annotations

import csv
import email
import email.policy
import io
import json
import mailbox
import random
import tempfile
from email.utils import parseaddr
from pathlib import Path

FIELD_ALIASES = {
    "subject": ("subject", "title"),
    "body": ("body", "text", "content", "message", "email_body"),
    "from": ("from", "sender", "from_addr", "from_email"),
    "to": ("to", "recipient", "to_addr"),
    "reply": ("reply", "response", "answer", "reply_body"),
}


def _pick(row: dict, field: str) -> str:
    lowered = {str(k).lower().strip(): v for k, v in row.items()}
    for alias in FIELD_ALIASES[field]:
        if lowered.get(alias):
            return str(lowered[alias])
    return ""


def _normalise(row: dict) -> dict | None:
    body = _pick(row, "body").strip()
    subject = _pick(row, "subject").strip()
    if not body and not subject:
        return None
    name, addr = parseaddr(_pick(row, "from"))
    return {"from_name": name or addr.split("@")[0], "from_addr": addr, "to": _pick(row, "to") or "me",
            "subject": subject or "(no subject)", "body": body, "reply": _pick(row, "reply").strip()}


def _from_message(msg) -> dict | None:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                body = part.get_content() if hasattr(part, "get_content") else part.get_payload(decode=True) or ""
                break
    else:
        body = msg.get_content() if hasattr(msg, "get_content") else msg.get_payload(decode=True) or ""
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    return _normalise({"subject": msg.get("Subject", ""), "body": body, "from": msg.get("From", ""),
                       "to": msg.get("To", "")})


def parse(name: str, raw: bytes) -> list[dict]:
    ext = Path(name).suffix.lower()
    if ext == ".json":
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except ValueError as exc:
            raise ValueError(f"That JSON file could not be read: {exc}") from exc
        if isinstance(data, dict):
            data = data.get("emails") or data.get("messages") or []
        return [e for e in (_normalise(r) for r in data if isinstance(r, dict)) if e]
    if ext == ".csv":
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig", "replace")))
        return [e for e in (_normalise(r) for r in reader) if e]
    if ext == ".eml":
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        e = _from_message(msg)
        return [e] if e else []
    if ext == ".mbox":
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mbox") as tmp:
            tmp.write(raw)
            path = tmp.name
        try:
            box = mailbox.mbox(path, factory=lambda f: email.message_from_binary_file(f, policy=email.policy.default))
            return [e for e in (_from_message(m) for m in box) if e]
        finally:
            Path(path).unlink(missing_ok=True)
    raise ValueError("Use a .json, .csv, .mbox or .eml file.")


def split(emails: list[dict], held_share: float = 0.10, seed: int = 42) -> tuple[list[dict], list[dict]]:
    """Same file, same split, every time (fixed seed)."""
    shuffled = emails[:]
    random.Random(seed).shuffle(shuffled)
    n_held = max(1, round(len(shuffled) * held_share)) if len(shuffled) > 1 else 0
    return shuffled[n_held:], shuffled[:n_held]
