"""Database MCP server: the agents' only way into the SQLite file.

    python -m backend.mcp_database /path/to/filtered.sqlite

It is limited in four ways, each enough by itself:
  1. it is given only filtered.sqlite: raw emails, contacts, runs and settings are in another file (raw.sqlite) whose
     path it never sees;
  2. the file is opened read-only (mode=ro), so nothing can be changed through this server;
  3. an SQLite authorizer refuses every table except the filtered copies, the vectors and the memory tables, and
     refuses ATTACH, so even a query nobody planned for cannot reach anything else;
  4. there are only the fixed tools below. There is no "run this SQL" tool.

get_email hands Fetch email the filtered copy of the new email, made once when it arrived (personal details already
replaced by numbered markers such as <PERSON_1>). search_similar compares vectors that are already stored. It never loads a model and never embeds anything: the embed
script in the app makes every email's vector when the email arrives (backend/ingest.py, embed_new and ingest).

Demo and live never mix: every tool takes the mode ("demo" or "live") from the email it is asked about and only reads
rows of that mode, so an email from the real Gmail is never answered from the Enron demo, or the other way round.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
from pathlib import Path

import numpy as np
from mcp.server.mcpserver import MCPServer


from . import config, db, db_schema, mcp_errors

server = MCPServer("email-assistant-database",
                   instructions="Read-only access to filtered copies of past emails, their replies and the "
                                "assistant's long-term memory.")
_con: sqlite3.Connection | None = None
_schema_problem = ""          # set when the file is older than this code; every tool then says so
tool = mcp_errors.tool(server, check=lambda: _schema_problem)
_lock = threading.Lock()
_vectors: dict = {}           # (model, mode) -> {"stamp", "ids", "matrix"}

ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}


def authorizer(action, arg1, arg2, _db_name, _source):
    """SQLite asks this before every single read. Only SELECTs on the allowed tables get through."""
    if action == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if arg1 in db_schema.AGENT_READABLE else sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if action in ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def open_guarded(path: Path) -> sqlite3.Connection:
    con = db.read_only(path)
    con.set_authorizer(authorizer)
    return con


def schema_problem(con: sqlite3.Connection) -> str:
    """This server cannot add columns (the file is read-only), so a file made by older code is named, not used."""
    missing = []
    for table, columns in db.ADDED_COLUMNS.items():
        if table not in db_schema.AGENT_READABLE:
            continue
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        missing += [f"{table}.{c.split()[0]}" for c in columns if have and c.split()[0] not in have]
    if not missing:
        return ""
    return ("The database file is older than the code (missing " + ", ".join(missing) + "). "
            "Restart the app so it can update the file.")


def connect(path: Path) -> None:
    global _con, _schema_problem
    first = db.read_only(path)             # checked before the authorizer, which refuses PRAGMA
    try:
        _schema_problem = schema_problem(first)
    finally:
        first.close()
    _con = open_guarded(path)


def _rows(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        return _con.execute(sql, params).fetchall()


def _short(text: str | None, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " [...]"


def _mode(email_id: str) -> str | None:
    """The mode of a stored email: "demo" or "live" (None when it is not stored)."""
    rows = _rows("SELECT mode FROM emails_filtered WHERE email_id = ?", (email_id,))
    return rows[0]["mode"] if rows else None


def _load_vectors(model: str, mode: str | None) -> tuple[list[str], np.ndarray]:
    """Vectors made by the current model for emails of one mode, kept in memory and reloaded only when the table
    changed."""
    stamp = tuple(_rows("SELECT count(*), coalesce(max(rowid), 0) FROM embeddings WHERE model = ?", (model,))[0])
    cached = _vectors.get((model, mode))
    if not cached or cached["stamp"] != stamp:
        rows = _rows("SELECT v.email_id, v.vector FROM embeddings v JOIN emails_filtered e ON e.email_id = v.email_id "
                     "WHERE v.model = ? AND e.mode IS ?", (model, mode))
        matrix = np.vstack([np.frombuffer(r["vector"], dtype="<f4") for r in rows]) if rows \
            else np.zeros((0, config.EMBED_DIM), dtype="<f4")
        cached = _vectors[(model, mode)] = {"stamp": stamp, "ids": [r["email_id"] for r in rows], "matrix": matrix}
    return cached["ids"], cached["matrix"]


@tool()
def get_email(email_id: str) -> dict:
    """One email in full, as filtered when it arrived: sender, recipient, subject, body, and the name, type and size
    of any attachments. Personal details are numbered markers (<PERSON_1>, <EMAIL_ADDRESS_1>)."""
    rows = _rows("SELECT email_id, thread_id, from_name, from_addr, to_addr, subject, body, received_at, attachments,"
                 " redaction_on, from_first FROM emails_filtered WHERE email_id = ?", (email_id,))
    if not rows:
        return {"found": False}
    r = rows[0]
    return {"found": True, "id": r["email_id"], "thread_id": r["thread_id"] or "", "from_name": r["from_name"] or "",
            "from_first": r["from_first"] or "", "from_addr": r["from_addr"] or "", "to": r["to_addr"] or "", "subject": r["subject"] or "",
            "body": r["body"] or "", "received": r["received_at"] or "",
            "attachments": json.loads(r["attachments"]) if r["attachments"] else [],
            "details_hidden": bool(r["redaction_on"])}


THREAD_CAP = 6          # emails of one past conversation handed over with each match
SHORT = 300             # characters kept of the other emails (and replies) of that conversation
LONG = 1200             # characters kept of the matched email and its reply
THREAD_BLEND_OWN = 0.6    # weight of the new email in the search vector; the rest goes to its thread
THREAD_BLEND_LAST = 2     # earlier emails of the thread blended in
EXAMPLE_AUTHORS = ("human", "agent_edited")   # replies the assistant wrote that nobody edited are never examples


def _example_reply(email_id: str) -> sqlite3.Row | None:
    """The latest reply a person wrote or edited for an email, or None."""
    marks = ",".join("?" * len(EXAMPLE_AUTHORS))
    rows = _rows(f"SELECT body, author FROM replies_filtered WHERE email_id = ? AND author IN ({marks}) "
                 "ORDER BY reply_id DESC LIMIT 1", (email_id, *EXAMPLE_AUTHORS))
    return rows[0] if rows else None


def _thread_window(thread_id: str, matched: str, exclude: str, mode: str | None) -> tuple[list[dict], int]:
    """At most THREAD_CAP emails of one past conversation, in date order: the matched email with its reply and the
    emails just before it (later ones only when there are not enough earlier ones). Filtered copies of one mode only."""
    rows = _rows("SELECT email_id, subject, body, received_at FROM emails_filtered WHERE thread_id = ? AND email_id != ?"
                 " AND mode IS ? ORDER BY received_at, email_id", (thread_id, exclude, mode)) if thread_id else []
    ids = [r["email_id"] for r in rows]
    if matched not in ids:
        return [], len(rows)
    i = ids.index(matched)
    start = max(0, i - (THREAD_CAP - 1))
    stop = min(len(rows), start + THREAD_CAP)
    start = max(0, stop - THREAD_CAP)
    window = []
    for r in rows[start:stop]:
        size = LONG if r["email_id"] == matched else SHORT
        reply = _example_reply(r["email_id"])
        window.append({"email_id": r["email_id"], "subject": r["subject"] or "", "body": _short(r["body"], size),
                       "received_at": r["received_at"] or "", "reply": _short(reply["body"], size) if reply else "",
                       "reply_author": reply["author"] if reply else "", "matched": r["email_id"] == matched})
    return window, len(rows)


@tool()
def search_similar(email_id: str, k: int = config.TOP_K) -> dict:
    """Finds the past conversations most like the stored email `email_id`, by comparing its stored vector with the
    stored vectors of past emails. One match per conversation (its best-scoring email), never the email's own
    conversation (Load thread history covers that). Each match comes with its conversation: up to 6 emails in date
    order around the matched one, each with the reply that was sent.

    Only replies a person wrote or edited count as examples; replies the assistant wrote and a person
    approved unchanged are left out, so the assistant does not learn from its own unedited text. Only emails of the
    same mode are searched: a live email never gets Enron examples, a demo email never gets real Gmail ones.
    """
    k = max(1, min(int(k), 10))
    own = _rows("SELECT model, vector FROM embeddings WHERE email_id = ?", (email_id,))
    if not own:
        return {"matches": [], "searched": 0, "model": "", "problem": "this email has no stored vector yet"}
    model = own[0]["model"]
    mode = _mode(email_id)
    ids, matrix = _load_vectors(model, mode)
    if not ids:
        return {"matches": [], "searched": 0, "model": model, "searched_with": "this email"}
    here = _rows("SELECT thread_id, received_at FROM emails_filtered WHERE email_id = ?", (email_id,))
    own_thread = (here[0]["thread_id"] if here else "") or ""
    query, used = _search_vector(email_id, model, np.frombuffer(own[0]["vector"], dtype="<f4"), own_thread,
                                 (here[0]["received_at"] if here else "") or "", mode)
    scores = matrix @ query                                  # every vector has length 1, so this is cosine similarity
    used_threads: set[str] = set()
    matches = []
    for i in np.argsort(-scores):
        eid = ids[int(i)]
        if eid == email_id:
            continue
        email = _rows("SELECT subject, body, received_at, sort_label, thread_id FROM emails_filtered "
                      "WHERE email_id = ? AND split = 'knowledge' AND mode IS ?", (eid, mode))   # waiting emails are no example
        if not email:
            continue
        thread = email[0]["thread_id"] or f"single:{eid}"
        if thread == own_thread or thread in used_threads:   # one match per conversation, never our own
            continue
        reply = _example_reply(eid)
        if not reply and _rows("SELECT 1 FROM replies_filtered WHERE email_id = ? LIMIT 1", (eid,)):
            continue                                         # it has a reply, but only an unedited agent one
        used_threads.add(thread)
        window, size = _thread_window(email[0]["thread_id"] or "", eid, email_id, mode)
        matches.append({"email_id": eid, "score": round(float(scores[int(i)]), 4), "thread_id": email[0]["thread_id"] or "",
                        "subject": email[0]["subject"] or "", "body": _short(email[0]["body"], LONG),
                        "received_at": email[0]["received_at"] or "", "label": email[0]["sort_label"] or "",
                        "reply": _short(reply["body"], LONG) if reply else "",
                        "reply_author": reply["author"] if reply else "",
                        "thread": window, "thread_size": size})
        if len(matches) == k:
            break
    return {"matches": matches, "searched": len(ids), "model": model, "mode": mode or "",
            "searched_with": f"this email + {used} thread emails" if used else "this email"}


def _search_vector(email_id: str, model: str, own: np.ndarray, thread_id: str, received_at: str,
                   mode: str | None) -> tuple[np.ndarray, int]:
    """The vector to search with. A short reply like "Yes, Thursday works" says little on its own, so when the email
    has earlier stored emails in its conversation, search with 0.6 x its own vector + 0.4 x the mean of the last
    THREAD_BLEND_LAST earlier ones, scaled back to length 1. Stored vectors only: no model, no LLM call."""
    if not thread_id:
        return own, 0
    rows = _rows("SELECT v.vector FROM emails_filtered e JOIN embeddings v ON v.email_id = e.email_id AND v.model = ? "
                 "WHERE e.thread_id = ? AND e.email_id != ? AND e.received_at <= ? AND e.mode IS ? "
                 "ORDER BY e.received_at DESC, e.email_id DESC LIMIT ?",
                 (model, thread_id, email_id, received_at, mode, THREAD_BLEND_LAST))
    if not rows:
        return own, 0
    earlier = np.mean([np.frombuffer(r["vector"], dtype="<f4") for r in rows], axis=0)
    blend = THREAD_BLEND_OWN * own + (1 - THREAD_BLEND_OWN) * earlier
    norm = float(np.linalg.norm(blend))
    return (blend / norm).astype("<f4") if norm else own, len(rows)


@tool()
def count_emails() -> dict:
    """How many emails are stored, how many have a reply and how many have a vector: in all, and for each mode
    ("demo": the Enron archive or another dropped file, "live": the real Gmail)."""
    one = lambda sql, *p: _rows(sql, p)[0][0]   # noqa: E731
    out = {"knowledge": one("SELECT count(*) FROM emails_filtered WHERE split = 'knowledge'"),
           "held_back": one("SELECT count(*) FROM emails_filtered WHERE split = 'held_back'"),
           "with_reply": one("SELECT count(DISTINCT email_id) FROM replies_filtered"),
           "embedded": one("SELECT count(*) FROM embeddings")}
    for mode in ("demo", "live"):
        out[mode] = {
            "knowledge": one("SELECT count(*) FROM emails_filtered WHERE split = 'knowledge' AND mode = ?", mode),
            "held_back": one("SELECT count(*) FROM emails_filtered WHERE split = 'held_back' AND mode = ?", mode),
            "with_reply": one("SELECT count(DISTINCT r.email_id) FROM replies_filtered r JOIN emails_filtered e "
                              "ON e.email_id = r.email_id WHERE e.mode = ?", mode),
            "embedded": one("SELECT count(*) FROM embeddings v JOIN emails_filtered e ON e.email_id = v.email_id "
                            "WHERE e.mode = ?", mode)}
    return out


@tool()
def get_thread_history(thread_id: str, limit: int = config.HISTORY_LIMIT, exclude_email_id: str = "") -> dict:
    """Earlier emails of the same conversation, oldest first, each with the reply that was sent (filtered copies).
    Only emails of the same mode as `exclude_email_id` (the email being answered); without it, nothing."""
    limit = max(1, min(int(limit), 10))
    mode = _mode(exclude_email_id) if exclude_email_id else None
    rows = _rows("SELECT email_id, subject, body, received_at FROM emails_filtered WHERE thread_id = ? AND "
                 "email_id != ? AND mode = ? ORDER BY received_at DESC, email_id LIMIT ?",
                 (thread_id, exclude_email_id, mode, limit)) if mode else []
    history = []
    for r in reversed(rows):
        reply = _rows("SELECT body, author, sent_at FROM replies_filtered WHERE email_id = ? "
                      "ORDER BY reply_id DESC LIMIT 1", (r["email_id"],))
        history.append({"email_id": r["email_id"], "subject": r["subject"] or "", "body": _short(r["body"], 800),
                        "received_at": r["received_at"] or "",
                        "reply": _short(reply[0]["body"], 800) if reply else "",
                        "reply_author": reply[0]["author"] if reply else ""})
    return {"thread_id": thread_id, "history": history}


@tool()
def get_memory(email_id: str) -> dict:
    """What the assistant has learnt from a person's past approvals, edits and rejections. First what applies to this
    email's sender (found by contact number, never by name): their greeting and sign-off, and notes about them. Then
    the general writing preferences (only keys the sender has no value of their own for) and facts about the
    organisation. Only what was learnt in the same mode (demo or live) as this email."""
    sender = _rows("SELECT from_contact_id, mode FROM emails_filtered WHERE email_id = ?", (email_id,))
    contact = sender[0]["from_contact_id"] if sender else None
    mode = sender[0]["mode"] if sender else None
    if not mode:
        return {"sender_preferences": [], "contact_notes": [], "preferences": [], "org_facts": []}
    own = _rows("SELECT key, value FROM preferences WHERE contact_id IS NOT NULL AND contact_id = ? AND mode = ? "
                "ORDER BY id DESC LIMIT 10", (contact, mode)) if contact is not None else []
    notes = _rows("SELECT note FROM contact_notes WHERE contact_id = ? AND mode = ? ORDER BY id DESC LIMIT 10",
                  (contact, mode)) if contact is not None else []
    taken = {p["key"] for p in own}
    prefs = [p for p in _rows("SELECT key, value FROM preferences WHERE contact_id IS NULL AND mode = ? "
                              "ORDER BY id DESC LIMIT 20", (mode,)) if p["key"] not in taken]
    facts = _rows("SELECT fact FROM org_facts WHERE mode = ? ORDER BY id DESC LIMIT 20", (mode,))
    return {"sender_preferences": [{"key": p["key"], "value": p["value"] or ""} for p in own],
            "contact_notes": [n["note"] or "" for n in notes],
            "preferences": [{"key": p["key"], "value": p["value"] or ""} for p in prefs],
            "org_facts": [f["fact"] for f in facts]}


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit("usage: python -m backend.mcp_database /path/to/filtered.sqlite")
    connect(Path(sys.argv[1]))
    server.run("stdio")


if __name__ == "__main__":
    main()
