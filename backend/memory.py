"""Long-term memory: what the assistant keeps from one email to the next.

It is written in exactly one place, here, and only as the result of something a person did: approving a draft,
editing it, rejecting it, or typing a note to remember. Nothing an LLM writes goes into memory by itself, so an
email cannot plant an instruction that later runs follow.

What is kept:
    replies         the reply that was approved, marked with who wrote it:
                        agent          written by the assistant, approved unchanged
                        agent_edited   written by the assistant, changed by a person
                    (replies from the loaded email set are marked "human")
    preferences     how replies should be written (sign-off, greeting, things to avoid). A greeting or sign-off a
                    person edits is kept for that sender, by contact number (contact_id), never by name; the first
                    one also becomes the general fallback for senders with nothing of their own
    contact_notes   notes about one sender, by contact number
    org_facts       facts about the organisation

Every row points at the approval it came from, so it can be traced and removed. Every row also carries the mode of
the email it came from ("demo" or "live"): what was learnt in the Enron demo never shapes a live reply, and the other
way round.
The agents read all of this through the Database MCP (get_memory, search_similar, get_thread_history).
"""
from __future__ import annotations

import json

import re

from . import config, embedder, ingest, redaction
from .db import Database, now

SIGN_OFF = re.compile(r"^(best|kind|warm|many)?\s*(regards|wishes|thanks)\b|^(thanks|thank you|cheers|sincerely|yours)\b",
                      re.IGNORECASE)
GREETING = re.compile(r"^(hi|hello|dear|hey|good (morning|afternoon|evening))\b", re.IGNORECASE)


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def sign_off(text: str) -> str:
    for line in reversed(_lines(text)[-4:]):
        if SIGN_OFF.match(line) and len(line) <= 40:
            return line.rstrip(",.! ")
    return ""


def greeting_word(text: str) -> str:
    lines = _lines(text)
    found = GREETING.match(lines[0]) if lines else None
    return found.group(0).capitalize() if found else ""


def _set_preference(con, key: str, value: str, approval_id: int, contact_id: int | None, mode: str) -> int:
    """One value per key and mode, either for one sender (contact_id) or for everyone (contact_id empty)."""
    con.execute("DELETE FROM preferences WHERE key = ? AND contact_id IS ? AND mode IS ?", (key, contact_id, mode))
    return con.execute("INSERT INTO preferences (key, value, source_approval_id, updated_at, contact_id, mode) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (key, value, approval_id, now(), contact_id, mode)).lastrowid


def _set_style(con, key: str, value: str, approval_id: int, contact_id: int, mode: str) -> list[int]:
    """A greeting or sign-off a person chose: kept for this sender, and as the general fallback if there is none."""
    ids = [_set_preference(con, key, value, approval_id, contact_id, mode)]
    if not con.execute("SELECT 1 FROM preferences WHERE key = ? AND contact_id IS NULL AND mode IS ?",
                       (key, mode)).fetchone():
        ids.append(_set_preference(con, key, value, approval_id, None, mode))
    return ids


def store_manual_reply(db: Database, email_id: str, body: str, sent_at: str) -> list[dict]:
    """A person answered the email themselves in Gmail. Their reply is kept like any reply a person wrote (author
    "human"), filtered with the email's own markers, and the email joins the knowledge with its vector, so later runs
    still use it as an example. Returns the rows written (ids only), or [] if this reply was stored already."""
    body = (body or "").strip()
    if not body or db.one("SELECT 1 FROM replies WHERE email_id = ? AND author = 'human' AND sent_at = ?",
                          (email_id, sent_at)):
        return []
    marks = ingest.marker_map(db, email_id)
    filtered = marks.hide(body[: config.FILTERED_CHARS])
    has_vector = db.one("SELECT 1 FROM embeddings WHERE email_id = ?", (email_id,))
    if not has_vector:
        row = db.one("SELECT subject, body FROM emails WHERE id = ?", (email_id,))
        model = embedder.get()
        vector = model.embed([embedder.email_text(row["subject"], row["body"])])[0]
    audit = []
    with db.tx() as con:
        rid = ingest.add_reply(con, email_id, body, filtered, author="human", sent_at=sent_at,
                               items=marks.items, kinds=marks.kinds)
        ingest.add_key(con, email_id, marks.key())
        con.execute("UPDATE emails SET split = 'knowledge' WHERE id = ?", (email_id,))
        con.execute("UPDATE emails_filtered SET split = 'knowledge' WHERE email_id = ?", (email_id,))
        if not has_vector:
            con.execute("INSERT OR REPLACE INTO embeddings (email_id, model, dim, vector) VALUES (?, ?, ?, ?)",
                        (email_id, model.name, model.dim, embedder.pack(vector)))
        for db_name, table, key, value, label in (
                ("raw.sqlite", "replies", "id", rid, "the reply the person sent from Gmail"),
                ("filtered.sqlite", "replies_filtered", "reply_id", rid, "that reply, filtered (what later runs read)"),
                ("filtered.sqlite", "emails_filtered", "email_id", email_id, "the answered email, now knowledge"),
                ("filtered.sqlite", "embeddings", "email_id", email_id, "the vector of the answered email")):
            audit.append({"db": db_name, "table": table, "key": key, "id": value, "label": label})
    return audit


def learn(db: Database, outcome: dict, reason: str = "", remember: dict | None = None) -> dict:
    """Records a person's decision and what follows from it. `outcome` is what broker.resume() returned.
    `remember` is an optional note the person typed: {"about": "sender" | "organisation" | "writing", "text": ...}.
    Returns the approval id, a plain list of what was learnt (shown to the person) and `audit`: every row this
    decision wrote, as {"db": "raw.sqlite" | "filtered.sqlite", "table", "key" (the id column), "id", "label"}
    (ids only, no text)."""
    email_id, decision = outcome["email_id"], outcome["decision"]
    draft, final = outcome.get("draft_body") or "", outcome.get("final_body") or ""
    learnt: list[str] = []
    audit: list[dict] = []

    def record(db: str, table: str, label: str, **key) -> None:
        (name, value), = key.items()
        audit.append({"db": f"{db}.sqlite", "table": table, "key": name, "id": value, "label": label})
    record("raw", "drafts", "the draft the agent wrote", id=outcome["draft_id"])
    author = {"approved": "agent", "edited": "agent_edited"}.get(decision)
    vector = filtered = None
    # what a person types (a rejection reason, a note to remember) is filtered too: memory lives in filtered.sqlite,
    # which the Database MCP reads, so it holds no personal details either
    reason = redaction.filter_text(reason.strip()[:300])[0] if (reason or "").strip() else ""
    remember = dict(remember or {})
    if (remember.get("text") or "").strip():
        remember["text"] = redaction.filter_text(remember["text"].strip()[:500])[0]
    if author:                                   # work that needs the local models happens before the write lock
        row = db.one("SELECT subject, body FROM emails WHERE id = ?", (email_id,))
        # the approved reply gets this email's own markers (the same <PERSON_1> as in the email), new ones are added
        # to its key; when hiding was off for the email, the reply is stored as it is, like the email
        marks = ingest.marker_map(db, email_id)
        filtered = marks.hide(final[: config.FILTERED_CHARS])
        model = embedder.get()
        vector = model.embed([embedder.email_text(row["subject"], row["body"])])[0]
    with db.tx() as con:
        sent_to = outcome.get("final") or {}            # the To, Cc and subject the person approved (maybe edited)
        approval_id = con.execute("INSERT INTO approvals (draft_id, decision, final_body, decided_at, final_to, "
                                  "final_cc, final_subject) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                  (outcome["draft_id"], decision, final or None, now(), sent_to.get("to") or None,
                                   json.dumps(sent_to.get("cc") or []) if sent_to else None,
                                   sent_to.get("subject") or None)
                                  ).lastrowid
        record("raw", "approvals", "the person's decision and the final text", id=approval_id)
        contact = con.execute("SELECT from_contact_id FROM emails WHERE id = ?", (email_id,)).fetchone()[0]
        mode = ingest.email_mode(con, email_id)          # demo and live memory never mix
        if author:
            rid = ingest.add_reply(con, email_id, final, filtered, author=author, sent_at=now(),
                                   approval_id=approval_id, items=marks.items, kinds=marks.kinds)
            ingest.add_key(con, email_id, marks.key())
            record("raw", "replies", "the approved reply as written", id=rid)
            record("filtered", "replies_filtered", "the approved reply, filtered (what later runs can read)", reply_id=rid)
            record("filtered", "emails_filtered", "the answered email, now part of the knowledge", email_id=email_id)
            record("filtered", "embeddings", "the vector of the answered email", email_id=email_id)
            # the answered email joins the knowledge the next runs can retrieve
            con.execute("UPDATE emails SET split = 'knowledge' WHERE id = ?", (email_id,))
            con.execute("UPDATE emails_filtered SET split = 'knowledge' WHERE email_id = ?", (email_id,))
            con.execute("INSERT OR REPLACE INTO embeddings (email_id, model, dim, vector) VALUES (?, ?, ?, ?)",
                        (email_id, model.name, model.dim, embedder.pack(vector)))
            learnt.append("The reply was stored with this email, marked as written by the assistant"
                          + (" and edited by a person." if decision == "edited" else " (approved unchanged)."))
        if decision == "edited":
            new_off, new_hi = sign_off(final), greeting_word(final)
            if new_off and new_off != sign_off(draft):
                for pid in _set_style(con, "sign_off", f"Sign off with “{new_off}”.", approval_id, contact, mode):
                    record("filtered", "preferences", "a sign-off preference", id=pid)
                learnt.append(f"Preference for this sender: sign off with “{new_off}”.")
            if new_hi and new_hi != greeting_word(draft):
                for pid in _set_style(con, "greeting", f"Start replies with “{new_hi}” and their first name.",
                                      approval_id, contact, mode):
                    record("filtered", "preferences", "a greeting preference", id=pid)
                learnt.append(f"Preference for this sender: start with “{new_hi}”.")
        if decision == "rejected" and reason.strip():
            pid = con.execute("INSERT INTO preferences (key, value, source_approval_id, updated_at, mode) "
                              "VALUES (?, ?, ?, ?, ?)",
                              ("avoid", "A draft was rejected because: " + reason.strip()[:300], approval_id, now(),
                               mode)).lastrowid
            record("filtered", "preferences", "the lesson from the rejection", id=pid)
            learnt.append("Lesson from the rejection was saved.")
        note = (remember or {}).get("text", "").strip()[:500]
        if note:
            about = (remember or {}).get("about", "writing")
            if about == "sender":
                nid = con.execute("INSERT INTO contact_notes (contact_id, note, source_approval_id, mode) "
                                  "VALUES (?, ?, ?, ?)", (contact, note, approval_id, mode)).lastrowid
                record("filtered", "contact_notes", "your note about this sender (by contact number)", id=nid)
            elif about == "organisation":
                nid = con.execute("INSERT INTO org_facts (fact, source_approval_id, mode) VALUES (?, ?, ?)",
                                  (note, approval_id, mode)).lastrowid
                record("filtered", "org_facts", "your note about the organisation", id=nid)
            else:
                nid = con.execute("INSERT INTO preferences (key, value, source_approval_id, updated_at, mode) VALUES "
                                  "(?, ?, ?, ?, ?)", ("note", note, approval_id, now(), mode)).lastrowid
                record("filtered", "preferences", "your note about writing", id=nid)
            learnt.append(f"Your note was saved ({about}).")
    return {"approval_id": approval_id, "author": author or "", "learnt": learnt, "audit": audit}
