"""Real Gmail without a real mailbox: the one-time import and the live sync (watch, Pub/Sub pull, history.list),
against a stand-in for Google's APIs."""
import base64
import json

import pytest

from backend import db as database
from backend import gmail_live, google_api

TOPIC = "projects/demo-project/topics/gmail-new-mail"
SUB = "projects/demo-project/subscriptions/gmail-new-mail-dana"


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


class FakeGoogle:
    """Gmail + Pub/Sub, just enough for the sync: messages, history ids, notices."""

    def __init__(self):
        self.messages, self.history, self.notices = {}, [], []
        self.current, self.clock_ms = 1000, 1_765_000_000_000
        self.calls, self.acked = [], []
        self.history_gone = False

    def add(self, mid, thread, sender, subject, body, labels=("INBOX",), record=True):
        self.clock_ms += 60_000
        self.messages[mid] = {"id": mid, "threadId": thread, "labelIds": list(labels), "internalDate": str(self.clock_ms),
                              "payload": {"mimeType": "text/plain", "headers": [
                                  {"name": "From", "value": sender}, {"name": "To", "value": "dana@example.com"},
                                  {"name": "Subject", "value": subject}, {"name": "Message-ID", "value": f"<{mid}@x>"}],
                                  "body": {"data": b64(body), "size": len(body)}}}
        if record:
            self.current += 1
            self.history.append((self.current, mid, list(labels)))

    def notice(self):
        data = base64.b64encode(json.dumps({"emailAddress": "dana@example.com",
                                            "historyId": self.current}).encode()).decode()
        self.notices.append({"ackId": f"ack-{len(self.notices) + 1}", "message": {"data": data}})

    def __call__(self, which, method, url, body=None, params=None, timeout=30):
        assert which == "gmail"
        params = params or {}
        self.calls.append((method, url.split("/v1/")[-1], dict(params)))
        if url.endswith("/watch"):
            assert body["topicName"] == TOPIC and body["labelIds"] == ["INBOX", "SENT"]
            return {"historyId": str(self.current), "expiration": str(self.clock_ms + 7 * 86400_000)}
        if url.endswith("/profile"):
            return {"historyId": str(self.current), "emailAddress": "dana@example.com"}
        if url.endswith("/history"):
            if self.history_gone:
                raise google_api.GoogleError("Google answered 404: history too old", 404)
            start = int(params["startHistoryId"])
            return {"history": [{"id": str(h), "messagesAdded": [{"message": {"id": m, "labelIds": labels}}]}
                                for h, m, labels in self.history if h > start], "historyId": str(self.current)}
        if url.endswith("/messages"):
            label = "SENT" if "in:sent" in params["q"] else "INBOX"
            found = [m for m in self.messages.values() if label in m["labelIds"]]
            found.sort(key=lambda m: -int(m["internalDate"]))
            return {"messages": [{"id": m["id"], "threadId": m["threadId"]} for m in found]}
        if "/messages/" in url:
            mid = url.rsplit("/", 1)[1]
            if mid not in self.messages:
                raise google_api.GoogleError("Google answered 404: Requested entity was not found.", 404)
            return self.messages[mid]
        if "/threads/" in url:
            t = url.rsplit("/", 1)[1]
            return {"messages": [m for m in self.messages.values() if m["threadId"] == t]}
        if url.endswith(":pull"):
            assert SUB in url
            out, self.notices = self.notices, []
            return {"receivedMessages": out}
        if url.endswith(":acknowledge"):
            self.acked += body["ackIds"]
            return {}
        raise AssertionError(f"unexpected call {method} {url}")


@pytest.fixture()
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(google_api, "call", fake)
    return fake


@pytest.fixture()
def db(data_folder):
    return database.get(data_folder)


def make_sync(db, got, clock):
    return gmail_live.LiveSync(db, got.append, TOPIC, SUB, clock=lambda: clock[0], sleep=lambda _s: None)


def test_a_new_email_arrives_through_a_notice_and_is_stored_filtered_and_embedded(google, db):
    got, clock = [], [0.0]
    sync = make_sync(db, got, clock)
    sync.watch()
    sync.sync("startup")
    assert db.setting("gmail_history_id") == "1000" and got == []
    google.add("m1", "t1", "Bob Stone <bob@acme.com>", "Invoice 42", "Hi Dana, can you pay invoice 42 by Friday?")
    google.add("s1", "t9", "Dana <dana@example.com>", "Re: lunch", "Sure", labels=("SENT",))   # her own sent mail
    google.notice()
    sync.step()
    assert [e["id"] for e in got] == ["m1"] and got[0]["db_id"] == "m1" and got[0]["subject"] == "Invoice 42"
    assert db.value("SELECT source FROM emails WHERE id = 'm1'") == "gmail"
    filtered = db.value("SELECT body FROM emails_filtered WHERE email_id = 'm1'")
    assert "Dana" not in filtered and "invoice 42" in filtered          # the agents' copy has names replaced
    assert db.value("SELECT count(*) FROM embeddings WHERE email_id = 'm1'") == 1
    assert db.value("SELECT count(*) FROM emails WHERE id = 's1'") == 0
    assert google.acked == ["ack-1"] and db.setting("gmail_history_id") == "1002"
    # the same notice again, or a resync, never hands the email over twice
    google.notice()
    sync.step()
    assert len(got) == 1


def test_a_deleted_message_or_a_draft_never_blocks_the_new_mail_behind_it(google, db):
    """Typing a reply in Gmail saves a new draft on every pause and deletes the old one; Gmail answers 404 for those.
    The sync skips them and still hands over the email that came after."""
    got, clock = [], [0.0]
    sync = make_sync(db, got, clock)
    sync.watch()
    sync.sync("startup")
    google.add("d1", "t1", "Dana <dana@example.com>", "Re: test", "draft text", labels=("DRAFT",))
    google.add("d2", "t1", "Dana <dana@example.com>", "Re: test", "older draft", labels=("SENT",))
    del google.messages["d2"]                       # replaced by a newer copy before the app read it
    google.add("m3", "t1", "Bob Stone <bob@acme.com>", "Re: test", "Send me a test now, like what is pi")
    google.notice()
    sync.step()
    assert [e["id"] for e in got] == ["m3"] and sync.status()["state"] != "error"
    assert db.setting("gmail_history_id") == str(google.current) and google.acked == ["ack-1"]
    assert not any(url.endswith("/messages/d1") for _m, url, _p in google.calls)   # a draft is never even fetched


def test_the_notice_carries_no_email_text(google):
    google.add("m1", "t1", "Bob <bob@acme.com>", "Secret plan", "the body")
    google.notice()
    assert set(gmail_live.decode_notice(google.notices[0])) == {"emailAddress", "historyId"}


def test_a_too_old_history_point_falls_back_to_the_newest_inbox_emails(google, db):
    got, clock = [], [0.0]
    sync = make_sync(db, got, clock)
    db.set_setting("gmail_history_id", "5")
    google.add("m2", "t2", "Ann <ann@acme.com>", "Hello", "Are you free on Monday?")
    google.history_gone = True
    sync.sync("startup")
    assert [e["id"] for e in got] == ["m2"] and sync.status()["fallbacks"] == 1
    assert db.setting("gmail_history_id") == str(google.current)


def test_quiet_periods_resync_and_the_watch_is_renewed_daily(google, db):
    got, clock = [], [0.0]
    sync = make_sync(db, got, clock)
    sync.watch()
    sync.sync("startup")
    google.add("m3", "t3", "Cy <cy@acme.com>", "Dropped notice", "Google never told us about this one.")
    clock[0] += 10
    sync.step()                                         # no notice and not quiet for long: nothing read
    assert got == []
    clock[0] += gmail_live.QUIET_RESYNC
    sync.step()                                         # 30 quiet minutes: history.list finds it anyway
    assert [e["id"] for e in got] == ["m3"]
    watches = sum(1 for c in google.calls if c[1].endswith("/watch"))
    clock[0] += gmail_live.WATCH_RENEW
    sync.step()
    assert sum(1 for c in google.calls if c[1].endswith("/watch")) == watches + 1


def test_a_wrong_topic_or_subscription_name_is_refused(db):
    with pytest.raises(ValueError):
        gmail_live.LiveSync(db, print, "gmail-new-mail", SUB)
    with pytest.raises(ValueError):
        gmail_live.LiveSync(db, print, TOPIC, "projects/x/topics/y")


def test_the_one_time_import_pairs_each_email_with_the_persons_reply(google, db):
    google.add("a1", "ta", "Bob <bob@acme.com>", "Budget", "Can you send the budget?", record=False)
    google.add("a2", "ta", "Dana <dana@example.com>", "Re: Budget",
               "Here it is.\n\nOn Mon, Bob wrote:\n> Can you send the budget?", labels=("SENT",), record=False)
    google.add("b1", "tb", "Eve <eve@acme.com>", "Newsletter", "This week in news", record=False)
    est = gmail_live.estimate(12, replied_only=True)
    assert est["count"] == 1 and est["first"] and est["last"]
    counts = gmail_live.run_import(db, 12, replied_only=True)
    assert counts["added"] == 1 and counts["with_reply"] == 1
    assert db.value("SELECT split FROM emails WHERE id = 'a1'") == "knowledge"
    assert db.value("SELECT body FROM replies WHERE email_id = 'a1'") == "Here it is."
    assert db.value("SELECT count(*) FROM replies_filtered WHERE email_id = 'a1'") == 1
    assert db.value("SELECT count(*) FROM embeddings WHERE email_id = 'a1'") == 1
    assert db.value("SELECT count(*) FROM emails WHERE id IN ('a2', 'b1')") == 0
    assert db.setting("gmail_history_id") == str(google.current)   # live sync carries on from here
    # all inbox emails when the person wants every email, not only the answered ones; nothing is stored twice
    counts = gmail_live.run_import(db, 12, replied_only=False)
    assert counts["added"] == 1 and db.value("SELECT count(*) FROM emails WHERE id = 'b1'") == 1


def test_the_agent_runs_the_live_sync_in_the_background(google, data_folder):
    import time
    from backend.agent import Agent
    agent, got = Agent(data_folder), []
    setup = {"gmail": {"mode": "real", "pubsub_topic": TOPIC, "pubsub_subscription": SUB}}
    try:
        agent.start_live(setup, got.append)
        for _ in range(100):
            if agent.live_status()["state"] == "live":
                break
            time.sleep(0.05)
        google.add("m9", "t9", "Bob <bob@acme.com>", "Quick one", "Can we move the call to 3pm?")
        google.notice()
        for _ in range(100):
            if got:
                break
            time.sleep(0.05)
        assert [e["id"] for e in got] == ["m9"] and agent.live_status()["new_emails"] == 1
    finally:
        agent.close()
    assert agent.live_status()["state"] == "off"


def test_a_reply_written_by_hand_in_gmail_closes_the_draft_and_is_kept_as_an_example(google, db):
    got, answered, clock = [], [], [0.0]
    sync = gmail_live.LiveSync(db, got.append, TOPIC, SUB, clock=lambda: clock[0], sleep=lambda _s: None,
                               on_answered=lambda eid, info: answered.append((eid, info)))
    sync.watch()
    sync.sync("startup")
    assert db.setting("my_addresses") == "dana@example.com"      # from Gmail's profile: never a CC suggestion
    google.add("m1", "t1", "Bob Stone <bob@acme.com>", "Invoice 42", "Hi Dana, can you pay invoice 42 by Friday?")
    google.notice()
    sync.step()
    with db.tx() as con:                                         # the agent drafted a reply that is still waiting
        run = con.execute("INSERT INTO runs (email_id, thread_key, status) VALUES ('m1', 'k1', 'awaiting')").lastrowid
        draft = con.execute("INSERT INTO drafts (run_id, to_addr, subject, body) VALUES (?, 'bob@acme.com', "
                            "'Re: Invoice 42', 'Will do.')", (run,)).lastrowid
    # a reply the app itself sent (Approve and send) is stored already and is not taken as a hand-written one
    with db.tx() as con:
        con.execute("INSERT INTO approvals (draft_id, decision, sent_message_id) VALUES (?, 'approved', 'byapp')",
                    (draft,))
    google.add("byapp", "t1", "Dana <dana@example.com>", "Re: Invoice 42", "Will do.", labels=("SENT",))
    # ... but one Dana typed in Gmail herself is
    google.add("s1", "t1", "Dana <dana@example.com>", "Re: Invoice 42",
               "Paid it this morning, Bob.\n\nOn Mon, Bob Stone wrote:\n> can you pay invoice 42", labels=("SENT",))
    google.notice()
    sync.step()
    assert db.value("SELECT body FROM replies WHERE email_id = 'm1' AND author = 'human'") == "Paid it this morning, Bob."
    assert db.value("SELECT count(*) FROM replies WHERE email_id = 'm1'") == 1
    kept = db.value("SELECT body FROM replies_filtered WHERE email_id = 'm1'")
    assert "Bob" not in kept and "<PERSON_" in kept                 # filtered with the email's own markers
    assert db.value("SELECT split FROM emails WHERE id = 'm1'") == "knowledge"
    assert db.value("SELECT split FROM emails_filtered WHERE email_id = 'm1'") == "knowledge"
    assert db.value("SELECT count(*) FROM embeddings WHERE email_id = 'm1'") == 1   # vector kept for retrieval
    assert db.value("SELECT status FROM runs WHERE id = ?", (run,)) == "answered_elsewhere"
    assert [a[0] for a in answered] == ["m1"] and answered[0][1]["closed_drafts"] == 1
    assert {r["table"] for r in answered[0][1]["saved_rows"]} >= {"replies", "replies_filtered", "embeddings"}
    assert [e["id"] for e in got] == ["m1"]                      # sent mail is never handed to the agent
    google.notice()                                              # read again: stored once only
    sync.sync("asked")
    assert db.value("SELECT count(*) FROM replies WHERE email_id = 'm1'") == 1 and len(answered) == 1
