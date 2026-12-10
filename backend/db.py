"""The two SQLite files, and the only connection allowed to write to them.

raw.sqlite holds everything the agents must never read (raw emails, replies, contacts, runs, drafts, approvals,
settings, checkpoints); filtered.sqlite holds only what the Database MCP may read (filtered copies, vectors, long-term
memory). See db_schema.py in this folder. The app process owns ONE write connection behind a lock: it opens raw.sqlite and attaches
filtered.sqlite as "filtered", so table names need no prefix and one transaction can write to both (WAL mode: one
writer, many readers). The MCP servers open their own read-only connections, the Database MCP to filtered.sqlite only.
"""
from __future__ import annotations

import sqlite3
import threading
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from . import config, db_schema

INDEXES = """
CREATE INDEX IF NOT EXISTS emails_thread ON emails(thread_id);
CREATE INDEX IF NOT EXISTS emails_split ON emails(split);
CREATE INDEX IF NOT EXISTS emails_from ON emails(from_contact_id);
CREATE INDEX IF NOT EXISTS replies_email ON replies(email_id);
CREATE INDEX IF NOT EXISTS runs_email ON runs(email_id);
CREATE INDEX IF NOT EXISTS runs_key ON runs(thread_key);
"""

FILTERED_INDEXES = """
CREATE INDEX IF NOT EXISTS filtered_thread ON emails_filtered(thread_id);
CREATE INDEX IF NOT EXISTS replies_f_email ON replies_filtered(email_id);
CREATE INDEX IF NOT EXISTS notes_contact ON contact_notes(contact_id);
"""


# Columns added after the first release: older files get them on start (CREATE TABLE IF NOT EXISTS skips them).
ADDED_COLUMNS = {"emails_filtered": ["from_name TEXT", "from_addr TEXT", "to_addr TEXT", "attachments TEXT",
                                     "redaction_why TEXT", "from_first TEXT", "mode TEXT"],
                 "preferences": ["contact_id INTEGER", "mode TEXT"],
                 "contact_notes": ["mode TEXT"],
                 "org_facts": ["mode TEXT"],
                 "approvals": ["sent_at TEXT", "sent_message_id TEXT", "final_to TEXT", "final_cc TEXT",
                               "final_subject TEXT"],
                 "drafts": ["cc TEXT", "version INTEGER DEFAULT 1", "note TEXT"],
                 "calendar_events": ["meet_link TEXT", "attendees TEXT", "invites_sent INTEGER DEFAULT 0",
                                     "time_zone TEXT"]}


def _add_columns(con: sqlite3.Connection) -> None:
    for table, columns in ADDED_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if not have:                                  # the table lives in the other file
            continue
        for column in columns:
            if column.split()[0] not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column}")


def _backfill_modes(con: sqlite3.Connection) -> None:
    """Rows stored before demo and live were kept apart get their mode once: from the email's source, and for memory
    from the email of the approval it came from (no approval: demo)."""
    con.execute("UPDATE filtered.emails_filtered SET mode = CASE WHEN (SELECT source FROM main.emails "
                "WHERE id = email_id) = 'gmail' THEN 'live' ELSE 'demo' END WHERE mode IS NULL")
    for table in ("preferences", "contact_notes", "org_facts"):
        con.execute(f"UPDATE filtered.{table} SET mode = coalesce((SELECT CASE WHEN e.source = 'gmail' THEN 'live' "
                    "ELSE 'demo' END FROM main.approvals a JOIN main.drafts d ON d.id = a.draft_id "
                    "JOIN main.runs r ON r.id = d.run_id JOIN main.emails e ON e.id = r.email_id "
                    "WHERE a.id = source_approval_id), 'demo') WHERE mode IS NULL")


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.filtered_path = self.path.with_name(config.FILTERED_DB_NAME)
        self.lock = threading.RLock()
        first = sqlite3.connect(self.filtered_path)           # filtered.sqlite gets its own tables first
        try:
            first.execute("PRAGMA journal_mode = WAL")
            first.executescript(db_schema.FILTERED_SCHEMA + FILTERED_INDEXES)
            _add_columns(first)
            first.execute("CREATE INDEX IF NOT EXISTS filtered_mode ON emails_filtered(mode)")
        finally:
            first.close()
        self.con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode = WAL")
        self.con.execute("PRAGMA synchronous = NORMAL")
        self.con.execute("PRAGMA foreign_keys = ON")
        self.con.executescript(db_schema.RAW_SCHEMA + db_schema.CHECKPOINT_SCHEMA + INDEXES)
        _add_columns(self.con)
        self.con.execute("ATTACH DATABASE ? AS filtered", (str(self.filtered_path),))
        self.con.execute("PRAGMA filtered.synchronous = NORMAL")
        _backfill_modes(self.con)

    @contextmanager
    def tx(self):
        """One write transaction. Everything inside is saved together, or not at all."""
        with self.lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                yield self.con
            except BaseException:
                self.con.execute("ROLLBACK")
                raise
            else:
                self.con.execute("COMMIT")

    def run(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.con.execute(sql, params)

    def all(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.con.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.con.execute(sql, params).fetchone()

    def value(self, sql: str, params: tuple | dict = ()):
        row = self.one(sql, params)
        return row[0] if row else None

    def close(self) -> None:
        with self.lock:
            self.con.close()

    # --- small helpers used in several places ---------------------------------------------------------------------
    def contact_id(self, con: sqlite3.Connection, address: str, name: str = "") -> int:
        address = (address or "").strip().lower() or "unknown@unknown.invalid"
        row = con.execute("SELECT id, name FROM contacts WHERE address = ?", (address,)).fetchone()
        if row:
            if name and not row["name"]:
                con.execute("UPDATE contacts SET name = ? WHERE id = ?", (name, row["id"]))
            return row["id"]
        return con.execute("INSERT INTO contacts (address, name, domain) VALUES (?, ?, ?)",
                           (address, name, address.split("@")[-1])).lastrowid

    def set_setting(self, key: str, value: str) -> None:
        with self.tx() as con:
            con.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (key, value, now()))

    def setting(self, key: str, default: str = "") -> str:
        v = self.value("SELECT value FROM settings WHERE key = ?", (key,))
        return default if v is None else v


_open: dict[str, Database] = {}
_open_lock = threading.Lock()


def get(folder: Path | None = None) -> Database:
    """The app's single database object for a data folder."""
    path = (folder or config.data_dir()) / config.DB_NAME
    with _open_lock:
        db = _open.get(str(path))
        if db is None:
            db = _open[str(path)] = Database(path)
        return db


def forget(folder: Path | None = None) -> None:
    """Closes the database of a folder (tests use a fresh folder each time)."""
    path = (folder or config.data_dir()) / config.DB_NAME
    with _open_lock:
        db = _open.pop(str(path), None)
    if db:
        db.close()


def read_only(path: Path) -> sqlite3.Connection:
    """A connection that cannot change the file, whatever is asked of it."""
    uri = "file:" + urllib.parse.quote(Path(path).resolve().as_posix(), safe="/:") + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    return con
