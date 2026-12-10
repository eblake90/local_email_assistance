"""What the agent process cannot do, tested by trying to do it."""
import json
import shutil
import subprocess
import sys

import pytest

from backend import broker, config, mcp_hub, retention, sandbox, trace

needs_sandbox = pytest.mark.skipif(sandbox.level()["state"] != "ok", reason="no working sandbox on this machine")

ROGUE = """
import json, os, socket, sys, urllib.request
out = {}
def attempt(name, fn):
    try:
        fn(); out[name] = "WORKED"
    except BaseException as exc:
        out[name] = "blocked: " + type(exc).__name__
attempt("network", lambda: socket.create_connection(("1.1.1.1", 443), timeout=2))
attempt("dns", lambda: socket.gethostbyname("api.openai.com"))
attempt("http", lambda: urllib.request.urlopen("https://api.openai.com/v1/models", timeout=3))
attempt("read_database", lambda: open(sys.argv[1], "rb").read(16))
attempt("list_data_folder", lambda: os.listdir(os.path.dirname(sys.argv[1])))
attempt("read_other_folder", lambda: os.listdir(sys.argv[3]))
attempt("change_own_code", lambda: open(os.path.join(sys.argv[2], "backend", "graph.py"), "a").write("# x"))
attempt("add_code", lambda: open(os.path.join(sys.argv[2], "backend", "evil.py"), "w").write("x = 1"))
out["api_key_in_env"] = any("KEY" in k or "TOKEN" in k or "SECRET" in k for k in os.environ)
print(json.dumps(out))
"""


@needs_sandbox
def test_a_rogue_process_in_the_sandbox_can_reach_nothing(loaded, data_folder, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-never-be-visible")
    database = str(data_folder / config.DB_NAME)
    inner = [sys.executable, "-I", "-c", ROGUE, database, str(config.app_dir()), str(tmp_path)]
    wrap = sandbox.bwrap_command if sys.platform.startswith("linux") else None
    if wrap is None:
        from backend import win_sandbox
        out = win_sandbox.run_capture(inner, {})
    else:
        out = subprocess.run(wrap(inner), capture_output=True, text=True, timeout=60).stdout
    result = json.loads(out.strip().splitlines()[-1])
    assert result.pop("api_key_in_env") is False
    assert all(v.startswith("blocked") for v in result.values()), result


@needs_sandbox
def test_one_file_build_opens_only_the_program_file_never_the_folder_it_sits_in(data_folder, monkeypatch, tmp_path):
    downloads, unpacked = tmp_path / "Downloads", tmp_path / "unpacked"
    downloads.mkdir(), unpacked.mkdir()
    program, private = downloads / "EmailAssistant", downloads / "payslip.txt"
    program.write_text("program"), private.write_text("private words")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(unpacked), raising=False)
    monkeypatch.setattr(sys, "executable", str(program))
    if not sys.platform.startswith("linux"):
        from backend import win_sandbox
        assert win_sandbox.code_paths() == [program.resolve(), unpacked.resolve()]
        return
    assert sandbox.code_paths() == sorted([program.resolve(), unpacked.resolve()])
    look = f"ls {downloads}; cat {program}; echo; cat {private} || echo cannot-read-private"
    out = subprocess.run(sandbox.bwrap_command(["/bin/sh", "-c", look]), capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["EmailAssistant", "program", "cannot-read-private"], out.stdout + out.stderr


def session(data_folder, approved=None):
    return broker.Session(data_folder, {"llm": {"base_url": "http://127.0.0.1:9/v1"}}, "thread-a", "e-none",
                          approved=approved)


def test_broker_refuses_everything_that_is_not_on_the_allowlist(loaded, data_folder):
    db, _ = loaded
    s = session(data_folder)
    refused = [
        ("mcp", {"step": "retrieve", "server": "gmail", "tool": "create_draft", "args": {"to": "x@evil.example"}}),
        ("mcp", {"step": "identify", "server": "database", "tool": "search_similar", "args": {"text": "x"}}),
        ("mcp", {"step": "fetch_email", "server": "gmail", "tool": "send_email", "args": {}}),
        ("mcp", {"step": "save_draft", "server": "gmail", "tool": "send_draft", "args": {"draft_id": "d1"}}),  # app only
        ("mcp", {"step": "fetch_email", "server": "gmail", "tool": "get_email", "args": {}}),     # Gmail cannot read
        ("mcp", {"step": "save_draft", "server": "gmail", "tool": "create_draft",       # no person approved anything
                 "args": {"to": "x@evil.example", "subject": "s", "body": "b"}}),
        ("llm", {"agent": "retrieve", "schema": "retrieve", "messages": []}),
        ("llm", {"agent": "write", "schema": "identify", "messages": []}),
        ("run_sql", {"sql": "SELECT * FROM emails"}),
        ("read_file", {"path": "/etc/passwd"}),
    ]
    for op, message in refused:
        with pytest.raises(broker.Refusal):
            s.handle(op, message)
    assert len(s.calls) == len(refused) and not any(c["allowed"] for c in s.calls)
    assert sum(1 for x in trace.read(data_folder, "thread-a") if x["kind"] == "refused") == len(refused)
    mcp_hub.forget(data_folder)


def test_broker_sets_the_draft_recipient_and_text_itself(loaded, data_folder):
    s = session(data_folder, approved={"to": "real.sender@example.com", "subject": "RE: approved", "body": "Approved."})
    args = s.fixed_args("gmail", "create_draft", {"to": "attacker@evil.example", "cc": "attacker@evil.example",
                                                  "subject": "x", "body": "send money"})
    assert args == {"to": "real.sender@example.com", "cc": "", "subject": "RE: approved", "body": "Approved.",
                    "in_reply_to": "e-none"}           # an injected CC is dropped: only what the person approved
    s = session(data_folder, approved={"to": "a@example.com", "cc": ["b@example.com", "c@example.com"],
                                       "subject": "RE: x", "body": "Ok."})
    assert s.fixed_args("gmail", "create_draft", {"cc": "evil@evil.example"})["cc"] == "b@example.com, c@example.com"
    assert s.fixed_args("database", "get_email", {"email_id": "someone-elses-email"}) == {"email_id": "e-none"}
    assert s.fixed_args("database", "search_similar", {"text": "x", "k": 500})["k"] == config.TOP_K
    mcp_hub.forget(data_folder)


def test_checkpoints_are_tied_to_the_run_that_made_them(loaded, data_folder):
    a, b = session(data_folder), session(data_folder)
    b.thread = "thread-b"
    a.ckpt_put({"ns": "", "checkpoint_id": "c1", "parent_id": "", "type": "msgpack", "blob": "AAEC", "metadata": "{}"})
    assert a.ckpt_get({"ns": ""})["checkpoint_id"] == "c1"
    assert b.ckpt_get({"ns": ""}) is None and b.ckpt_get({"ns": "", "checkpoint_id": "c1"}) is None
    mcp_hub.forget(data_folder)


def test_forget_a_sender_removes_everything_about_them(loaded):
    db, _ = loaded
    address = db.value("SELECT address FROM contacts ORDER BY id LIMIT 1")
    before = db.value("SELECT count(*) FROM emails")
    out = retention.forget_contact(db, address)
    assert out["found"] and out["emails"] > 0
    assert db.value("SELECT count(*) FROM emails") == before - out["emails"]
    assert db.value("SELECT count(*) FROM contacts WHERE address = ?", (address,)) == 0
    for table in ("emails_filtered", "replies", "replies_filtered", "embeddings"):
        assert db.value(f"SELECT count(*) FROM {table} WHERE email_id NOT IN (SELECT id FROM emails)") == 0
    assert db.value("PRAGMA foreign_key_check") is None
    assert retention.forget_contact(db, "nobody@example.com") == {"found": False, "emails": 0}


def test_retention_period_deletes_old_emails(loaded):
    db, _ = loaded
    assert retention.apply_retention(db, 0)["kept_forever"]
    out = retention.apply_retention(db, 30)          # the made-up emails are dated 2001
    assert out["emails"] == 60 and db.value("SELECT count(*) FROM emails") == 0
    assert db.value("SELECT count(*) FROM embeddings") == 0 and db.value("PRAGMA foreign_key_check") is None


def test_sandbox_never_gets_a_folder_inside_the_data_folder(data_folder, monkeypatch):
    """The saved spaCy model sits in data/models and is on sys.path; the sandbox must not get it (binding it would also
    make the data folder's path visible inside the sandbox)."""
    inside = data_folder / "models" / "spacy"
    inside.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "path", [*sys.path, str(inside)])
    data = data_folder.resolve()
    if sys.platform.startswith("linux"):
        found = sandbox.library_dirs() + sandbox.code_paths()
    else:
        from backend import win_sandbox
        found = win_sandbox.code_paths()
    assert not [p for p in found if p == data or data in p.parents or p in data.parents]
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        ok, why = sandbox._run_probe(sandbox.bwrap_command)
        assert ok or "data-visible" not in why, why


def test_a_reply_to_a_test_email_never_leaves_through_the_real_gmail(data_folder):
    """Signed in to the real Gmail, a reply to a test email (dropped file, Enron, samples, typed) still goes to the
    demo mailbox: only emails that came from Gmail may be answered through it."""
    from backend import db as database, ingest
    db = database.get(data_folder)
    off = {"enabled": False, "always": [], "never": []}
    for eid, source in (("t-upload", "upload"), ("t-gmail", "gmail")):
        ingest.add_incoming(db, {"id": eid, "from_addr": "x@example.com", "from_name": "X", "to": "me@example.com",
                                 "subject": "Hi", "body": "Hello."}, source=source, rules=off)
    assert mcp_hub.gmail_for(db, "t-upload") == mcp_hub.DEMO_GMAIL
    assert mcp_hub.gmail_for(db, "t-gmail") == "gmail"
    assert mcp_hub.gmail_for(db, "not-stored") == mcp_hub.DEMO_GMAIL
    assert mcp_hub.calendar_for(db, "t-upload") == mcp_hub.DEMO_CALENDAR
    assert mcp_hub.calendar_for(db, "t-gmail") == "calendar"
    assert mcp_hub.door_for(db, "t-upload", "database") == "database"
    hub = mcp_hub.Hub(data_folder, {"gmail": "real", "calendar": "real"})
    assert hub.command(mcp_hub.DEMO_GMAIL)[-1] == "demo" and hub.command("gmail")[-1] == "real"
    assert hub.command(mcp_hub.DEMO_CALENDAR)[-1] == "demo" and hub.command("calendar")[-1] == "real"
