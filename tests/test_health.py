"""Setup tab health rows: Gmail and Calendar each have a demo row and a live row (the person's Google account)."""
import health


class FakeAgent:
    def updated_while_running(self):
        return ""

    def __init__(self):
        self.modes = {}

    def check_demo_mcp(self, which):
        self.demo = getattr(self, "demo", []) + [which]
        return True, f"The demo {which} MCP answered."

    def check_mcp(self, which, setup=None):
        self.modes[which] = (setup or {}).get(which, {}).get("mode")   # the check runs in the mode the setup asks for
        return True, f"The {which} MCP answered."


def setup(gmail="demo", calendar="demo"):
    return {"gmail": {"mode": gmail, "live": False}, "calendar": {"mode": calendar}, "llm": {}, "redaction": {}}


def test_demo_rows_test_the_demo_servers_and_live_rows_say_not_set_up(data_folder):
    agent = FakeAgent()
    assert [c for c, _ in health.CHECKS][1:5] == ["gmail", "gmail_live", "calendar", "calendar_live"]
    assert health.run("gmail", setup(), agent)["state"] == "ok"
    assert health.run("calendar", setup(), agent)["state"] == "ok"
    for cid in ("gmail_live", "calendar_live"):
        row = health.run(cid, setup(), agent)
        assert row["state"] == "not_set_up" and row["detail"].startswith("Sign in with Google")


def test_signed_in_moves_the_check_to_the_live_row(data_folder, monkeypatch):
    from backend import google_api
    agent = FakeAgent()
    monkeypatch.setattr(google_api, "connected", lambda which: True)
    monkeypatch.setattr(google_api, "access_token", lambda which: "token")
    monkeypatch.setattr(google_api, "call", lambda which, method, url, body=None, **_: (
        {"emailAddress": "dana@example.com", "messagesTotal": 12} if which == "gmail"
        else {"calendars": {"primary": {"busy": [{"start": "a", "end": "b"}]}}}))
    s = setup("real", "real")
    # Enron Demo Mode still uses the demo mailbox and calendar while Google is signed in: both rows test them
    assert health.run("gmail", s, agent)["state"] == health.run("calendar", s, agent)["state"] == "ok"
    assert agent.demo == ["gmail", "calendar"]
    gmail = health.run("gmail_live", s, agent)
    assert gmail["state"] == "ok" and "dana@example.com" in gmail["detail"] and "not started" in gmail["detail"]
    cal = health.run("calendar_live", s, agent)
    assert cal["state"] == "ok" and "1 busy slot in the next 7 days" in cal["detail"]
    assert agent.modes == {"gmail": "real", "calendar": "real"}     # checked as the real servers, not the demo ones
