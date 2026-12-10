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


def test_a_sandbox_blocked_by_apparmor_offers_the_allow_button(data_folder, monkeypatch, tmp_path):
    """Ubuntu 23.10+ blocks bubblewrap until a small AppArmor profile allows it. The health row then offers
    "Allow the sandbox", which writes and loads that profile through Ubuntu's own password window (pkexec)."""
    import subprocess

    from backend import sandbox

    class Blocked(FakeAgent):
        def check_sandbox(self):
            return "fail", "bubblewrap is installed but could not start a safe sandbox (loopback: Operation not permitted)."

    profile = tmp_path / "email-assistant-bwrap"
    monkeypatch.setattr(sandbox, "APPARMOR_PROFILE", profile)
    monkeypatch.setattr(sandbox, "userns_restricted", lambda: True)
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: {"bwrap": "/usr/bin/bwrap", "pkexec": "/usr/bin/pkexec"}[name])
    assert health.run("sandbox", setup(), Blocked())["fix"] == "apparmor"

    ran = {}

    def fake_run(cmd, input=None, **kwargs):          # plays pkexec: runs the script's file write only
        ran["cmd"], ran["input"] = cmd, input
        profile.write_text(input)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    monkeypatch.setattr(sandbox, "level", lambda refresh=False: {"state": "ok"})
    ok, detail = sandbox.add_apparmor_rule()
    assert ok and ran["cmd"][:2] == ["pkexec", "/bin/sh"] and f'apparmor_parser -r "{profile}"' in ran["cmd"][3]
    assert "profile email-assistant-bwrap /usr/bin/bwrap" in ran["input"] and "userns," in ran["input"]
    assert "fix" not in health.run("sandbox", setup(), Blocked())          # the profile is there now: no button


def test_no_button_when_apparmor_is_not_the_problem(data_folder, monkeypatch):
    from backend import sandbox

    class Blocked(FakeAgent):
        def check_sandbox(self):
            return "fail", "bubblewrap is not installed."
    monkeypatch.setattr(sandbox, "userns_restricted", lambda: False)
    assert "fix" not in health.run("sandbox", setup(), Blocked())
    assert sandbox.add_apparmor_rule()[0]                                    # nothing to add, nothing run
