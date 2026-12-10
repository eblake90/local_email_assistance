"""The app itself, started the way a person starts it: one test email from arrival to a saved draft, over HTTP."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from backend import sandbox
from stub_llm import StubLLM

pytestmark = pytest.mark.skipif(sandbox.level()["state"] != "ok",
                                reason="no working sandbox on this machine: " + sandbox.level()["detail"])
APP = Path(__file__).resolve().parent.parent


def call(base: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    with urllib.request.urlopen(urllib.request.Request(base + path, data=data), timeout=120) as r:
        return json.loads(r.read())


def multipart(base: str, path: str, body: dict, files: list[tuple[str, str, bytes]]) -> tuple[int, dict]:
    """POSTs a `json` field and one `files` part per file, the way the Emails tab sends added files."""
    import urllib.error
    edge = "----test-edge-5b1"
    parts = [f'--{edge}\r\nContent-Disposition: form-data; name="json"\r\nContent-Type: application/json\r\n\r\n'
             .encode() + json.dumps(body).encode() + b"\r\n"]
    for name, kind, data in files:
        parts.append(f'--{edge}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
                     f"Content-Type: {kind}\r\n\r\n".encode() + data + b"\r\n")
    data = b"".join(parts) + f"--{edge}--\r\n".encode()
    req = urllib.request.Request(base + path, data=data,
                                 headers={"Content-Type": f"multipart/form-data; boundary={edge}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def load_demo(base: str, tmp_path: Path) -> dict:
    """Imports a small archive laid out like the Enron one: the demo's 10% held back becomes the test emails."""
    import fixtures
    archive = fixtures.make_archive(tmp_path / "enron_mail_test.tar.gz")
    req = urllib.request.Request(base + "/api/upload", data=archive.read_bytes(),
                                 headers={"X-File-Name": archive.name, "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read())


def wait_for(get, seconds: float = 120):
    end = time.time() + seconds
    while time.time() < end:
        try:
            found = get()
        except OSError:
            found = None
        if found:
            return found
        time.sleep(0.3)
    raise AssertionError("timed out")


def test_one_email_from_arrival_to_saved_draft(tmp_path):
    stub = StubLLM()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, XDG_DATA_HOME=str(tmp_path), APPDATA=str(tmp_path), EMAIL_ASSISTANT_PORT=str(port),
               EMAIL_ASSISTANT_NO_BROWSER="1")
    app = subprocess.Popen([sys.executable, str(APP / "app.py")], env=env, cwd=APP)
    base = f"http://127.0.0.1:{port}"
    try:
        state = wait_for(lambda: call(base, "/api/state"))
        assert "LangGraph" in state["agent"]
        assert state["restart_needed"] == "" and call(base, "/api/version") == {"restart_needed": ""}
        assert state["setup"]["gmail"]["mode"] == state["setup"]["calendar"]["mode"] == "demo"
        call(base, "/api/setup/llm", {"api_key": "sk-test-key-123", "model": "stub-model", "base_url": stub.url})
        checks = {c: call(base, f"/api/test/{c}", {})["results"][0] for c in ("sandbox", "gmail", "database")}
        assert all(r["state"] == "ok" for r in checks.values()), checks

        import urllib.error
        with pytest.raises(urllib.error.HTTPError) as no_demo:   # no made-up samples: the demo is the Enron import
            call(base, "/api/test-emails/send", {"count": 1})
        assert no_demo.value.code == 409 and json.loads(no_demo.value.read())["needs_import"] is True
        load_demo(base, tmp_path)
        call(base, "/api/test-emails/send", {"count": 1})
        email = wait_for(lambda: next((e for e in call(base, "/api/state")["emails"] if e["status"] == "awaiting"), None))
        assert email["draft"] and email["result"]["trace_id"] and email["mode"] == "demo"
        assert email["result"]["draft"]["to"] and isinstance(email["result"]["cc_suggestions"], list)
        assert email["result"]["attachment_expected"]["needed"] is False
        # Rewrite with a note: agent 2 writes draft 2 in the background; the card keeps every version
        assert multipart(base, f"/api/emails/{email['id']}/rewrite", {"note": " "}, [])[0] == 400
        assert call(base, f"/api/emails/{email['id']}/rewrite", {"note": "Shorter, please."})["ok"]
        email = wait_for(lambda: next((e for e in call(base, "/api/state")["emails"]
                                       if e["status"] == "awaiting" and len(e.get("drafts") or []) == 2), None))
        assert email["drafts"][1]["n"] == 2 and email["drafts"][1]["note"] == "Shorter, please."
        assert email["rewrites_left"] == 2 and email["result"]["rewritten"]["version"] == 2
        # too big for Gmail: refused with a plain message, nothing decided
        too_big = multipart(base, f"/api/emails/{email['id']}/approve", {"draft": email["draft"]},
                            [("big.bin", "application/octet-stream", b"0" * (25 * 1024 * 1024 + 10))])
        assert too_big[0] == 400 and "25 MB" in too_big[1]["error"]
        status, _ = multipart(base, f"/api/emails/{email['id']}/approve",
                              {"draft": email["draft"], "cc": ["ann.team@example.com"], "subject": "Edited subject"},
                              [("notes.txt", "text/plain", b"PRIVATE-NOTES-91c2")])
        assert status == 200
        state = call(base, "/api/state")
        assert state["emails"][0]["status"] == "sent" and state["batch"]["tokens"] > 0
        assert state["emails"][0]["reply"] == {"to": email["result"]["draft"]["to"], "cc": ["ann.team@example.com"],
                                               "subject": "Edited subject"}
        assert state["emails"][0]["attachments"] == [{"name": "notes.txt", "type": "text/plain", "size": 18}]

        # one log: the Agent monitoring tab reads everything from trace.jsonl
        records = call(base, "/api/trace")["records"]
        assert {"step", "llm", "mcp", "run"} <= {r["kind"] for r in records}
        assert any(r["name"].endswith("create_draft") and r["ok"] for r in records)
        folder = tmp_path / "email-assistant"
        assert (folder / "trace.jsonl").exists() and not list(folder.glob("usage*")) and not list(folder.glob("broker*"))
        assert "Maria" not in (folder / "trace.jsonl").read_text("utf-8")     # names never reach the log

        # Database tab: read only, and LangGraph's saved state is shown as plain values
        saved = call(base, "/api/db/rows?db=raw.sqlite&table=checkpoints&limit=1")
        cells = dict(zip([c["name"] for c in saved["columns"]], saved["rows"][0]))
        assert saved["total"] > 0 and cells["checkpoint"]["kind"] == "json" and "channel_values" in cells["checkpoint"]["full"]
    finally:
        app.terminate()
        app.wait(timeout=20)
        stub.close()


def test_emails_stay_listed_after_a_restart_and_a_waiting_draft_can_still_be_approved(tmp_path):
    """The Emails tab list is kept in raw.sqlite (table inbox). Nothing clears it except Full reset."""
    import urllib.error
    stub = StubLLM()

    def start():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = dict(os.environ, XDG_DATA_HOME=str(tmp_path), APPDATA=str(tmp_path), EMAIL_ASSISTANT_PORT=str(port),
                   EMAIL_ASSISTANT_NO_BROWSER="1")
        return subprocess.Popen([sys.executable, str(APP / "app.py")], env=env, cwd=APP), f"http://127.0.0.1:{port}"

    app, base = start()
    try:
        wait_for(lambda: call(base, "/api/state"))
        call(base, "/api/setup/llm", {"api_key": "sk-test-key-123", "model": "stub-model", "base_url": stub.url})
        load_demo(base, tmp_path)
        call(base, "/api/test-emails/send", {"count": 1})
        email = wait_for(lambda: next((e for e in call(base, "/api/state")["emails"] if e["status"] == "awaiting"), None))
        with pytest.raises(urllib.error.HTTPError):          # there is no Clear button any more
            call(base, "/api/clear", {})
        assert call(base, "/api/db/rows?db=raw.sqlite&table=inbox&limit=10")["total"] == 1   # shown in the Database tab

        def saved_card():
            import sqlite3
            con = sqlite3.connect(f"{(tmp_path / 'email-assistant' / 'raw.sqlite').as_uri()}?mode=ro", uri=True)
            try:
                row = con.execute("SELECT card, email_id FROM inbox WHERE id = ?", (email["id"],)).fetchone()
            finally:
                con.close()
            card = json.loads(row[0]) if row else {}
            return (card, row[1]) if card.get("status") == "awaiting" else None
        card, email_id = wait_for(saved_card)
        assert email_id and "body" not in card          # the raw text is kept once, in the emails table
    finally:
        app.terminate()
        app.wait(timeout=20)

    app, base = start()
    try:
        state = wait_for(lambda: call(base, "/api/state"))
        back = next(e for e in state["emails"] if e["id"] == email["id"])
        assert back["status"] == "awaiting" and back["draft"] == email["draft"] and back["body"] == email["body"]
        assert back["mode"] == "demo"
        call(base, "/api/setup/llm", {"api_key": "sk-test-key-123", "model": "stub-model", "base_url": stub.url})
        assert call(base, f"/api/emails/{email['id']}/approve", {"draft": email["draft"]})["ok"]
        assert call(base, "/api/state")["emails"][0]["status"] == "sent"
    finally:
        app.terminate()
        app.wait(timeout=20)
        stub.close()
