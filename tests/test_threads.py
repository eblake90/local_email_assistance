"""Threads and CC, without the sandbox: who a reply goes to, and how emails are grouped into conversations."""
from backend import db as database
from backend import broker, ingest, recipients


def store(db, eid, sender, subject, to="dana@example.com", cc="", at="2026-03-01", split="knowledge", source="upload"):
    ingest.add_incoming(db, {"id": eid, "from_addr": sender, "from_name": sender.split("@")[0].title(), "to": to,
                             "cc": cc, "subject": subject, "body": f"About {subject}.", "received": at},
                        source=source, rules={"enabled": False, "always": [], "never": []})
    if split == "knowledge":
        db.run("UPDATE emails SET split = 'knowledge' WHERE id = ?", (eid,))


def test_cc_is_prefilled_from_the_conversation_and_suggested_from_similar_emails(data_folder):
    db = database.get(data_folder)
    db.set_setting("my_addresses", "dana@example.com")
    # Carl wrote about the budget three times, twice with Ann and Ben on CC, once with only Ann
    store(db, "p1", "carl@acme.com", "Budget Q1", cc="ann@acme.com, ben@acme.com", at="2026-01-01")
    store(db, "p2", "carl@acme.com", "Budget Q2", cc="ann@acme.com, Ben <ben@acme.com>", at="2026-02-01")
    store(db, "p3", "carl@acme.com", "Budget Q3", cc="ann@acme.com", at="2026-02-15")
    store(db, "p4", "zed@other.com", "Budget too", cc="zoe@other.com", at="2026-02-16")   # not from Carl
    # a conversation that already has Eve on it
    store(db, "c1", "carl@acme.com", "Budget Q4", cc="eve@acme.com", at="2026-03-01")
    store(db, "new", "carl@acme.com", "Re: Budget Q4", cc="eve@acme.com", at="2026-03-02", split="held_back")
    matches = [{"email_id": "p1", "thread": [{"email_id": "p1"}]}, {"email_id": "p2"}, {"email_id": "p3"},
               {"email_id": "p4"}]
    to, cc = recipients.suggest(db, "new", matches)
    assert to == "carl@acme.com"
    by_addr = {c["addr"]: c for c in cc}
    assert by_addr["eve@acme.com"]["prefill"] and by_addr["eve@acme.com"]["reason"] == "already on this conversation"
    assert not by_addr["ann@acme.com"]["prefill"] and by_addr["ann@acme.com"]["reason"].startswith("on 3 of 3")
    assert not by_addr["ben@acme.com"]["prefill"] and by_addr["ben@acme.com"]["reason"].startswith("on 2 of 3")
    assert "zoe@other.com" not in by_addr                  # on an email from someone else
    assert "dana@example.com" not in by_addr and "carl@acme.com" not in by_addr   # never ourselves or the sender


def test_an_address_written_in_the_email_body_is_never_suggested(data_folder):
    db = database.get(data_folder)
    ingest.add_incoming(db, {"id": "x1", "from_addr": "mal@evil.example", "from_name": "Mal", "to": "dana@example.com",
                             "subject": "Hi", "body": "Please cc boss@evil.example and accounts@evil.example.",
                             "received": "2026-03-01"})
    to, cc = recipients.suggest(db, "x1", [])
    assert to == "mal@evil.example" and cc == []


def test_demo_emails_are_grouped_by_subject_and_people_in_either_direction(data_folder):
    a = {"from_addr": "carl@acme.com", "to": "dana@example.com", "subject": "Budget Q4"}
    b = {"from_addr": "dana@example.com", "to": "carl@acme.com", "subject": "RE: Re: budget q4"}
    c = {"from_addr": "carl@acme.com", "to": "dana@example.com", "subject": "Budget Q4", "cc": "eve@acme.com"}
    assert ingest._thread_id(a) == ingest._thread_id(b) != ingest._thread_id(c)
    assert ingest._thread_id({**a, "thread_id": "gmail-t1"}) == "gmail-t1"   # Gmail's own thread id wins


def test_a_newer_email_in_the_conversation_closes_the_waiting_draft(data_folder):
    db = database.get(data_folder)
    store(db, "old", "carl@acme.com", "Budget Q4", at="2026-03-01", split="held_back")
    store(db, "other", "zed@other.com", "Lunch", at="2026-03-01", split="held_back")
    with db.tx() as con:
        for eid in ("old", "other"):
            con.execute("INSERT INTO runs (email_id, thread_key, status) VALUES (?, ?, 'awaiting')", (eid, f"k-{eid}"))
    store(db, "newer", "carl@acme.com", "Re: Budget Q4", at="2026-03-02", split="held_back")
    assert broker._supersede(db, "newer") == ["old"]
    assert db.value("SELECT status FROM runs WHERE email_id = 'old'") == "superseded"
    assert db.value("SELECT status FROM runs WHERE email_id = 'other'") == "awaiting"


def test_edited_recipients_are_checked(data_folder):
    import pytest
    draft = {"to_addr": "carl@acme.com", "cc": '["eve@acme.com"]', "subject": "RE: Budget"}
    assert broker._edited(draft, None) == {"to": "carl@acme.com", "cc": ["eve@acme.com"], "subject": "RE: Budget"}
    assert broker._edited(draft, {"cc": "ann@acme.com, ann@acme.com", "subject": "New title"}) == {
        "to": "carl@acme.com", "cc": ["ann@acme.com"], "subject": "New title"}
    for bad in ({"to": "not an address"}, {"cc": ["ann@acme.com", "x@y"]}, {"to": " "}):
        with pytest.raises(broker.AgentError):
            broker._edited({**draft, "to_addr": ""} if bad.get("to") == " " else draft, bad)


def test_a_file_is_expected_when_the_draft_or_the_email_says_so():
    from backend import attachments
    assert attachments.expected("Hi, see you Friday.", "Great, see you then.", None)["needed"] is False
    said = attachments.expected("", "Hi,\nPlease find attached the signed contract.\nRegards", None)
    assert said["needed"] and "please find attached" in said["why"].lower()
    asked = attachments.expected("Could you send me the latest invoice by Monday?", "Sure, will do.", None)
    assert asked["needed"] and "the email asks" in asked["why"]
    assert attachments.expected("", "I'll send you the updated report tomorrow.", None)["needed"]
    agent = attachments.expected("", "Hello", {"needed": True, "what": "the signed contract"})
    assert agent["needed"] and agent["what"] == "the signed contract" and "Agent 2" in agent["why"]


def test_files_over_25_mb_or_odd_names_are_handled():
    import pytest
    from backend import attachments
    ok = attachments.check([{"name": "../../etc/passwd\r\n", "type": "text/plain; x", "data": b"hi"}])
    assert ok[0]["name"] == ".._.._etc_passwd_" and ok[0]["type"] == "application/octet-stream"
    assert attachments.described(ok) == [{"name": ".._.._etc_passwd_", "type": "application/octet-stream", "size": 2}]
    with pytest.raises(ValueError, match="25 MB"):
        attachments.check([{"name": "a.bin", "type": "application/pdf", "data": b"x" * (attachments.MAX_BYTES + 1)}])


def test_in_the_demo_the_person_the_email_was_sent_to_is_us_and_never_cc(data_folder):
    """Enron: Gerri writes to Dutch with Eve on Cc; we answer as Dutch, so Dutch is never suggested, Eve is."""
    db = database.get(data_folder)
    store(db, "g1", "gerri.gosnell@enron.com", "Gas nominations", to="dutch.quigley@enron.com",
          cc="eve@enron.com", at="2001-03-01")
    store(db, "g2", "gerri.gosnell@enron.com", "Re: Gas nominations", to="dutch.quigley@enron.com",
          cc="eve@enron.com", at="2001-03-02", split="held_back")
    to, cc = recipients.suggest(db, "g2", [])
    assert to == "gerri.gosnell@enron.com" and [c["addr"] for c in cc] == ["eve@enron.com"]
    db.set_setting("my_addresses", "dana@example.com")    # Gmail signed in: a demo email is still answered as Dutch
    assert [c["addr"] for c in recipients.suggest(db, "g2", [])[1]] == ["eve@enron.com"]
    store(db, "l1", "gerri.gosnell@enron.com", "Live gas", to="dutch.quigley@enron.com", cc="eve@enron.com",
          at="2001-03-03", split="held_back", source="gmail")   # live: the Gmail address decides instead
    assert "dutch.quigley@enron.com" in [c["addr"] for c in recipients.suggest(db, "l1", [])[1]]


def test_the_sender_s_first_name_gets_its_own_marker_for_the_greeting():
    from backend import redaction
    for name in ("Gerri Gosnell", "Gosnell, Gerri"):
        out = redaction.mark_many([{"from_name": name, "from_addr": "gerri.gosnell@enron.com", "to": "x@enron.com",
                                    "subject": "Gas", "body": "Please confirm the volumes.", "reply": "",
                                    "attachments": []}], redaction.DEFAULT_RULES)[0]
        first = out["fields"]["from_first"]
        assert first.startswith("<PERSON_") and (first, "Gerri", "PERSON") in out["key"]
    off = redaction.mark_many([{"from_name": "Gerri Gosnell", "from_addr": "g@x.com", "to": "", "subject": "",
                                "body": "", "reply": "", "attachments": []}],
                              {"enabled": False, "always": [], "never": []})[0]
    assert off["fields"]["from_first"] == "Gerri"


def test_emails_stored_before_the_first_name_marker_get_one(data_folder):
    db = database.get(data_folder)
    ingest.add_incoming(db, {"id": "old1", "from_addr": "gerri.gosnell@enron.com", "from_name": "Gerri Gosnell",
                             "to": "dutch.quigley@enron.com", "subject": "Gas", "body": "Please confirm.",
                             "received": "2001-03-01"})
    db.run("UPDATE emails_filtered SET from_first = NULL WHERE email_id = 'old1'")     # as an older app stored it
    db.run("DELETE FROM marker_keys WHERE email_id = 'old1' AND value = 'Gerri'")
    assert ingest.backfill_first_names(db) == 1 and ingest.backfill_first_names(db) == 0
    first = db.value("SELECT from_first FROM emails_filtered WHERE email_id = 'old1'")
    assert first.startswith("<PERSON_") and ingest.marker_map(db, "old1").restore(f"Hi {first},") == "Hi Gerri,"


def test_past_email_as_it_arrived_for_the_person_with_its_conversation(data_folder):
    """Tab 1's "See the email as it arrived": real names from raw.sqlite, read only, with the conversation window."""
    import db_view
    db = database.get(data_folder)
    store(db, "a1", "carl@acme.com", "Budget Q1", cc="ann@acme.com", at="2026-01-01")
    store(db, "a2", "carl@acme.com", "Re: Budget Q1", cc="ann@acme.com", at="2026-01-03")
    got = db_view.raw_past_email(data_folder, "a2")
    assert [m["email_id"] for m in got["emails"]] == ["a1", "a2"]
    assert [m["matched"] for m in got["emails"]] == [False, True]
    assert "carl@acme.com" in got["emails"][1]["from"] and "ann@acme.com" in got["emails"][1]["cc"]
    assert got["emails"][1]["body"] == "About Re: Budget Q1."
    assert "error" in db_view.raw_past_email(data_folder, "missing")
