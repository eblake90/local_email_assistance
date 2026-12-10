"""Who a reply goes to. Plain code, outside the sandbox: the LLM never chooses a recipient.

    To      always the person who wrote the email.
    Never   our own address: the signed-in Gmail address, or in the demo the address the email was sent To.
    Cc      pre-filled with everyone already on this conversation (minus our own address and the sender).
    Hints   people who were on To/Cc of most of the similar past emails from this sender become one-tap suggestions
            with a reason ("on 3 of 4 similar emails from this sender"). They are never added by themselves.

Only contacts already in the database can be suggested, so an email that says "cc x@y.com" adds nobody; a new
address can only be typed by the person.
"""
from __future__ import annotations

from .db import Database
from .ingest import own_addresses


def _people(db: Database, email_ids: list[str]) -> list[tuple[str, str, str]]:
    """(email_id, address, name) for the sender and every To/Cc recipient of these emails."""
    if not email_ids:
        return []
    marks = ",".join("?" * len(email_ids))
    return [(r["email_id"], r["address"], r["name"] or "") for r in db.all(
        f"SELECT e.id AS email_id, c.address, c.name FROM emails e JOIN contacts c ON c.id = e.from_contact_id "
        f"WHERE e.id IN ({marks}) UNION SELECT r.email_id, c.address, c.name FROM email_recipients r "
        f"JOIN contacts c ON c.id = r.contact_id WHERE r.email_id IN ({marks})", (*email_ids, *email_ids))]


def answering_as(db: Database, email_id: str) -> set[str]:
    """Who we are replying as. Live, that is the signed-in Gmail address (setting my_addresses). A demo email has no
    mailbox owner, even while Gmail is signed in, so the person it was sent To is taken as us and is never put on Cc."""
    if db.setting("my_addresses") and db.value("SELECT source FROM emails WHERE id = ?", (email_id,)) == "gmail":
        return set()
    return {r[0] for r in db.all("SELECT c.address FROM email_recipients r JOIN contacts c ON c.id = r.contact_id "
                                 "WHERE r.email_id = ? AND r.role = 'to'", (email_id,))}


def suggest(db: Database, email_id: str, matches: list[dict]) -> tuple[str, list[dict]]:
    """(the To address, [{"addr", "name", "reason", "prefill"}]) for a reply to `email_id`. `matches` are the past
    emails the look-up returned (each with "email_id" and, when it brought them, "thread")."""
    row = db.one("SELECT e.thread_id, e.from_contact_id, c.address FROM emails e JOIN contacts c "
                 "ON c.id = e.from_contact_id WHERE e.id = ?", (email_id,))
    if not row:
        return "", []
    sender = row["address"]
    skip = own_addresses(db) | {sender, "unknown@unknown.invalid"} | answering_as(db, email_id)
    out: dict[str, dict] = {}
    # 1. everyone already on this conversation: pre-ticked
    same = [r[0] for r in db.all("SELECT id FROM emails WHERE thread_id = ?", (row["thread_id"],))] \
        if row["thread_id"] else [email_id]
    for _, addr, name in _people(db, same):
        if addr not in skip and addr not in out:
            out[addr] = {"addr": addr, "name": name, "reason": "already on this conversation", "prefill": True}
    # 2. people on most of the similar past emails from this sender: one-tap suggestions, never added by themselves
    ids = [m["email_id"] for m in matches]
    for m in matches:
        ids += [t["email_id"] for t in m.get("thread") or []]
    ids = list(dict.fromkeys(ids))
    from_sender = [r[0] for r in db.all(
        f"SELECT id FROM emails WHERE from_contact_id = ? AND id IN ({','.join('?' * len(ids))})",
        (row["from_contact_id"], *ids))] if ids else []
    counts: dict[str, list] = {}
    for eid, addr, name in _people(db, from_sender):
        if addr not in skip and addr not in out:
            counts.setdefault(addr, [name, set()])[1].add(eid)
    total = len(from_sender)
    for addr, (name, seen) in sorted(counts.items(), key=lambda kv: -len(kv[1][1])):
        if len(seen) >= 2 and len(seen) * 2 >= total:
            out[addr] = {"addr": addr, "name": name, "prefill": False,
                         "reason": f"on {len(seen)} of {total} similar emails from this sender"}
    return sender, list(out.values())
