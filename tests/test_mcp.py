"""Brief item 2: the three MCP servers, spoken to over the real MCP protocol (each server is its own process)."""
import sqlite3

import pytest

from backend import config, mcp_database, mcp_hub


@pytest.fixture()
def hub(loaded, data_folder):
    h = mcp_hub.get(data_folder)
    yield h
    mcp_hub.forget(data_folder)


def test_database_server_offers_only_the_fixed_tools(hub):
    assert hub.tools("database") == ["count_emails", "get_email", "get_memory", "get_thread_history", "search_similar"]
    assert hub.tools("gmail") == ["create_draft", "send_draft"]   # cannot read mail; send_draft is for the app only
    assert hub.tools("calendar") == ["check_time", "create_event", "find_free_slots", "propose_event"]


def test_search_compares_stored_vectors_and_returns_similar_emails_with_their_replies(hub, loaded):
    db, _ = loaded
    counts = hub.call("database", "count_emails")
    assert {k: counts[k] for k in ("knowledge", "held_back", "with_reply", "embedded")} == \
        {"knowledge": 54, "held_back": 6, "with_reply": 54, "embedded": 54}
    assert counts["demo"] == {"knowledge": 54, "held_back": 6, "with_reply": 54, "embedded": 54}
    assert counts["live"] == {"knowledge": 0, "held_back": 0, "with_reply": 0, "embedded": 0}
    held, subject = db.one("SELECT id, subject FROM emails WHERE split = 'held_back' ORDER BY id LIMIT 1")
    # a new email has no vector until the embed script has run: the Database MCP cannot make one
    assert hub.call("database", "search_similar", {"email_id": held, "k": 3})["matches"] == []
    from backend import ingest
    assert ingest.embed_new(db, held) is True and ingest.embed_new(db, held) is False
    found = hub.call("database", "search_similar", {"email_id": held, "k": 3})
    assert len(found["matches"]) == 3 and found["searched"] == 55
    assert all(m["email_id"] != held for m in found["matches"])
    top = found["matches"][0]
    assert top["subject"].split()[0] == subject.split()[0] and top["reply"] and top["reply_author"] == "human"
    assert "Camilleri" not in str(found) and "Whitfield" not in str(found)        # only filtered copies come out
    # other held-back emails waiting for a reply are never offered as examples, even once they have a vector
    other = db.value("SELECT id FROM emails WHERE split = 'held_back' AND id != ? LIMIT 1", (held,))
    ingest.embed_new(db, other)
    assert other not in [m["email_id"] for m in hub.call("database", "search_similar", {"email_id": held, "k": 10})["matches"]]


def test_database_mcp_never_loads_an_embedding_model():
    import ast, inspect
    tree = ast.parse(inspect.getsource(mcp_database))
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not {"embedder", "fastembed", "onnxruntime"} & imported


def test_database_serves_the_filtered_copy_of_a_new_email(hub, loaded):
    db, _ = loaded
    held, name, addr = db.one("SELECT e.id, c.name, c.address FROM emails e JOIN contacts c ON c.id = e.from_contact_id"
                              " WHERE e.split = 'held_back' ORDER BY e.id LIMIT 1")
    email = hub.call("database", "get_email", {"email_id": held})
    assert email["found"] and email["body"] and email["details_hidden"] is True
    assert email["from_name"] == "<PERSON_1>" and email["from_addr"] == "<EMAIL_ADDRESS_1>"
    assert name not in str(email) and addr not in str(email)
    assert hub.call("database", "get_email", {"email_id": "nope"}) == {"found": False}


def test_gmail_demo_saves_drafts_and_sends_only_a_saved_one_once(hub):
    draft = hub.call("gmail", "create_draft", {"to": "someone@example.com", "subject": "RE: x", "body": "Hello"})
    assert draft["saved"] and draft["draft_id"].startswith("demo-draft-")
    assert hub.call("gmail", "send_draft", {"draft_id": "made-up"})["sent"] is False
    sent = hub.call("gmail", "send_draft", {"draft_id": draft["draft_id"]})
    assert sent["sent"] and sent["mode"] == "demo" and sent["to"] == "someone@example.com"
    assert hub.call("gmail", "send_draft", {"draft_id": draft["draft_id"]})["sent"] is False     # never twice


def test_calendar_demo_finds_slots_and_only_proposes(hub):
    slots = hub.call("calendar", "find_free_slots", {"days": 5, "minutes": 30})["slots"]
    assert 1 <= len(slots) <= 5 and all(s["start"] < s["end"] for s in slots)
    event = hub.call("calendar", "propose_event", {"title": "Review", "start": slots[0]["start"], "minutes": 30})
    assert event["proposed"] and event["created"] is False


def test_raw_and_filtered_data_live_in_two_files_and_the_door_only_gets_the_filtered_one(loaded, data_folder, hub):
    from backend import db_schema
    def tables(name):
        con = sqlite3.connect(data_folder / name)
        try:
            return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            con.close()
    raw, filtered = tables(config.DB_NAME), tables(config.FILTERED_DB_NAME)
    assert filtered == set(db_schema.TABLES_BY_FILE[config.FILTERED_DB_NAME]) == db_schema.AGENT_READABLE
    assert raw == set(db_schema.TABLES_BY_FILE[config.DB_NAME]) and not raw & filtered
    command = hub.command("database")
    assert str(data_folder / config.FILTERED_DB_NAME) in command
    assert not any(config.DB_NAME in part for part in command)                  # it never learns where raw.sqlite is


def test_database_door_cannot_read_raw_tables_or_write(loaded, data_folder):
    con = mcp_database.open_guarded(data_folder / config.FILTERED_DB_NAME)
    assert con.execute("SELECT count(*) FROM emails_filtered").fetchone()[0] == 60
    raw = str(data_folder / config.DB_NAME).replace("'", "''")
    for sql in ("SELECT body FROM emails", "SELECT address FROM contacts", "SELECT * FROM settings",
                "SELECT e.body FROM emails_filtered f JOIN emails e ON e.id = f.email_id",
                "SELECT name FROM sqlite_master", "PRAGMA table_info(emails)", "ATTACH DATABASE ':memory:' AS x",
                f"ATTACH DATABASE '{raw}' AS raw"):
        with pytest.raises(sqlite3.DatabaseError):
            con.execute(sql).fetchall()
    for sql in ("DELETE FROM emails_filtered", "UPDATE preferences SET value = 'x'",
                "INSERT INTO org_facts (fact) VALUES ('x')", "DROP TABLE embeddings"):
        with pytest.raises(sqlite3.DatabaseError):
            con.execute(sql)


def test_search_gives_one_match_per_conversation_with_its_thread(data_folder):
    """Thread A has three emails very close to the new one; the old search returned all three. Now A counts once,
    with its thread (at most 6 emails), and the other slots go to other conversations."""
    import numpy as np
    from backend import db as database, embedder
    store = database.get(data_folder)

    def vec(*weights):
        v = np.zeros(config.EMBED_DIM, dtype="<f4")
        v[: len(weights)] = weights
        return embedder.pack(v / np.linalg.norm(v))

    emails = [("new", "tNew", "held_back", "2026-01-09", vec(1, 0, 0))]
    emails += [(f"a{i}", "tA", "knowledge", f"2026-01-0{i}", vec(1, 0.1 + 0.02 * i, 0)) for i in range(1, 9)]
    emails += [("b1", "tB", "knowledge", "2026-01-01", vec(1, 0.5, 0)), ("c1", "tC", "knowledge", "2026-01-01",
                                                                         vec(1, 0.6, 0.1)),
               ("n1", "tNew", "knowledge", "2026-01-01", vec(1, 0, 0.01))]          # the new email's own thread
    with store.tx() as con:
        for eid, thread, split, at, v in emails:
            con.execute("INSERT INTO emails_filtered (email_id, subject, body, thread_id, split, received_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)", (eid, f"subject {eid}", f"body {eid} " * 80, thread, split, at))
            con.execute("INSERT INTO embeddings (email_id, model, dim, vector) VALUES (?, 'test', ?, ?)",
                        (eid, config.EMBED_DIM, v))
            if split == "knowledge":
                con.execute("INSERT INTO replies_filtered (email_id, body, author) VALUES (?, ?, 'human')",
                            (eid, f"reply to {eid}"))
    mcp_database.connect(store.filtered_path)
    found = mcp_database.search_similar("new", k=3)["matches"]
    assert [m["thread_id"] for m in found] == ["tA", "tB", "tC"]          # one per conversation, never tNew
    a = found[0]
    assert a["email_id"] == "a1" and a["thread_size"] == 8 and len(a["thread"]) == 6
    assert [e["email_id"] for e in a["thread"]] == ["a1", "a2", "a3", "a4", "a5", "a6"]   # date order around a1
    assert [e["matched"] for e in a["thread"]].count(True) == 1 and a["thread"][1]["reply"] == "reply to a2"
    assert len(a["thread"][1]["body"]) <= 310 < len(a["thread"][0]["body"])          # others cut short
    assert len(found[1]["thread"]) == 1                                              # a one-email thread


def test_short_reply_finds_the_right_conversation_only_with_the_thread_blend(data_folder):
    """"Yes, Thursday works" says little on its own: its own vector is closest to a past "yes, the invoice is paid"
    conversation. Blended with the last 2 emails of its thread (about a meeting), it finds the past meeting thread."""
    import numpy as np
    from backend import db as database, embedder
    store = database.get(data_folder)

    def vec(*weights):                      # dim 0 = meetings, dim 1 = invoices, dim 2 = short "yes" replies
        v = np.zeros(config.EMBED_DIM, dtype="<f4")
        v[: len(weights)] = weights
        return embedder.pack(v / np.linalg.norm(v))

    emails = [("yes", "tNow", "held_back", "2026-02-05", vec(0, 0, 1)),            # "Yes, Thursday works"
              ("now1", "tNow", "knowledge", "2026-02-01", vec(1, 0, 0)),           # "Can we meet next week?"
              ("now2", "tNow", "knowledge", "2026-02-02", vec(1, 0, 0.1)),         # "How about Thursday?"
              ("lone", "tLone", "held_back", "2026-02-05", vec(0, 0, 1)),          # same words, no thread
              ("meet", "tMeet", "knowledge", "2026-01-01", vec(1, 0, 0.4)),        # a past meeting conversation
              ("inv", "tInv", "knowledge", "2026-01-01", vec(0, 1, 0.8))]          # a past "yes, invoice paid"
    with store.tx() as con:
        for eid, thread, split, at, v in emails:
            con.execute("INSERT INTO emails_filtered (email_id, subject, body, thread_id, split, received_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)", (eid, f"subject {eid}", f"body {eid}", thread, split, at))
            con.execute("INSERT INTO embeddings (email_id, model, dim, vector) VALUES (?, 'test', ?, ?)",
                        (eid, config.EMBED_DIM, v))
            if split == "knowledge":
                con.execute("INSERT INTO replies_filtered (email_id, body, author) VALUES (?, ?, 'human')",
                            (eid, f"reply to {eid}"))
    mcp_database.connect(store.filtered_path)
    alone = mcp_database.search_similar("lone", k=1)
    assert [m["thread_id"] for m in alone["matches"]] == ["tInv"] and alone["searched_with"] == "this email"
    blended = mcp_database.search_similar("yes", k=1)
    assert [m["thread_id"] for m in blended["matches"]] == ["tMeet"]
    assert blended["searched_with"] == "this email + 2 thread emails"


def test_demo_and_live_never_mix_in_search_history_or_memory(hub, loaded):
    """Enron Demo Mode and Live Mode share one database but are never cross-used: a demo email is only answered from
    demo emails and demo memory, a live (real Gmail) email only from live ones, even when the texts are identical."""
    from backend import ingest
    db, _ = loaded
    off = {"enabled": False, "always": [], "never": []}
    held = db.value("SELECT id FROM emails WHERE split = 'held_back' ORDER BY id LIMIT 1")
    twin = db.one("SELECT e.subject, e.body, e.thread_id FROM emails e WHERE e.split = 'knowledge' ORDER BY id LIMIT 1")
    ingest.add_pairs(db, [{"from_addr": "live.person@example.org", "from_name": "Live Person", "to": "me@example.org",
                           "subject": twin["subject"], "body": twin["body"], "reply": "Live reply.",
                           "received": "2026-12-01T10:00:00"}], source="gmail", rules=off)
    live_past = db.value("SELECT id FROM emails WHERE source = 'gmail'")
    live_new = ingest.add_incoming(db, {"id": "live-new", "from_addr": "live.person@example.org", "from_name": "Live Person",
                                        "to": "me@example.org", "subject": twin["subject"], "body": twin["body"],
                                        "thread_id": twin["thread_id"], "received": "2026-12-02T10:00:00"},
                                   source="gmail", rules=off)
    for eid in (held, live_new):
        ingest.embed_new(db, eid)
    assert db.value("SELECT mode FROM emails_filtered WHERE email_id = ?", (held,)) == "demo"
    assert db.value("SELECT mode FROM emails_filtered WHERE email_id = ?", (live_new,)) == "live"

    demo = hub.call("database", "search_similar", {"email_id": held, "k": 10})
    assert demo["mode"] == "demo" and demo["matches"]
    assert live_past not in [m["email_id"] for m in demo["matches"]]
    live = hub.call("database", "search_similar", {"email_id": live_new, "k": 10})
    assert live["mode"] == "live" and [m["email_id"] for m in live["matches"]] == [live_past]
    assert live["searched"] == 2                                   # only the live vectors were compared

    # the live email was given a demo conversation's thread id: still none of the demo emails come back
    history = hub.call("database", "get_thread_history", {"thread_id": twin["thread_id"], "exclude_email_id": live_new})
    assert history["history"] == []

    with db.tx() as con:
        con.execute("INSERT INTO preferences (key, value, mode) VALUES ('sign_off', 'Cheers (demo)', 'demo')")
        con.execute("INSERT INTO preferences (key, value, mode) VALUES ('sign_off', 'Best (live)', 'live')")
        con.execute("INSERT INTO org_facts (fact, mode) VALUES ('Enron is in Houston', 'demo')")
    assert [p["value"] for p in hub.call("database", "get_memory", {"email_id": held})["preferences"]] == ["Cheers (demo)"]
    live_memory = hub.call("database", "get_memory", {"email_id": live_new})
    assert [p["value"] for p in live_memory["preferences"]] == ["Best (live)"] and live_memory["org_facts"] == []



def test_rows_stored_before_the_split_get_their_mode_on_start(loaded, data_folder):
    from backend import db as database, ingest
    db, _ = loaded
    live = ingest.add_incoming(db, {"id": "old-live", "from_addr": "a@example.org", "to": "me@example.org",
                                    "subject": "Old", "body": "Stored before the split."}, source="gmail",
                               rules={"enabled": False, "always": [], "never": []})
    with db.tx() as con:
        con.execute("UPDATE emails_filtered SET mode = NULL")
        con.execute("INSERT INTO org_facts (fact) VALUES ('learnt before the split')")
    database.forget(data_folder)
    db = database.get(data_folder)                                   # the app starting again
    assert db.value("SELECT mode FROM emails_filtered WHERE email_id = ?", (live,)) == "live"
    assert db.value("SELECT count(*) FROM emails_filtered WHERE mode IS NULL") == 0
    assert db.value("SELECT mode FROM org_facts") == "demo"


def test_a_new_demo_file_replaces_only_the_demo_and_keeps_live_mode(loaded, data_folder, tmp_path):
    """Importing the Enron archive again swaps the demo set; the real Gmail emails, their replies and what was learnt
    from them stay."""
    import fixtures
    from backend import ingest
    db, _ = loaded
    off = {"enabled": False, "always": [], "never": []}
    ingest.add_pairs(db, [{"from_addr": "live.person@example.org", "from_name": "Live Person", "to": "me@example.org",
                           "subject": "Real question", "body": "From my real inbox.", "reply": "Real answer.",
                           "received": "2026-12-01T10:00:00"}], source="gmail", rules=off)
    with db.tx() as con:
        con.execute("INSERT INTO org_facts (fact, mode) VALUES ('live fact', 'live'), ('demo fact', 'demo')")
    archive = fixtures.make_archive(tmp_path / "again.tar.gz", pairs=30, seed=3)
    ingest.ingest(db, ingest.read_file(archive.name, archive), archive.name, rules=off)
    assert db.value("SELECT count(*) FROM emails WHERE source = 'gmail'") == 1
    assert db.value("SELECT count(*) FROM emails_filtered WHERE mode = 'live'") == 1
    assert db.value("SELECT count(*) FROM replies r JOIN emails e ON e.id = r.email_id WHERE e.source = 'gmail'") == 1
    assert [r[0] for r in db.all("SELECT fact FROM org_facts")] == ["live fact"]
    assert db.value("SELECT count(*) FROM emails WHERE source = 'upload'") == 30 + 0   # only the new demo set
