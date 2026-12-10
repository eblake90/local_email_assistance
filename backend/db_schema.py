"""The SQLite layout: two files in the user data folder.

raw.sqlite       everything the agents must never read: emails exactly as they arrived, replies, contacts, threads,
                 each email's marker key (marker -> real value), agent runs, drafts, approvals, settings, and
                 LangGraph's checkpoints (written and read only by the app's gatekeeper, never by an MCP server).
filtered.sqlite  only what the Database MCP may read: the filtered copies of emails and replies (made once, when the
                 email arrives: personal details replaced by numbered markers), the email vectors, and the
                 long-term memory (notes a person types are filtered too).

The Database MCP is given only the path of filtered.sqlite, opened read-only, so the agents cannot reach raw data at
all; the authorizer allowlist in backend/mcp_database.py stays as a second layer. The app opens raw.sqlite and attaches
filtered.sqlite, so one transaction can write to both. Foreign keys only link tables inside the same file; links
between the files (filtered email -> raw email) are by id and shown as soft links.

Demo and live never mix. Every filtered email and every memory row carries a mode: "demo" (the Enron archive or
another dropped file) or "live" (the real Gmail). The Database MCP takes the mode from the email being answered and
only ever reads rows of that mode, so a live email is never answered from Enron examples, and the other way round.

In production this moves to PostgreSQL with pgvector: an app role that writes, an agent role with SELECT only on the
filtered schema, plus row-level security.
"""
from __future__ import annotations

RAW_DB = "raw.sqlite"
FILTERED_DB = "filtered.sqlite"

RAW_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY, subject TEXT, first_at TEXT, last_at TEXT);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY, address TEXT UNIQUE NOT NULL, name TEXT, domain TEXT);
CREATE TABLE IF NOT EXISTS emails (
    id TEXT PRIMARY KEY,
    thread_id TEXT REFERENCES threads(id),
    from_contact_id INTEGER REFERENCES contacts(id),
    to_addr TEXT, subject TEXT, body TEXT, received_at TEXT,
    split TEXT CHECK (split IN ('knowledge', 'held_back')),
    sort_label TEXT,
    source TEXT CHECK (source IN ('upload', 'gmail')),
    attachments TEXT);
CREATE TABLE IF NOT EXISTS email_recipients (
    email_id TEXT NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    role TEXT NOT NULL CHECK (role IN ('to', 'cc')),
    PRIMARY KEY (email_id, contact_id, role));
CREATE TABLE IF NOT EXISTS replies (
    id INTEGER PRIMARY KEY, email_id TEXT NOT NULL REFERENCES emails(id), body TEXT, sent_at TEXT,
    author TEXT NOT NULL DEFAULT 'human' CHECK (author IN ('human', 'agent', 'agent_edited')),
    approval_id INTEGER REFERENCES approvals(id));
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, email_id TEXT NOT NULL REFERENCES emails(id), thread_key TEXT,
    started_at TEXT, finished_at TEXT, status TEXT, redacted INTEGER,
    input_tokens INTEGER, output_tokens INTEGER, seconds REAL);
CREATE TABLE IF NOT EXISTS run_matches (
    run_id INTEGER NOT NULL REFERENCES runs(id), email_id TEXT NOT NULL REFERENCES emails(id),
    rank INTEGER NOT NULL, score REAL, PRIMARY KEY (run_id, rank));
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
    to_addr TEXT, subject TEXT, body TEXT, created_at TEXT, cc TEXT,
    version INTEGER DEFAULT 1, note TEXT);   -- version 2+ = rewritten from the person's note
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY, draft_id INTEGER NOT NULL REFERENCES drafts(id),
    decision TEXT CHECK (decision IN ('approved', 'edited', 'rejected')), final_body TEXT, decided_at TEXT,
    sent_at TEXT, sent_message_id TEXT, final_to TEXT, final_cc TEXT, final_subject TEXT);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS marker_keys (
    email_id TEXT NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    placeholder TEXT NOT NULL, value TEXT NOT NULL, kind TEXT,
    PRIMARY KEY (email_id, placeholder));
CREATE TABLE IF NOT EXISTS calendar_events (
    id INTEGER PRIMARY KEY,
    email_id TEXT REFERENCES emails(id) ON DELETE CASCADE,
    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    event_id TEXT, title TEXT, starts_at TEXT, ends_at TEXT, location TEXT, mode TEXT, created_at TEXT,
    meet_link TEXT, attendees TEXT, invites_sent INTEGER DEFAULT 0, time_zone TEXT);
CREATE TABLE IF NOT EXISTS inbox (
    id TEXT PRIMARY KEY,
    email_id TEXT REFERENCES emails(id) ON DELETE CASCADE,
    card TEXT NOT NULL, arrived_at TEXT, updated_at TEXT);
"""

# Links to raw.sqlite (email_id, contact id, approval id) are plain ids here: SQLite cannot link across files.
FILTERED_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS emails_filtered (
    email_id TEXT PRIMARY KEY, subject TEXT, body TEXT,
    redaction_on INTEGER, items INTEGER, kinds TEXT, filtered_at TEXT,
    thread_id TEXT, from_contact_id INTEGER, split TEXT, received_at TEXT, sort_label TEXT,
    from_name TEXT, from_addr TEXT, to_addr TEXT, attachments TEXT, redaction_why TEXT, from_first TEXT,
    mode TEXT CHECK (mode IN ('demo', 'live')));   -- demo = Enron or another dropped file; live = the real Gmail
CREATE TABLE IF NOT EXISTS replies_filtered (
    reply_id INTEGER PRIMARY KEY, email_id TEXT NOT NULL REFERENCES emails_filtered(email_id), body TEXT,
    author TEXT, sent_at TEXT, items INTEGER, kinds TEXT, filtered_at TEXT);
CREATE TABLE IF NOT EXISTS embeddings (
    email_id TEXT PRIMARY KEY REFERENCES emails_filtered(email_id), model TEXT, dim INTEGER, vector BLOB);
CREATE TABLE IF NOT EXISTS preferences (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, value TEXT, source_approval_id INTEGER, updated_at TEXT,
    contact_id INTEGER, mode TEXT);
CREATE TABLE IF NOT EXISTS contact_notes (
    id INTEGER PRIMARY KEY, contact_id INTEGER NOT NULL, note TEXT, source_approval_id INTEGER, mode TEXT);
CREATE TABLE IF NOT EXISTS org_facts (
    id INTEGER PRIMARY KEY, fact TEXT NOT NULL, source_approval_id INTEGER, mode TEXT);
"""

# LangGraph's checkpoints, in raw.sqlite (backend/db.py creates them; same shape as LangGraph's SqliteSaver).
CHECKPOINT_SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL DEFAULT '', checkpoint_id TEXT NOT NULL,
    parent_checkpoint_id TEXT, type TEXT, checkpoint BLOB, metadata BLOB,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id));
CREATE TABLE IF NOT EXISTS writes (
    thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL DEFAULT '', checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL, task_path TEXT NOT NULL DEFAULT '', idx INTEGER NOT NULL, channel TEXT NOT NULL,
    type TEXT, value BLOB,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx));
"""

# How the Database tab groups tables (tree and diagram). Anything not listed goes under "Other".
GROUPS = [
    ("Emails", "emails", ["threads", "contacts", "emails", "email_recipients", "marker_keys", "emails_filtered", "replies",
                          "replies_filtered", "embeddings"]),
    ("Agent runs", "runs", ["runs", "run_matches", "drafts", "approvals", "calendar_events"]),
    ("Agent memory: long-term", "memory", ["preferences", "contact_notes", "org_facts"]),
    ("Agent memory: short-term", "state", ["checkpoints", "writes"]),
    ("App: settings and the Emails tab list", "app", ["settings", "inbox"]),
]

# Which file each table lives in (the Database tab shows the two files as two databases).
TABLES_BY_FILE = {
    RAW_DB: ["threads", "contacts", "emails", "email_recipients", "marker_keys", "replies", "runs", "run_matches", "drafts", "approvals",
             "calendar_events", "settings", "inbox", "checkpoints", "writes"],
    FILTERED_DB: ["emails_filtered", "replies_filtered", "embeddings", "preferences", "contact_notes", "org_facts"],
}

# Tables the Database MCP (the agent's only way into the file) is blocked from reading, e.g. raw emails before the
# personal-data filter. The Database tab marks only the readable ones ("read by the agents"). The OpenAI key is never in
# SQLite: it lives in the OS keychain (or the mode-600 settings file when there is no keychain).
# The Database MCP may read ONLY these tables (an allowlist enforced by the authorizer in backend/mcp_database.py).
# emails_filtered and replies_filtered are the copies made after the personal-data filter; the memory tables hold
# what was learnt from human approvals.
AGENT_READABLE: set[str] = {"emails_filtered", "replies_filtered", "embeddings", "preferences", "contact_notes",
                            "org_facts"}
HIDDEN_FROM_AGENT: set[str] = {"emails", "email_recipients", "marker_keys", "replies", "contacts", "threads", "runs", "run_matches",
                               "drafts", "approvals", "calendar_events", "settings", "inbox", "checkpoints", "writes"}

# Links that are real but not declared as foreign keys, drawn dashed with a label.
SOFT_LINKS = [
    {"table": "emails_filtered", "from": "email_id", "to_table": "emails", "to": "id",
     "label": "filtered copy of (in raw.sqlite)"},
    {"table": "replies_filtered", "from": "reply_id", "to_table": "replies", "to": "id",
     "label": "filtered copy of (in raw.sqlite)"},
    {"table": "marker_keys", "from": "email_id", "to_table": "emails_filtered", "to": "email_id",
     "label": "puts back the real values of (in filtered.sqlite)"},
    {"table": "embeddings", "from": "email_id", "to_table": "emails", "to": "id",
     "label": "vector of (in raw.sqlite)"},
    {"table": "preferences", "from": "contact_id", "to_table": "contacts", "to": "id",
     "label": "for one sender, by contact number (in raw.sqlite); empty = for everyone"},
    {"table": "contact_notes", "from": "contact_id", "to_table": "contacts", "to": "id",
     "label": "about (in raw.sqlite)"},
    {"table": "checkpoints", "from": "thread_id", "to_table": "runs", "to": "thread_key",
     "label": "LangGraph thread = one run"},
    {"table": "writes", "from": "checkpoint_id", "to_table": "checkpoints", "to": "checkpoint_id",
     "label": "pending writes of a checkpoint"},
]

