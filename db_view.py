"""Read-only look into the app's SQLite files for the Database tab: tables, columns, links and rows.

Files are opened with mode=ro and only SELECT / PRAGMA run, so this tab can never change the data.
"""
from __future__ import annotations

import json
import sqlite3
import struct
from pathlib import Path

import ormsgpack

from backend.db_schema import GROUPS, SOFT_LINKS

DB_FILES = [("raw.sqlite", "Raw database"),
            ("filtered.sqlite", "Filtered database (read by the agents)")]
MAX_CELL = 4000          # longer text is cut, with a note
PAGE = 10


def databases(folder: Path) -> list[dict]:
    out = []
    for fname, label in DB_FILES:
        path = folder / fname
        if not path.exists():
            out.append({"name": fname, "label": label, "exists": False, "tables": [], "soft_links": []})
            continue
        try:
            out.append(describe(path, fname, label))
        except sqlite3.Error as e:
            out.append({"name": fname, "label": label, "exists": True, "error": str(e), "tables": [], "soft_links": []})
    return out


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=3)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _group(table: str) -> tuple[str, str, int]:
    for label, key, names in GROUPS:
        if table in names:
            return label, key, names.index(table)
    return "Other", "other", 0


def describe(path: Path, fname: str, label: str) -> dict:
    con = _connect(path)
    try:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        tables = []
        for t in names:
            cols = [{"name": c[1], "type": c[2] or "", "notnull": bool(c[3]), "pk": c[5]}
                    for c in con.execute(f"PRAGMA table_info({_q(t)})")]
            fks = [{"from": f[3], "table": f[2], "to": f[4] or "id"}
                   for f in con.execute(f"PRAGMA foreign_key_list({_q(t)})")]
            rows = con.execute(f"SELECT COUNT(*) FROM {_q(t)}").fetchone()[0]
            g_label, g_key, order = _group(t)
            tables.append({"name": t, "group": g_label, "group_key": g_key, "order": order, "rows": rows,
                           "columns": cols, "fks": fks})
        tables.sort(key=lambda x: (x["order"], x["name"]))
        present = set(names)
        soft = [s for s in SOFT_LINKS if s["table"] in present and s["to_table"] in present]
        return {"name": fname, "label": label, "exists": True, "size": path.stat().st_size,
                "tables": tables, "soft_links": soft}
    finally:
        con.close()


def rows(folder: Path, fname: str, table: str, offset: int = 0, limit: int = PAGE,
         key: str = "", value: str = "") -> dict:
    """One page of a table. With key and value, only the rows where that column equals the value (audit links)."""
    if fname not in {f for f, _ in DB_FILES}:
        raise ValueError("unknown database")
    path = folder / fname
    con = _connect(path)
    try:
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if table not in names:
            raise ValueError("unknown table")
        types = {c[1]: (c[2] or "") for c in con.execute(f"PRAGMA table_info({_q(table)})")}
        where, args = "", ()
        if key:
            if key not in types:
                raise ValueError("unknown column")
            where, args = f" WHERE CAST({_q(key)} AS TEXT) = ?", (str(value),)
        cur = con.execute(f"SELECT * FROM {_q(table)}{where} LIMIT ? OFFSET ?",
                          args + (max(1, min(limit, 100)), max(0, offset)))
        cols = [d[0] for d in cur.description]
        data = [[cell(table, c, v, r, cols) for c, v in zip(cols, r)] for r in cur.fetchall()]
        total = con.execute(f"SELECT COUNT(*) FROM {_q(table)}{where}", args).fetchone()[0]
        return {"columns": [{"name": c, "type": types.get(c, "")} for c in cols], "rows": data, "total": total,
                "offset": offset}
    finally:
        con.close()


def cell(table: str, col: str, v, row, cols) -> dict:
    """A cell as {text, kind, full?}: blobs become readable (vectors summarised, JSON / msgpack decoded)."""
    if v is None:
        return {"text": "NULL", "kind": "null"}
    if isinstance(v, (int, float)):
        return {"text": str(v), "kind": "num"}
    if isinstance(v, bytes):
        if col == "vector" or (table == "embeddings" and len(v) % 4 == 0):
            n = len(v) // 4
            head = ", ".join(f"{x:.3f}" for x in struct.unpack(f"<{min(n, 6)}f", v[: min(n, 6) * 4]))
            return {"text": f"[{n}-dim vector]", "kind": "blob", "full": f"{n} numbers: [{head}, …]"}
        kind = dict(zip(cols, row)).get("type") if "type" in cols else None
        decoded = decode_blob(v, kind)
        if decoded is not None:
            full = json.dumps(decoded, indent=2, ensure_ascii=False, default=_plain)
            return {"text": _short(json.dumps(decoded, ensure_ascii=False, default=_plain), 120), "kind": "json",
                    "full": _short(full, MAX_CELL)}
        return {"text": f"[{len(v):,} bytes]", "kind": "blob"}
    s = str(v)
    out = {"text": _short(s, 120), "kind": "text"}
    if len(s) > 120 or "\n" in s:
        out["full"] = _short(s, MAX_CELL)
    return out


def _plain(o) -> str:
    return f"[{len(o):,} bytes]" if isinstance(o, bytes) else str(o)


def _short(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def decode_blob(v: bytes, kind: str | None):
    """LangGraph stores checkpoints as JSON or msgpack. Returns a plain value, or None when it can't be read.
    msgpack is only unpacked into plain values (ormsgpack, which LangGraph itself uses); the objects LangGraph packs
    as extensions are shown as {"_type", "value"} and never built, because the blobs come from the sandbox."""
    if kind in (None, "json") or v[:1] in (b"{", b"["):
        try:
            return json.loads(v.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            pass
    if kind in (None, "msgpack"):
        try:
            return ormsgpack.unpackb(v, ext_hook=_ext, option=ormsgpack.OPT_NON_STR_KEYS)
        except Exception:
            return None
    return None


def _ext(code: int, payload: bytes):
    try:
        inner = ormsgpack.unpackb(payload, ext_hook=_ext, option=ormsgpack.OPT_NON_STR_KEYS)
    except Exception:
        return f"[extension {code}, {len(payload)} bytes]"
    if isinstance(inner, list) and len(inner) >= 2:
        return {"_type": ".".join(str(x) for x in inner[:2]), "value": inner[2] if len(inner) > 2 else None}
    return {"_object": inner}


RAW_CAP = 20000          # characters of one raw email body shown; longer bodies are cut, with a note
THREAD_CAP = 6           # same window as the Database MCP hands the agents with each match
EXAMPLE_AUTHORS = ("human", "agent_edited")


def raw_past_email(folder: Path, email_id: str) -> dict:
    """A past email as it arrived (real names), with the reply that was used and the rest of the conversation window
    the agents were given with it. For the person in Tab 1 only: read from raw.sqlite with mode=ro, never handed to
    the agents or the sandbox."""
    path = folder / "raw.sqlite"
    if not email_id or not path.exists():
        return {"error": "That past email is not stored."}
    con = _connect(path)
    con.row_factory = sqlite3.Row
    try:
        head = con.execute("SELECT thread_id FROM emails WHERE id = ?", (email_id,)).fetchone()
        if not head:
            return {"error": "That past email is not stored any more."}
        thread_id = head["thread_id"] or ""
        ids = [r[0] for r in con.execute("SELECT id FROM emails WHERE thread_id = ? ORDER BY received_at, id",
                                         (thread_id,))] if thread_id else [email_id]
        i = ids.index(email_id) if email_id in ids else 0
        start = max(0, i - (THREAD_CAP - 1))
        stop = min(len(ids), start + THREAD_CAP)
        start = max(0, stop - THREAD_CAP)
        window = [_raw_one(con, eid, eid == email_id) for eid in ids[start:stop]]
        return {"email_id": email_id, "thread_size": len(ids), "emails": window}
    finally:
        con.close()


def _raw_one(con: sqlite3.Connection, email_id: str, matched: bool) -> dict:
    e = con.execute("SELECT e.subject, e.body, e.received_at, e.to_addr, c.address, c.name FROM emails e "
                    "LEFT JOIN contacts c ON c.id = e.from_contact_id WHERE e.id = ?", (email_id,)).fetchone()
    people = {"to": [], "cc": []}
    for r in con.execute("SELECT r.role, c.address, c.name FROM email_recipients r JOIN contacts c ON c.id = r.contact_id "
                         "WHERE r.email_id = ? ORDER BY c.address", (email_id,)):
        people[r["role"]].append(_who(r["name"], r["address"]))
    marks = ",".join("?" * len(EXAMPLE_AUTHORS))
    reply = con.execute(f"SELECT body, sent_at, author FROM replies WHERE email_id = ? AND author IN ({marks}) "
                        "ORDER BY id DESC LIMIT 1", (email_id, *EXAMPLE_AUTHORS)).fetchone()
    body = e["body"] or ""
    return {"email_id": email_id, "matched": matched, "subject": e["subject"] or "", "received_at": e["received_at"] or "",
            "from": _who(e["name"], e["address"]),
            "to": ", ".join(people["to"]) or (e["to_addr"] or ""), "cc": ", ".join(people["cc"]),
            "body": _short(body, RAW_CAP), "cut": len(body) > RAW_CAP,
            "reply": {"body": _short(reply["body"] or "", RAW_CAP), "sent_at": reply["sent_at"] or "",
                      "author": reply["author"]} if reply else None}


def _who(name, address) -> str:
    if not address:
        return ""
    return f"{name} <{address}>" if name and name != address else address
