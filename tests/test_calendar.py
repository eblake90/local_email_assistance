"""Meeting invites: agent 1 spots them, code checks the calendar, and only the app adds one after a person's click."""
import pytest

from backend import broker, mcp_hub, schemas, trace
from test_agent import agent, run_one, stub  # noqa: F401  (fixtures)
from test_agent import pytestmark  # noqa: F401  (needs the real sandbox)

DAY = "2030-01-08"          # a Tuesday


def invite(stub, **fields):
    stub.identify = dict(stub.identify, event={"found": True, "title": "Budget review with <PERSON_1>", "date": DAY,
                                               "start": "10:00", "end": "11:00", "location": "Room 2",
                                               "timezone_note": "", "online": False, **fields})


def test_invite_with_a_date_gives_an_event_and_only_the_app_adds_it(agent, stub, loaded):
    db, _ = loaded
    invite(stub)
    email, setup, result = run_one(agent, stub)
    assert schemas.problems(result, schemas.RESULT) == []
    event = result["event"]
    assert event["date"] == DAY and event["start"] == "10:00" and event["time_known"] and event["checked"]
    assert "<PERSON_" not in event["title"] and event["title"].startswith("Budget review with ")
    assert isinstance(event["clash"], list) and event["mode"] == "demo"
    calls = [(c["tool"], c["allowed"]) for c in result["broker"] if c["kind"] == "mcp"]
    assert ("check_time", True) in calls and not any(t == "create_event" for t, _ in calls)

    out = agent.add_to_calendar(result["trace_id"], event["title"], f"{DAY}T10:00", f"{DAY}T11:00", "Room 2", setup)
    assert out["created"] and out["mode"] == "demo" and out["event_id"].startswith("demo-event-")
    row = db.one("SELECT email_id, event_id, starts_at, ends_at FROM calendar_events WHERE id = ?", (out["audit"][0]["id"],))
    assert row["email_id"] == result["db_id"] and row["event_id"] == out["event_id"] and row["starts_at"] == f"{DAY}T10:00"
    assert out["audit"][0]["table"] == "calendar_events"
    assert ("calendar", "app") in {(x["kind"], x.get("by", "")) for x in trace.read(agent.folder, result["trace_id"])}
    # the demo calendar now has it: the same time clashes
    clash = mcp_hub.get(agent.folder).call(mcp_hub.DEMO_CALENDAR, "check_time",
                                           {"day": DAY, "start": "10:15", "end": "10:45"})
    assert {"start": f"{DAY}T10:00", "end": f"{DAY}T11:00"} in clash["clash"]
    bad = agent.add_to_calendar(result["trace_id"], "x", f"{DAY}T11:00", f"{DAY}T10:00", "", setup)
    assert not bad["created"] and "after the start" in bad["error"]


def test_missing_time_stays_unknown_and_filed_emails_still_get_the_invite(agent, stub):
    invite(stub, start="", end="")
    stub.identify = dict(stub.identify, label="Updates (FYI)", needs_reply=False)
    _, _, result = run_one(agent, stub)
    event = result["event"]
    assert result["status"] == "filed" and event["start"] == "" and not event["time_known"]
    assert event["checked"] and len(event["clash"]) >= 2          # every busy time that day, for the person to see


def test_made_up_formats_are_dropped_and_no_date_is_not_checked(agent, stub):
    invite(stub, date="next week", start="10am")
    _, _, result = run_one(agent, stub)
    event = result["event"]
    assert event["date"] == "" and event["start"] == "" and not event["checked"] and event["clash"] == []
    assert not any(c["tool"] == "check_time" for c in result["broker"])


def test_no_invite_means_no_event(agent, stub):
    _, _, result = run_one(agent, stub)
    assert result["event"] is None


def test_broker_refuses_create_event_from_the_sandbox(loaded, data_folder):
    s = broker.Session(data_folder, {"llm": {"base_url": "http://127.0.0.1:9/v1"}}, "thread-c", "e-none")
    for step in ("check_calendar", "suggest_follow_up", "save_draft"):
        with pytest.raises(broker.Refusal, match="only the app may add to the calendar"):
            s.handle("mcp", {"step": step, "server": "calendar", "tool": "create_event",
                             "args": {"title": "x", "start": f"{DAY}T10:00", "end": f"{DAY}T11:00"}})
    with pytest.raises(broker.Refusal):              # check_time belongs to the check_calendar step only
        s.handle("mcp", {"step": "retrieve", "server": "calendar", "tool": "check_time", "args": {"day": DAY}})
    with pytest.raises(broker.Refusal):              # and needs a real date
        s.handle("mcp", {"step": "check_calendar", "server": "calendar", "tool": "check_time", "args": {"day": "soon"}})
    mcp_hub.forget(data_folder)


def test_an_online_invite_gets_a_meet_link_and_the_people_on_the_email_as_attendees(agent, stub, loaded):
    db, _ = loaded
    invite(stub, online=True, location="")
    email, setup, result = run_one(agent, stub)
    event = result["event"]
    assert schemas.problems(result, schemas.RESULT) == []
    assert event["online"] is True
    first = event["attendees"][0]                              # the sender, pre-ticked, chosen by code
    assert first["prefill"] and first["reason"] == "wrote this email" and first["addr"] == result["draft"]["to"]
    with pytest.raises(broker.AgentError, match="not an email address"):
        agent.add_to_calendar(result["trace_id"], "Call", f"{DAY}T10:00", f"{DAY}T10:30", "", setup, online=True,
                              attendees=["not an address"])
    out = agent.add_to_calendar(result["trace_id"], "Call", f"{DAY}T10:00", f"{DAY}T10:30", "", setup, online=True,
                                attendees=[first["addr"], first["addr"].upper()])
    assert out["created"] and out["meet_link"].startswith("https://meet.google.com/")
    assert out["attendees"] == [first["addr"]] and out["invites_sent"] is False    # demo: nothing is emailed
    row = db.one("SELECT meet_link, attendees, invites_sent FROM calendar_events WHERE id = ?", (out["audit"][0]["id"],))
    assert row["meet_link"] == out["meet_link"] and first["addr"] in row["attendees"] and row["invites_sent"] == 0


def test_agent_2_is_told_when_the_asked_time_is_free(agent, stub):
    invite(stub, date="2030-01-12", start="08:00", end="09:00")   # a Saturday at 8: the demo calendar is empty
    _, _, result = run_one(agent, stub)
    assert result["event"]["checked"] and result["event"]["clash"] == []
    write = [r["body"] for r in stub.requests if r["body"]["response_format"]["json_schema"]["name"] == "write"][-1]
    assert "Free: the calendar has nothing at that time" in write["messages"][-1]["content"]
    assert "One tool is available" not in write["messages"][0]["content"]      # no other times to offer


def test_real_google_calendar_event_uses_the_calendar_time_zone_meet_and_invites(monkeypatch):
    from backend import google_api, mcp_calendar
    calls = []

    def fake(which, method, url, body=None, params=None, timeout=30):
        calls.append((method, url, body, params))
        if url.endswith("/events") and method == "GET":
            return {"timeZone": "Europe/Berlin", "items": []}
        made = {"id": "ev1", "htmlLink": "https://calendar.google.com/x"}
        return dict(made, hangoutLink="https://meet.google.com/abc-defg-hij") if "conferenceData" in body else made
    monkeypatch.setattr(google_api, "call", fake)
    monkeypatch.setattr(mcp_calendar, "MODE", "real")
    mcp_calendar._zone_cache.clear()
    out = mcp_calendar.create_event("Call", "2030-01-08T08:00", "2030-01-08T08:30", online=True,
                                    attendees=["Ann@Example.com", "bad"])
    method, url, body, params = calls[-1]
    assert body["start"] == {"dateTime": "2030-01-08T08:00:00", "timeZone": "Europe/Berlin"}   # not the PC's zone
    assert body["attendees"] == [{"email": "ann@example.com"}]
    assert body["conferenceData"]["createRequest"]["conferenceSolutionKey"] == {"type": "hangoutsMeet"}
    assert params == {"conferenceDataVersion": 1, "sendUpdates": "all"}
    assert out["meet_link"] == "https://meet.google.com/abc-defg-hij" and out["invites_sent"]
    out = mcp_calendar.create_event("Lunch", "2030-01-08T12:00", "2030-01-08T13:00")
    assert calls[-1][3] == {"conferenceDataVersion": 0, "sendUpdates": "none"} and "conferenceData" not in calls[-1][2]
    assert out["meet_link"] == "" and not out["invites_sent"]
    mcp_calendar._zone_cache.clear()


def test_a_meeting_email_always_gets_free_times_by_rule_and_nothing_is_booked(agent, stub):
    """Agent 2 is not asked to choose the tool: code runs Suggest follow-up for every Meetings email that needs a
    reply. The suggested time is only offered; it goes in the calendar only if a person clicks Add to calendar."""
    stub.identify = dict(stub.identify, label="Meetings", needs_reply=True)
    _, setup, result = run_one(agent, stub)
    tools = [c["tool"] for c in result["broker"] if c["kind"] == "mcp"]
    assert "find_free_slots" in tools and "propose_event" in tools and "create_event" not in tools
    follow = result["follow_up"]
    assert follow["start"] and follow["end"] and follow["by_rule"] and follow["attendees"][0]["prefill"]
    writes = [r["body"] for r in stub.requests if r["body"]["response_format"]["json_schema"]["name"] == "write"]
    assert "Free calendar times to offer" in writes[0]["messages"][-1]["content"]   # the first draft already has them
    out = agent.add_to_calendar(result["trace_id"], follow["title"], follow["start"], follow["end"], "", setup)
    assert out["created"] and out["start"] == follow["start"]


def test_a_meeting_email_whose_time_is_free_is_simply_accepted(agent, stub):
    invite(stub, date="2030-01-12", start="08:00", end="09:00")
    stub.identify = dict(stub.identify, label="Meetings", needs_reply=True)
    _, _, result = run_one(agent, stub)
    assert result["follow_up"] is None
    assert not any(c["tool"] == "find_free_slots" for c in result["broker"] if c["kind"] == "mcp")


def test_a_test_email_never_reaches_the_real_google_calendar_or_gmail(agent, stub, loaded):
    """Signed in to the real Gmail and Google Calendar, a test email (here an imported one) still uses the demo
    calendar for every check, free time and Add to calendar, and the demo mailbox for its draft: no real event, Meet
    link or invite, and the real servers are never even started for it."""
    invite(stub, online=True, location="")
    email = agent.held_back()[0]
    setup = dict(stub.setup(True), gmail={"mode": "real"}, calendar={"mode": "real"})
    result = agent.process(dict(email, id="app-id-1"), lambda _t: None, setup)
    hub = mcp_hub.get(agent.folder)
    assert hub.modes["calendar"] == "real" and hub.modes["gmail"] == "real"
    assert result["event"]["checked"] and result["event"]["mode"] == "demo"
    guests = [a["addr"] for a in result["event"]["attendees"]]
    for start, end in ((f"{DAY}T10:00", f"{DAY}T11:00"), (f"{DAY}T14:00", f"{DAY}T14:30")):   # invite, suggested
        out = agent.add_to_calendar(result["trace_id"], "Call", start, end, "", setup, online=True, attendees=guests)
        assert out["created"] and out["mode"] == "demo" and out["event_id"].startswith("demo-event-")
        assert out["invites_sent"] is False
    assert "calendar" not in hub.servers and "gmail" not in hub.servers   # the real ones never started


def test_an_invite_without_a_clear_time_gets_one_box_with_the_free_time_filled_in(agent, stub):
    """The email asks for a meeting tomorrow but gives no clear time (e.g. the subject says 9 p.m., the text 9 a.m.).
    The free time found for it fills that same meeting's empty fields: one meeting box, not a second suggestion."""
    invite(stub, start="", end="")
    stub.identify = dict(stub.identify, label="Meetings", needs_reply=True)
    _, setup, result = run_one(agent, stub)
    assert schemas.problems(result, schemas.RESULT) == []
    event = result["event"]
    assert result["follow_up"] is None
    assert event["time_suggested"] and not event["time_known"] and event["checked"] and event["clash"] == []
    assert event["title"].startswith("Budget review with")
    assert event["date"] and event["start"] and event["end"] > event["start"]
    assert any(c["tool"] == "find_free_slots" for c in result["broker"] if c["kind"] == "mcp")
    out = agent.add_to_calendar(result["trace_id"], event["title"], f"{event['date']}T{event['start']}",
                                f"{event['date']}T{event['end']}", "", setup)
    assert out["created"]



def test_an_invite_with_its_own_time_keeps_it_and_any_suggestion_stays_separate(agent, stub):
    """An invite that names its time keeps that time. If the time is taken, the free alternative is shown on its
    own, so the person sees both the asked time and the suggestion."""
    invite(stub, start="10:00", end="11:00")
    stub.identify = dict(stub.identify, label="Meetings", needs_reply=True)
    _, _, result = run_one(agent, stub)
    event = result["event"]
    assert event["start"] == "10:00" and event["time_known"] and not event.get("time_suggested")
    assert (result["follow_up"] is not None) == bool(event["clash"])
