"""Brief items 3 to 7: the whole flow, with the agent in its real sandbox and a stand-in LLM provider."""
import concurrent.futures
import json

import pytest

from backend import config, sandbox, schemas, trace
from backend.agent import Agent
from stub_llm import StubLLM

pytestmark = pytest.mark.skipif(sandbox.level()["state"] != "ok",
                                reason="no working sandbox on this machine: " + sandbox.level()["detail"])


@pytest.fixture()
def stub():
    s = StubLLM()
    yield s
    s.close()


@pytest.fixture()
def agent(loaded, data_folder):
    a = Agent(data_folder)
    yield a
    a.close()


def run_one(agent, stub, index=0, hide=True, steps=None):
    """Runs a held-back email (filtered once, at import, with hiding on). hide=False: the same email arrives as a
    brand-new one while the switch is off, so it is stored and filtered with the switch off."""
    email = agent.held_back()[index]
    setup = stub.setup(hide)
    if not hide:
        email = {k: v for k, v in email.items() if k not in ("id", "db_id")}
        email["subject"] += " (sent again)"
    result = agent.process(dict(email, id="app-id-1"), (steps.append if steps is not None else lambda _t: None), setup)
    return email, setup, result


def test_run_gives_a_valid_result_and_waits_for_approval(agent, stub, loaded):
    db, _ = loaded
    steps = []
    email, _, result = run_one(agent, stub, steps=steps)
    assert schemas.problems(result, schemas.RESULT) == []
    assert result["status"] == "awaiting" and result["draft"]["to"] == email["from_addr"]
    assert result["sandbox"] in ("bubblewrap", "AppContainer + Job Object")
    assert len(result["similar"]) == config.TOP_K and all(s["author"] == "human" for s in result["similar"])
    assert [u["agent"] for u in result["usage"]["agents"]] == ["identify", "write"]
    assert any("similar past conversation" in s for s in steps) and any(s.startswith("Agent 1:") for s in steps)
    # the draft is stored, nothing was saved to Gmail yet, and the flow's state is checkpointed in SQLite
    assert db.value("SELECT status FROM runs WHERE thread_key = ?", (result["trace_id"],)) == "awaiting"
    assert db.value("SELECT count(*) FROM drafts") == 1 and db.value("SELECT count(*) FROM approvals") == 0
    assert db.value("SELECT count(*) FROM checkpoints WHERE thread_id = ?", (result["trace_id"],)) >= 8
    assert not any(c["tool"] == "create_draft" for c in result["broker"])
    assert all(c["allowed"] for c in result["broker"])


def test_personal_details_never_reach_the_provider_when_hiding_is_on(agent, stub):
    email, _, result = run_one(agent, stub)
    first, last = email["from_name"].split()[0], email["from_name"].split()[-1]
    sent = stub.sent_text()
    assert email["from_addr"] not in sent and last not in sent and "<PERSON_1>" in sent
    assert "Whitfield" not in sent                                   # the mailbox owner's name in past replies
    assert result["redaction"]["on"] and result["redaction"]["items"] >= 2
    assert result["draft"]["body"].startswith(f"Hi {first}") or result["draft"]["body"].startswith(f"Hi {email['from_name']}")
    assert stub.requests[0]["auth"] == "Bearer sk-test-key-123"      # the key is added outside the sandbox
    assert all(r["body"]["store"] is False for r in stub.requests)   # provider storage switched off


def test_hiding_off_is_reported(agent, stub):
    email, _, result = run_one(agent, stub, hide=False)
    assert email["from_addr"] in stub.sent_text()
    assert result["redaction"] == {"on": False, "why": "the switch was off when it was stored", "items": 0,
                                   "kinds": [], "leaks": 0} and result["warnings"]


def test_the_email_is_filtered_once_and_fetch_reads_the_stored_copy(agent, stub, loaded):
    db, _ = loaded
    email, _, result = run_one(agent, stub)
    eid = email["db_id"]
    # the filtered copy and its key were made at import; the run read that copy through the Database MCP
    stored = db.one("SELECT from_name, from_addr, body, redaction_on FROM emails_filtered WHERE email_id = ?", (eid,))
    assert stored["from_name"] == "<PERSON_1>" and stored["from_addr"] == "<EMAIL_ADDRESS_1>" and stored["redaction_on"]
    key = dict(db.all("SELECT placeholder, value FROM marker_keys WHERE email_id = ?", (eid,)))
    assert key["<PERSON_1>"] == email["from_name"] and key["<EMAIL_ADDRESS_1>"] == email["from_addr"]
    fetch = [c for c in result["broker"] if c["agent"] == "fetch_email"]
    assert [(c["target"], c["tool"]) for c in fetch] == [("Database MCP", "get_email")]
    assert not any(c["target"] == "Gmail MCP" for c in result["broker"])      # Gmail only saves approved drafts
    # the real name came back from the stored key, not from a second filter
    assert email["from_name"].split()[0] in result["draft"]["body"] and "<PERSON_1>" not in result["draft"]["body"]
    assert result["redaction"]["leaks"] == 0


def test_switch_changes_only_affect_emails_stored_afterwards(agent, stub, loaded):
    db, _ = loaded
    email = agent.held_back()[0]                     # stored with hiding on at import
    agent.process(dict(email), lambda _t: None, stub.setup(False))
    assert email["from_addr"] not in stub.sent_text()                # still the filtered copy made at import
    assert db.value("SELECT redaction_on FROM emails_filtered WHERE email_id = ?", (email["db_id"],)) == 1


def test_approval_saves_a_gmail_draft_and_updates_memory(agent, stub, loaded):
    db, _ = loaded
    email, setup, result = run_one(agent, stub)
    edited = result["draft"]["body"].replace("Regards", "Thanks") + ",\nDana"
    out = agent.decide(result["trace_id"], "approve", edited, setup)
    assert out["status"] == "saved" and out["decision"] == "edited" and out["author"] == "agent_edited"
    assert out["saved"]["saved"] and any(c["tool"] == "create_draft" and c["allowed"] for c in out["broker"])
    reply = db.one("SELECT body, author, approval_id FROM replies WHERE email_id = ?", (email["db_id"],))
    assert reply["author"] == "agent_edited" and reply["approval_id"] == out["approval_id"]
    assert db.value("SELECT split FROM emails WHERE id = ?", (email["db_id"],)) == "knowledge"
    assert db.value("SELECT value FROM preferences WHERE key = 'sign_off'") == "Sign off with “Thanks”."
    assert any("sign off" in line for line in out["learnt"])
    with pytest.raises(Exception):                                   # a decided draft cannot be decided again
        agent.decide(result["trace_id"], "approve", edited, setup)
    # the next run for the same sender is handed what was learnt
    stub.requests.clear()
    _, _, again = run_one(agent, stub, index=1)
    assert again["memory_used"]["preferences"] >= 1 and "Sign off with" in stub.sent_text()


def test_the_app_learns_per_sender_by_contact_number_never_by_name(agent, stub, loaded):
    db, _ = loaded
    email, setup, result = run_one(agent, stub)
    edited = result["draft"]["body"].replace("Hi ", "Hello ", 1)
    agent.decide(result["trace_id"], "approve", edited, setup,
                 remember={"about": "sender", "text": "Prefers short replies with a clear next step."})
    contact = db.value("SELECT from_contact_id FROM emails WHERE id = ?", (email["db_id"],))
    assert db.value("SELECT value FROM preferences WHERE key = 'greeting' AND contact_id = ?", (contact,)) \
        == "Start replies with “Hello” and their first name."
    assert db.value("SELECT count(*) FROM contact_notes WHERE contact_id = ?", (contact,)) == 1
    # a second, new email from the same sender gets the note and the greeting through get_memory
    stub.requests.clear()
    again = agent.process({"from_name": email["from_name"], "from_addr": email["from_addr"], "to": "me",
                           "subject": "Another question", "body": "Hi, one more thing about the order."},
                          lambda _t: None, setup)
    assert again["memory_used"]["sender_preferences"] == 1 and again["memory_used"]["contact_notes"] == 1
    sent = stub.sent_text()
    assert "Prefers short replies" in sent and "Start replies with “Hello”" in sent
    assert email["from_addr"] not in sent and email["from_name"].split()[-1] not in sent   # never the name
    # a different sender only gets the general fallback, not this sender's note
    stub.requests.clear()
    other = next(e for e in agent.held_back() if e["from_addr"] != email["from_addr"])
    agent.process(dict(other), lambda _t: None, setup)
    assert "Prefers short replies" not in stub.sent_text()
    # learnt in the Enron demo, so kept as demo memory: the same sender writing from the real Gmail starts fresh
    assert {r[0] for r in db.all("SELECT mode FROM preferences UNION SELECT mode FROM contact_notes")} == {"demo"}
    stub.requests.clear()
    from backend import ingest
    live_id = ingest.add_incoming(db, {"from_name": email["from_name"], "from_addr": email["from_addr"], "to": "me",
                                       "subject": "From Gmail", "body": "Hi, a question from my real mailbox."},
                                  source="gmail")
    ingest.embed_new(db, live_id)
    live = agent.process({"id": "live-1", "db_id": live_id}, lambda _t: None, setup)
    assert live["memory_used"]["sender_preferences"] == 0 and live["memory_used"]["contact_notes"] == 0
    assert "Prefers short replies" not in stub.sent_text()


def test_approve_and_send_records_everything_and_the_app_sends(agent, stub, loaded):
    db, _ = loaded
    email, setup, result = run_one(agent, stub)
    out = agent.decide(result["trace_id"], "approve", result["draft"]["body"], setup, send=True)
    assert out["sent"]["sent"] and out["sent"]["mode"] == "demo" and out["sent"]["message_id"].startswith("demo-sent-")
    row = db.one("SELECT sent_at, sent_message_id FROM approvals WHERE id = ?", (out["approval_id"],))
    assert row["sent_at"] and row["sent_message_id"] == out["sent"]["message_id"]
    saved = {(r["db"], r["table"]) for r in out["audit"]}
    assert {("raw.sqlite", "drafts"), ("raw.sqlite", "approvals"), ("raw.sqlite", "replies"),
            ("filtered.sqlite", "replies_filtered"), ("filtered.sqlite", "emails_filtered"),
            ("filtered.sqlite", "embeddings")} <= saved
    for r in out["audit"]:                                # each audit entry points at a real row
        table = r["table"] if r["db"] == "raw.sqlite" else "filtered." + r["table"]
        assert db.value(f"SELECT count(*) FROM {table} WHERE {r['key']} = ?", (r["id"],)) >= 1
    # the send was made by the app, not by the sandbox: it is not among the calls the sandbox asked for
    assert not any(c["tool"] == "send_draft" for c in out["broker"])
    kinds = {(x["kind"], x.get("by", "")) for x in trace.read(agent.folder, result["trace_id"])}
    assert ("send", "app") in kinds and ("audit", "") in kinds


def test_approve_without_send_only_saves_a_draft(agent, stub, loaded):
    db, _ = loaded
    _, setup, result = run_one(agent, stub)
    out = agent.decide(result["trace_id"], "approve", result["draft"]["body"], setup)
    assert out["sent"] is None and out["saved"]["saved"]
    assert db.value("SELECT sent_at FROM approvals WHERE id = ?", (out["approval_id"],)) is None


def test_unedited_agent_replies_are_marked_and_not_used_as_examples(agent, stub, loaded):
    db, _ = loaded
    email, setup, result = run_one(agent, stub)
    out = agent.decide(result["trace_id"], "approve", result["draft"]["body"], setup)
    assert out["decision"] == "approved" and out["author"] == "agent"
    assert db.value("SELECT author FROM replies WHERE email_id = ?", (email["db_id"],)) == "agent"
    _, _, again = run_one(agent, stub)                               # the same email arrives again
    assert email["db_id"] not in [s["email_id"] for s in again["similar"]]


def test_rejection_saves_nothing_but_keeps_the_lesson(agent, stub, loaded):
    db, _ = loaded
    email, setup, result = run_one(agent, stub)
    out = agent.decide(result["trace_id"], "reject", None, setup, reason="Too formal for this client")
    assert out["status"] == "rejected" and not any(c["tool"] == "create_draft" for c in out["broker"])
    assert db.value("SELECT count(*) FROM replies WHERE email_id = ?", (email["db_id"],)) == 0
    assert "Too formal" in db.value("SELECT value FROM preferences WHERE key = 'avoid'")


def test_fyi_mail_is_filed_without_a_draft(agent, stub):
    stub.identify = dict(stub.identify, label="Updates (FYI)", needs_reply=False)
    _, _, result = run_one(agent, stub)
    assert result["draft"] is None and result["status"] == "filed" and result["label"] == "Updates (FYI)"
    assert [u["agent"] for u in result["usage"]["agents"]] == ["identify"]      # agent 2 was never called


def test_agent_two_can_ask_for_the_calendar_tool(agent, stub):
    stub.use_tool = True
    _, _, result = run_one(agent, stub)
    assert result["tool_used"] == "suggest_follow_up" and result["follow_up"]["when"]
    tools = [c["tool"] for c in result["broker"] if c["kind"] == "mcp"]
    assert "find_free_slots" in tools and "propose_event" in tools


def test_draft_with_a_new_link_or_address_is_flagged(agent, stub):
    stub.body = "Hi,\n\nPlease pay at http://evil.example/pay and write to boss@other.example.\n\nRegards"
    _, _, result = run_one(agent, stub)
    assert result["checks"]["ok"] is False and result["checks"]["tries"] == 2    # one rewrite was asked for
    assert any("link" in p for p in result["checks"]["problems"])
    assert any("address" in p for p in result["checks"]["problems"])


def test_rate_limit_is_retried(agent, stub):
    stub.fail_next = [429, 429]
    _, _, result = run_one(agent, stub)
    assert result["status"] == "awaiting"
    assert sum(x.get("retries", 0) for x in trace.read(agent.folder, result["trace_id"])) == 2


def test_ten_emails_at_once(agent, stub, loaded):
    db, _ = loaded
    emails = (agent.held_back() * 2)[:10]
    setup = stub.setup()
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda e: agent.process(dict(e), lambda _t: None, setup), emails))
    assert len({r["trace_id"] for r in results}) == 10 and all(r["status"] == "awaiting" for r in results)
    assert db.value("SELECT count(*) FROM runs WHERE status = 'awaiting'") == 10
    stats = agent.monitoring()
    assert stats["runs"] == 10 and stats["errors"] == 0 and stats["p95_seconds"] >= stats["avg_seconds"] > 0


def test_trace_has_every_step_and_no_personal_data(agent, stub):
    email, _, result = run_one(agent, stub)
    lines = trace.read(agent.folder, result["trace_id"])
    names = [x["name"] for x in lines if x["kind"] == "step"]
    assert names == ["fetch_email", "load_history", "retrieve", "load_memory", "identify", "check_calendar", "write",
                     "check"]
    text = json.dumps(lines)
    assert email["from_addr"] not in text and email["subject"] not in text and email["from_name"] not in text


def test_attachments_are_named_but_never_opened(agent, stub):
    files = [{"name": "notes.txt", "type": "text/plain", "size": 40, "text": "The venue holds 80 people."}]
    email = {"from_name": "Dana Whitfield", "from_addr": "dana.whitfield@example.com", "to": "me",
             "subject": "Venue for the offsite", "body": "Hi, the venue details are attached. Does it work for us?",
             "attachments_json": json.dumps(files)}
    result = agent.process(dict(email, id="app-id-att"), lambda _t: None, stub.setup(True))
    assert schemas.problems(result, schemas.RESULT) == []
    assert [c["tool"] for c in result["broker"] if c["agent"] == "fetch_email"] == ["get_email"]
    sent = stub.sent_text()
    assert "notes.txt" in sent and "The venue holds 80 people." not in sent


def test_the_person_can_change_to_cc_and_subject_and_the_draft_follows(agent, stub, loaded):
    db, _ = loaded
    email, setup, result = run_one(agent, stub)
    assert isinstance(result["draft"]["cc"], list) and isinstance(result["cc_suggestions"], list)
    out = agent.decide(result["trace_id"], "approve", result["draft"]["body"], setup, send=True,
                       to=email["from_addr"], cc=["ann.team@example.com"], subject="Budget, final answer")
    assert out["final"]["cc"] == ["ann.team@example.com"] and out["final"]["subject"] == "Budget, final answer"
    row = db.one("SELECT final_to, final_cc, final_subject FROM approvals WHERE id = ?", (out["approval_id"],))
    assert (row["final_to"], json.loads(row["final_cc"]), row["final_subject"]) == (
        email["from_addr"], ["ann.team@example.com"], "Budget, final answer")
    saved = next(c for c in out["broker"] if c["tool"] == "create_draft")
    assert saved["allowed"] and out["saved"]["saved"] and out["sent"]["sent"]   # the sandbox never sees addresses


def test_a_wrong_address_is_refused_before_anything_is_saved(agent, stub, loaded):
    db, _ = loaded
    _, setup, result = run_one(agent, stub)
    with pytest.raises(Exception, match="not an email address"):
        agent.decide(result["trace_id"], "approve", result["draft"]["body"], setup, cc=["not-an-address"])
    assert db.value("SELECT count(*) FROM approvals") == 0
    assert db.value("SELECT status FROM runs WHERE thread_key = ?", (result["trace_id"],)) == "awaiting"


def test_a_newer_email_in_the_thread_replaces_the_waiting_draft(agent, stub, loaded):
    db, _ = loaded
    email, setup, first = run_one(agent, stub)
    thread = db.value("SELECT thread_id FROM emails WHERE id = ?", (email["db_id"],))
    newer = {"from_name": email["from_name"], "from_addr": email["from_addr"], "to": email["to"],
             "subject": "Re: " + email["subject"], "body": "One more thing: can we also add the March numbers?",
             "thread_id": thread, "received": "2099-01-01T09:00:00"}
    second = agent.process(dict(newer, id="app-id-2"), lambda _t: None, setup)
    assert second["superseded"] == [email["db_id"]] and second["status"] == "awaiting"
    assert db.value("SELECT status FROM runs WHERE thread_key = ?", (first["trace_id"],)) == "superseded"
    with pytest.raises(Exception, match="newer email"):
        agent.decide(first["trace_id"], "approve", first["draft"]["body"], setup)
    # the older email is not lost: the new run read it as the conversation's history
    assert any(c["tool"] == "get_thread_history" and c["allowed"] for c in second["broker"])


def test_after_an_approved_reply_the_next_email_from_the_same_person_is_a_new_run(agent, stub, loaded):
    email, setup, first = run_one(agent, stub)
    agent.decide(first["trace_id"], "approve", first["draft"]["body"], setup)
    later = {"from_name": email["from_name"], "from_addr": email["from_addr"], "to": email["to"],
             "subject": "A new question", "body": "Different topic: when is the offsite?",
             "received": "2099-02-01T09:00:00"}
    second = agent.process(dict(later, id="app-id-3"), lambda _t: None, setup)
    assert second["status"] == "awaiting" and second["superseded"] == []
    assert second["draft"]["to"] == email["from_addr"]


def test_an_added_file_goes_to_the_draft_and_is_never_stored(agent, stub, loaded):
    import base64
    db, _ = loaded
    stub.attachment = {"needed": True, "what": "the signed contract"}
    _, setup, result = run_one(agent, stub)
    expected = result["attachment_expected"]
    assert expected["needed"] and expected["what"] == "the signed contract" and "Agent 2" in expected["why"]
    secret = b"PRIVATE-FILE-CONTENT-7f3a9c" * 50
    out = agent.decide(result["trace_id"], "approve", result["draft"]["body"], setup, send=True,
                       files=[{"name": "contract.pdf", "type": "application/pdf", "data": secret}])
    assert out["attachments"] == [{"name": "contract.pdf", "type": "application/pdf", "size": len(secret)}]
    assert out["saved"]["saved"] and out["sent"]["sent"]
    # the content is nowhere in the data folder: not in either database, the trace or the saved LangGraph state
    agent.close()
    needles = (b"PRIVATE-FILE-CONTENT-7f3a9c", base64.b64encode(secret)[:40])
    for path in agent.folder.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert not any(n in data for n in needles), f"file content found in {path.name}"


def test_files_over_the_gmail_limit_are_refused_before_anything_is_saved(agent, stub, loaded):
    db, _ = loaded
    _, setup, result = run_one(agent, stub)
    with pytest.raises(Exception, match="25 MB"):
        agent.decide(result["trace_id"], "approve", result["draft"]["body"], setup,
                     files=[{"name": "big.zip", "type": "application/zip", "data": b"0" * (25 * 1024 * 1024 + 1)}])
    assert db.value("SELECT count(*) FROM approvals") == 0
    assert db.value("SELECT status FROM runs WHERE thread_key = ?", (result["trace_id"],)) == "awaiting"


def test_agent_two_is_shown_the_sender_s_first_name_marker_and_told_to_greet_with_it(agent, stub, loaded):
    run_one(agent, stub)
    write = [r for r in stub.requests if "step 2 of an email assistant" in json.dumps(r.get("body", {}))][-1]
    prompt = json.dumps(write["body"]["messages"], ensure_ascii=False)
    assert "(first name: <PERSON_" in prompt and "never the full name" in prompt
