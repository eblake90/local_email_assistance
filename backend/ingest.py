"""Loading a set of emails into the two SQLite files (raw.sqlite and filtered.sqlite, see db_schema.py).

    file  ->  email + reply pairs  ->  90% "knowledge" / 10% "held back"  ->  database

For every email: the raw text is stored, a filtered copy is made ONCE on this computer (personal details replaced by
numbered markers, the only copy the agents' Database MCP can read; the marker key stays in raw.sqlite) and, for the
90%, a vector from the local embedding model. The "Hide personal details" switch and the Always/Never hide lists are
applied at that moment (hide_rules), so changing them only affects emails stored afterwards. The held-back
10% gets no vector and its real reply is not stored: those emails later play the part of new mail.

This is plain code. No LLM takes part in an import.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Callable

from . import config, embedder, enron, importer, redaction
from email.utils import getaddresses

from .db import Database, now
from .gmail_parse import describe

ADDRESS = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")

Progress = Callable[..., None]   # (what is happening, done, total, **extras such as phase="read", scanned=...)

DATA_TABLES = ("writes", "checkpoints", "org_facts", "contact_notes", "preferences", "approvals", "drafts",
               "run_matches", "runs", "embeddings", "replies_filtered", "replies", "emails_filtered", "marker_keys",
               "email_recipients", "emails", "contacts", "threads")        # children before parents, so foreign keys hold while emptying


def read_file(name: str, path: Path, max_pairs: int = config.MAX_PAIRS, progress: Progress | None = None) -> list[dict]:
    """Emails from an uploaded file. Big mail archives (the Enron download) are read as a stream; small files
    (.json, .csv, .mbox, .eml) go through the app's own reader."""
    path = Path(path)
    if path.is_dir() or enron.is_archive(name):
        tick = (lambda done, total, **info: progress("Reading the archive for emails that were answered", done, total,
                                                     phase="read", **info)) if progress else None
        return enron.pairs(path, max_pairs=max_pairs, progress=tick)
    return importer.parse(name, path.read_bytes())


def email_id(e: dict) -> str:
    text = f"{e.get('from_addr', '')}|{e.get('subject', '')}|{(e.get('body') or '')[:500]}"
    return "e" + hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=8).hexdigest()


def addresses(value) -> list[tuple[str, str]]:
    """(name, address) pairs from a To or Cc header (a string or a list), lower-case addresses, no duplicates."""
    text = ", ".join(value) if isinstance(value, (list, tuple)) else str(value or "")
    seen, out = set(), []
    for name, addr in getaddresses([text]):
        addr = addr.strip().lower()
        if ADDRESS.fullmatch(addr) and addr not in seen:
            seen.add(addr)
            out.append((name.strip(), addr))
    return out


def _thread_id(e: dict) -> str:
    """The conversation an email belongs to: Gmail's own thread id when there is one, else the subject without
    Re:/Fwd: plus everyone on it (sender, To and Cc), so a reply in either direction lands in the same thread."""
    if e.get("thread_id"):
        return e["thread_id"]
    base = re.sub(r"^\s*((re|fw|fwd)\s*:\s*)+", "", e.get("subject", ""), flags=re.IGNORECASE).strip().lower()
    people = sorted({(e.get("from_addr") or "").lower()} | {a for _, a in addresses(e.get("to"))}
                    | {a for _, a in addresses(e.get("cc"))})
    return "t" + hashlib.blake2b(f"{base}|{'|'.join(people)}".encode(), digest_size=8).hexdigest()


def own_addresses(db: Database) -> set[str]:
    """The mailbox owner's address(es), never suggested as a recipient: from Gmail's profile when connected, else the
    address most of the stored emails were sent to."""
    known = {a for a in (db.setting("my_addresses") or "").split(",") if a}
    if known:
        return known
    row = db.one("SELECT c.address, count(*) AS n FROM email_recipients r JOIN contacts c ON c.id = r.contact_id "
                 "WHERE r.role = 'to' GROUP BY c.address ORDER BY n DESC LIMIT 1")
    total = db.value("SELECT count(*) FROM emails") or 0
    return {row["address"]} if row and total and row["n"] * 3 >= total else set()


def clear(db: Database) -> None:
    """Empties everything except the settings."""
    with db.tx() as con:
        for table in DATA_TABLES:
            con.execute(f"DELETE FROM {table}")


DEMO_EMAILS = "SELECT id FROM emails WHERE source IS NOT 'gmail'"
DEMO_RUNS = f"SELECT id FROM runs WHERE email_id IN ({DEMO_EMAILS})"


def clear_demo(con) -> None:
    """Inside an open transaction: removes every demo row (the Enron archive or another dropped file, with its runs,
    drafts, approvals, saved agent state and demo memory) and nothing from Live Mode. A new demo file replaces the
    old demo set; the real Gmail emails, their runs and the memory learnt from them stay as they are."""
    for sql in (
            f"DELETE FROM writes WHERE thread_id IN (SELECT thread_key FROM runs WHERE id IN ({DEMO_RUNS}))",
            f"DELETE FROM checkpoints WHERE thread_id IN (SELECT thread_key FROM runs WHERE id IN ({DEMO_RUNS}))",
            "DELETE FROM org_facts WHERE mode IS NOT 'live'",
            "DELETE FROM contact_notes WHERE mode IS NOT 'live'",
            "DELETE FROM preferences WHERE mode IS NOT 'live'",
            f"DELETE FROM replies_filtered WHERE email_id IN ({DEMO_EMAILS})",
            f"DELETE FROM replies WHERE email_id IN ({DEMO_EMAILS})",
            f"UPDATE replies SET approval_id = NULL WHERE approval_id IN (SELECT id FROM approvals WHERE draft_id IN "
            f"(SELECT id FROM drafts WHERE run_id IN ({DEMO_RUNS})))",
            f"DELETE FROM approvals WHERE draft_id IN (SELECT id FROM drafts WHERE run_id IN ({DEMO_RUNS}))",
            f"DELETE FROM drafts WHERE run_id IN ({DEMO_RUNS})",
            f"DELETE FROM run_matches WHERE run_id IN ({DEMO_RUNS}) OR email_id IN ({DEMO_EMAILS})",
            f"DELETE FROM calendar_events WHERE email_id IN ({DEMO_EMAILS})",
            f"DELETE FROM runs WHERE id IN ({DEMO_RUNS})",
            f"DELETE FROM embeddings WHERE email_id IN ({DEMO_EMAILS})",
            f"DELETE FROM emails_filtered WHERE email_id IN ({DEMO_EMAILS}) OR mode IS NOT 'live'",
            f"DELETE FROM marker_keys WHERE email_id IN ({DEMO_EMAILS})",
            f"DELETE FROM email_recipients WHERE email_id IN ({DEMO_EMAILS})",
            f"DELETE FROM inbox WHERE email_id IN ({DEMO_EMAILS})",
            f"DELETE FROM emails WHERE id IN ({DEMO_EMAILS})",
            "DELETE FROM contacts WHERE id NOT IN (SELECT from_contact_id FROM emails WHERE from_contact_id IS NOT NULL)"
            " AND id NOT IN (SELECT contact_id FROM email_recipients)",
            "DELETE FROM threads WHERE id NOT IN (SELECT thread_id FROM emails WHERE thread_id IS NOT NULL)"):
        con.execute(sql)


RULES_KEY = "hide_rules"


def hide_rules(db: Database) -> dict:
    """The switch and the two lists as the app last saved them (Agent.set_hide_rules); on by default."""
    try:
        return {**redaction.DEFAULT_RULES, **json.loads(db.setting(RULES_KEY) or "{}")}
    except ValueError:
        return dict(redaction.DEFAULT_RULES)


def _attachments(e: dict) -> list[dict]:
    """Name, type and size of each attachment (never the file)."""
    files = e.get("attachments_json")
    try:
        files = json.loads(files) if isinstance(files, str) else (files or [])
    except ValueError:
        files = []
    return describe([f for f in files if isinstance(f, dict)])


def hide_many(emails: list[dict], rules: dict | None) -> list[dict]:
    """The one filter pass for a list of emails (see redaction.mark_many). Bodies and replies are cut to
    FILTERED_CHARS first."""
    cut = config.FILTERED_CHARS
    out = []
    for start in range(0, len(emails), 200):
        out += redaction.mark_many([
            {"from_name": e.get("from_name", ""), "from_addr": e.get("from_addr", ""), "to": e.get("to", "me"),
             "subject": e.get("subject", ""), "body": (e.get("body") or "")[:cut], "reply": (e.get("reply") or "")[:cut],
             "attachments": _attachments(e)} for e in emails[start:start + 200]], rules)
    return out


def mode_of(source: str) -> str:
    """Demo or live. Only emails from the real Gmail are live; the Enron archive, any other dropped file and a typed
    email are demo. The two never mix: retrieval, thread history and memory only use rows of the email's own mode."""
    return "live" if source == "gmail" else "demo"


def email_mode(db_or_con, email_id: str) -> str:
    row = db_or_con.execute("SELECT source FROM emails WHERE id = ?", (email_id,)).fetchone() \
        if hasattr(db_or_con, "execute") else db_or_con.one("SELECT source FROM emails WHERE id = ?", (email_id,))
    return mode_of(row[0] if row else "")


def add_filtered(con, eid: str, hidden: dict, *, thread_id: str, contact_id: int, split: str, received_at: str,
                 sort_label: str | None = None, mode: str = "demo") -> None:
    """Writes the filtered copy of one email (to filtered.sqlite) and its marker key (to raw.sqlite)."""
    f = hidden["fields"]
    con.execute(
        "INSERT OR REPLACE INTO emails_filtered (email_id, subject, body, redaction_on, items, kinds, filtered_at,"
        " thread_id, from_contact_id, split, received_at, sort_label, from_name, from_addr, to_addr, attachments,"
        " redaction_why, from_first, mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (eid, f["subject"], f["body"], int(hidden["on"]), hidden["items"], ",".join(hidden["kinds"]), now(),
         thread_id, contact_id, split, received_at, sort_label, f["from_name"], f["from_addr"], f["to"],
         json.dumps(f["attachments"]) if f["attachments"] else None, hidden["why"], f.get("from_first") or "", mode))
    con.execute("DELETE FROM marker_keys WHERE email_id = ?", (eid,))
    con.executemany("INSERT INTO marker_keys (email_id, placeholder, value, kind) VALUES (?, ?, ?, ?)",
                    [(eid, ph, value, kind) for ph, value, kind in hidden["key"]])


def add_key(con, eid: str, key) -> None:
    """Adds markers made later for the same email (for example for a reply a person approved)."""
    con.executemany("INSERT OR IGNORE INTO marker_keys (email_id, placeholder, value, kind) VALUES (?, ?, ?, ?)",
                    [(eid, ph, value, kind) for ph, value, kind in key])


def backfill_first_names(db: Database) -> int:
    """Emails stored before the sender's first name had its own marker get one now (marker added to the key in
    raw.sqlite, from_first set in filtered.sqlite), so replies to them can greet by first name. Returns how many."""
    rows = db.all("SELECT f.email_id, f.redaction_on, c.name FROM emails_filtered f JOIN emails e ON e.id = f.email_id "
                  "LEFT JOIN contacts c ON c.id = e.from_contact_id WHERE f.from_first IS NULL")
    for r in rows:
        first = redaction.first_name(r["name"] or "")
        marks = marker_map(db, r["email_id"])
        value = (marks._placeholder("PERSON", first) if r["redaction_on"] else first) if first else ""
        with db.tx() as con:
            if first and r["redaction_on"]:
                add_key(con, r["email_id"], marks.key())
            con.execute("UPDATE emails_filtered SET from_first = ? WHERE email_id = ?", (value, r["email_id"]))
    return len(rows)


def marker_map(db: Database, eid: str) -> redaction.RunMap:
    """One stored email's markers, from its key in raw.sqlite (used by the gatekeeper to put real values back)."""
    on = db.value("SELECT redaction_on FROM emails_filtered WHERE email_id = ?", (eid,))
    key = [(r["placeholder"], r["value"]) for r in db.all(
        "SELECT placeholder, value FROM marker_keys WHERE email_id = ?", (eid,))]
    return redaction.RunMap.from_key(bool(on), key)


def add_reply(con, eid: str, body: str, filtered: str, *, author: str = "human", sent_at: str = "",
              approval_id: int | None = None, items: int = 0, kinds: list | tuple = ()) -> int:
    rid = con.execute("INSERT INTO replies (email_id, body, sent_at, author, approval_id) VALUES (?, ?, ?, ?, ?)",
                      (eid, body, sent_at, author, approval_id)).lastrowid
    con.execute("INSERT INTO replies_filtered (reply_id, email_id, body, author, sent_at, items, kinds, filtered_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, eid, filtered, author, sent_at, items, ",".join(kinds), now()))
    return rid


def store_email(db: Database, con, e: dict, hidden: dict, *, split: str, source: str, with_reply: bool = False,
                vector=None, model=None) -> None:
    """Writes one email inside an open transaction: its thread and sender, the raw row, the filtered copy with its
    marker key and, when asked, the reply that was sent and the email's vector. `hidden` comes from hide_many()."""
    contact = db.contact_id(con, e.get("from_addr", ""), e.get("from_name", ""))
    thread = _thread_id(e)
    at = e.get("received") or ""
    con.execute("INSERT INTO threads (id, subject, first_at, last_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET last_at = max(last_at, excluded.last_at), "
                "first_at = min(first_at, excluded.first_at)", (thread, e.get("subject", ""), at, at))
    con.execute("INSERT INTO emails (id, thread_id, from_contact_id, to_addr, subject, body, received_at, split,"
                " source, attachments) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (e["id"], thread, contact, e.get("to", "me"), e.get("subject", ""), e.get("body", ""), at, split,
                 source, e.get("attachments_json")))
    for role in ("to", "cc"):                     # everyone the email went to, by contact number
        for name, addr in addresses(e.get(role)):
            con.execute("INSERT OR IGNORE INTO email_recipients (email_id, contact_id, role) VALUES (?, ?, ?)",
                        (e["id"], db.contact_id(con, addr, name), role))
    add_filtered(con, e["id"], hidden, thread_id=thread, contact_id=contact, split=split, received_at=at,
                 mode=mode_of(source))
    if with_reply and (e.get("reply") or "").strip():
        add_reply(con, e["id"], e["reply"], hidden["fields"]["reply"], author="human", sent_at=e.get("replied") or "",
                  items=hidden["items"], kinds=hidden["kinds"])
    if vector is not None:
        con.execute("INSERT OR REPLACE INTO embeddings (email_id, model, dim, vector) VALUES (?, ?, ?, ?)",
                    (e["id"], model.name, model.dim, embedder.pack(vector)))


def ingest(db: Database, emails: list[dict], source_name: str, progress: Progress | None = None,
           held_share: float = 0.10, seed: int = 42, rules: dict | None = None) -> dict:
    """Replaces the demo set of emails (Enron Demo Mode) with `emails`; Live Mode's real Gmail emails and what was
    learnt from them are kept. Returns the counts shown on the Setup tab."""
    say = progress or (lambda *_, **__: None)
    unique: dict[str, dict] = {}
    for e in emails:
        if (e.get("body") or "").strip() or (e.get("subject") or "").strip():
            unique.setdefault(email_id(e), e)
    rows = [dict(e, id=eid) for eid, e in unique.items()]
    if not rows:
        raise ValueError("No emails were found in that file.")
    stored, held = importer.split(rows, held_share, seed)        # same fixed seed as before: same split every time
    for e in stored:
        e["split"] = "knowledge"
    for e in held:
        e["split"] = "held_back"
    rows = stored + held
    total = len(rows)

    # 1. the filtered copies, made once (Presidio, on this computer)
    rules = rules if rules is not None else hide_rules(db)
    say("Hiding personal details in the stored copies", 0, total, phase="hide")
    hidden = []
    for start in range(0, total, 200):
        hidden += hide_many(rows[start:start + 200], rules)
        say("Hiding personal details in the stored copies", min(start + 200, total), total, phase="hide")

    # 2. vectors for the 90%, from the local model
    say("Embedding the emails with the local model", 0, len(stored), phase="embed")
    model = embedder.get()
    vectors = []
    for start in range(0, len(stored), 64):
        chunk = stored[start:start + 64]
        vectors.extend(model.embed([embedder.email_text(e.get("subject", ""), e.get("body", "")) for e in chunk]))
        say("Embedding the emails with the local model", min(start + 64, len(stored)), len(stored), phase="embed")

    # 3. one transaction: the old demo set goes and the new set arrives together, or nothing changes. Both files are saved
    # through the one raw connection (filtered.sqlite is attached), so a progress callback that raises (Cancel)
    # rolls back both. Nothing after the commit raises: "Done" is only a report.
    say("Saving to the database", 0, total, phase="save")
    with db.tx() as con:
        clear_demo(con)                       # never touches Live Mode
        for i, e in enumerate(rows):       # the held-back 10% gets no vector and its real reply is not stored
            known = e["split"] == "knowledge"
            store_email(db, con, e, hidden[i], split=e["split"], source="upload", with_reply=known,
                        vector=vectors[i] if known else None, model=model)
            if (i + 1) % 500 == 0:
                say("Saving to the database", i + 1, total, phase="save")
    counts = {"file": source_name, "emails": total, "stored": len(stored), "held_back": len(held),
              "with_reply": sum(1 for e in stored if (e.get("reply") or "").strip()), "model": model.name}
    db.set_setting("dataset", str(counts))
    say("Done", total, total, phase="done", stored=len(stored), held_back=len(held))
    return counts


def embed_new(db: Database, email_id: str) -> bool:
    """The embed script for one new email: makes its vector with the local model from the stored email and saves it in
    the embeddings table, unless it already has one from the current model. Runs in the app, outside the sandbox,
    whenever a new email arrives and before the agent starts, so the Database MCP only ever compares stored vectors and
    never loads a model. Returns True when a vector was made."""
    model = embedder.get()
    if db.one("SELECT 1 FROM embeddings WHERE email_id = ? AND model = ?", (email_id, model.name)):
        return False
    row = db.one("SELECT subject, body FROM emails WHERE id = ?", (email_id,))
    if not row:
        return False
    vector = model.embed([embedder.email_text(row["subject"] or "", row["body"] or "")])[0]
    db.run("INSERT OR REPLACE INTO embeddings (email_id, model, dim, vector) VALUES (?, ?, ?, ?)",
           (email_id, model.name, model.dim, embedder.pack(vector)))
    return True


def add_incoming(db: Database, e: dict, source: str = "upload", rules: dict | None = None) -> str:
    """Stores one new email that is not in the database yet (a live Gmail email, or one typed in by hand for a test):
    the raw email, and its filtered copy made once, which the Database MCP serves to Fetch email. Returns its id."""
    eid = e.get("id") or email_id(e)
    if db.one("SELECT 1 FROM emails WHERE id = ?", (eid,)):
        return eid
    hidden = hide_many([e], rules if rules is not None else hide_rules(db))[0]
    with db.tx() as con:
        store_email(db, con, dict(e, id=eid, received=e.get("received") or now()), hidden, split="held_back",
                    source=source)
    return eid


def add_pairs(db: Database, emails: list[dict], source: str = "gmail", progress: Progress | None = None,
              rules: dict | None = None) -> dict:
    """Adds emails (with the reply the person sent, when there is one) to the knowledge the agents search, without
    touching what is already stored: the one-time import of a real mailbox. No split and no held-back set: in live use
    every past email is knowledge and new emails arrive one by one. Emails already stored are skipped."""
    say = progress or (lambda *_, **__: None)
    rows = [e for e in emails if (e.get("body") or e.get("subject") or "").strip()]
    for e in rows:
        e["id"] = e.get("id") or email_id(e)
    known = {r["id"] for r in db.all("SELECT id FROM emails")}
    rows = [e for e in rows if e["id"] not in known]
    total = len(rows)
    model = embedder.get()
    rules = rules if rules is not None else hide_rules(db)
    added = 0
    for start in range(0, total, 64):
        chunk = rows[start:start + 64]
        hidden = hide_many(chunk, rules)
        vectors = model.embed([embedder.email_text(e.get("subject", ""), e.get("body", "")) for e in chunk])
        with db.tx() as con:
            for i, e in enumerate(chunk):
                store_email(db, con, e, hidden[i], split="knowledge", source=source, with_reply=True,
                            vector=vectors[i], model=model)
                added += 1
        say("Saving the imported emails", min(start + 64, total), total)
    return {"added": added, "skipped": len(emails) - added,
            "with_reply": sum(1 for e in rows if (e.get("reply") or "").strip()), "model": model.name}
