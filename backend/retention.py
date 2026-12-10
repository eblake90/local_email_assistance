"""Deleting data: a retention period, and "forget this person".

Both remove an email together with everything that hangs off it: the filtered copy, replies, vector, agent runs,
drafts, approvals, memory learnt from those approvals and the LangGraph checkpoints of those runs. After a delete the
freed pages are wiped (secure_delete) and the file is compacted, so the text does not linger inside the file.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .db import Database


def _delete_emails(con, ids: list[str]) -> dict:
    counts = {"emails": 0, "replies": 0, "runs": 0, "memory_items": 0, "checkpoints": 0}
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        marks = ",".join("?" * len(chunk))
        runs = [r[0] for r in con.execute(f"SELECT id FROM runs WHERE email_id IN ({marks})", chunk)]
        keys = [r[0] for r in con.execute(f"SELECT thread_key FROM runs WHERE email_id IN ({marks})", chunk)]
        run_marks = ",".join("?" * len(runs)) or "NULL"
        approvals = [r[0] for r in con.execute(
            f"SELECT a.id FROM approvals a JOIN drafts d ON d.id = a.draft_id WHERE d.run_id IN ({run_marks})", runs)]
        ap_marks = ",".join("?" * len(approvals)) or "NULL"
        for table in ("preferences", "contact_notes", "org_facts"):
            counts["memory_items"] += con.execute(
                f"DELETE FROM {table} WHERE source_approval_id IN ({ap_marks})", approvals).rowcount
        con.execute(f"DELETE FROM replies_filtered WHERE email_id IN ({marks})", chunk)
        counts["replies"] += con.execute(f"DELETE FROM replies WHERE email_id IN ({marks})", chunk).rowcount
        con.execute(f"DELETE FROM approvals WHERE id IN ({ap_marks})", approvals)
        con.execute(f"DELETE FROM drafts WHERE run_id IN ({run_marks})", runs)
        con.execute(f"DELETE FROM run_matches WHERE run_id IN ({run_marks}) OR email_id IN ({marks})", runs + chunk)
        key_marks = ",".join("?" * len(keys)) or "NULL"
        con.execute(f"DELETE FROM writes WHERE thread_id IN ({key_marks})", keys)
        counts["checkpoints"] += con.execute(f"DELETE FROM checkpoints WHERE thread_id IN ({key_marks})",
                                             keys).rowcount
        counts["runs"] += con.execute(f"DELETE FROM runs WHERE id IN ({run_marks})", runs).rowcount
        con.execute(f"DELETE FROM embeddings WHERE email_id IN ({marks})", chunk)
        con.execute(f"DELETE FROM emails_filtered WHERE email_id IN ({marks})", chunk)
        counts["emails"] += con.execute(f"DELETE FROM emails WHERE id IN ({marks})", chunk).rowcount
    con.execute("DELETE FROM threads WHERE id NOT IN (SELECT thread_id FROM emails WHERE thread_id IS NOT NULL)")
    return counts


def _compact(db: Database) -> None:
    with db.lock:
        for schema in ("main", "filtered"):        # raw.sqlite and filtered.sqlite
            db.con.execute(f"PRAGMA {schema}.wal_checkpoint(TRUNCATE)")
            db.con.execute(f"VACUUM {schema}")


def forget_contact(db: Database, address: str) -> dict:
    """Deletes everything stored about one sender (an erasure request). Returns what was removed."""
    address = (address or "").strip().lower()
    db.run("PRAGMA main.secure_delete = ON")
    db.run("PRAGMA filtered.secure_delete = ON")
    with db.tx() as con:
        row = con.execute("SELECT id FROM contacts WHERE address = ?", (address,)).fetchone()
        if not row:
            return {"found": False, "emails": 0}
        ids = [r[0] for r in con.execute("SELECT id FROM emails WHERE from_contact_id = ?", (row["id"],))]
        counts = _delete_emails(con, ids)
        counts["memory_items"] += con.execute("DELETE FROM contact_notes WHERE contact_id = ?", (row["id"],)).rowcount
        counts["memory_items"] += con.execute("DELETE FROM preferences WHERE contact_id = ?", (row["id"],)).rowcount
        con.execute("DELETE FROM email_recipients WHERE contact_id = ?", (row["id"],))
        con.execute("DELETE FROM contacts WHERE id = ?", (row["id"],))
    _compact(db)
    return {"found": True, **counts}


def apply_retention(db: Database, days: int) -> dict:
    """Deletes emails received more than `days` days ago. 0 or less keeps everything."""
    if int(days) <= 0:
        return {"emails": 0, "kept_forever": True}
    cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%dT%H:%M:%S")
    db.run("PRAGMA main.secure_delete = ON")
    db.run("PRAGMA filtered.secure_delete = ON")
    with db.tx() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM emails WHERE received_at != '' AND received_at < ?",
                                         (cutoff,))]
        counts = _delete_emails(con, ids) if ids else {"emails": 0}
        con.execute("DELETE FROM contacts WHERE id NOT IN (SELECT from_contact_id FROM emails "
                    "WHERE from_contact_id IS NOT NULL) AND id NOT IN (SELECT contact_id FROM contact_notes) "
                    "AND id NOT IN (SELECT contact_id FROM email_recipients)")
    if ids:
        _compact(db)
    return {"cutoff": cutoff, **counts}
