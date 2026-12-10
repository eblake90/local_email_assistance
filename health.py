"""Health checks behind the Test buttons on the Setup tab.

Each check returns {"id", "label", "state": "ok" | "fail" | "warn" | "not_set_up" | "off", "detail", "at"}.
Gmail and Calendar each have two rows: the demo MCP server (demo mailbox / calendar, used by Enron Demo Mode, always,
even while Google is signed in) and the live one (the person's Google account, used by Live Mode). A live row that is
not signed in is "not_set_up" (grey), never a failure.
They are the agent's own checks (backend/agent.py), so a Test button tries exactly what a run uses: one tiny call to
the LLM provider, a tool list from each MCP server over the MCP protocol, the two local models, and a test sandbox.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

CHECKS = [
    ("llm", "LLM provider"),
    ("gmail", "Gmail MCP (demo mailbox)"),
    ("gmail_live", "Gmail (live, your Google account)"),
    ("calendar", "Google Calendar MCP (demo calendar)"),
    ("calendar_live", "Google Calendar (live, your Google account)"),
    ("database", "Database MCP server (local)"),
    ("embedding", "Embedding model (local)"),
    ("redaction", "Hide personal details (Presidio, local)"),
    ("sandbox", "Agent sandbox"),
]
LABELS = dict(CHECKS)
LIVE = ("gmail_live", "calendar_live")
CARD = {"gmail": "Gmail", "calendar": "Google Calendar"}


def run(cid: str, setup: dict, agent) -> dict:
    try:
        restart = agent.updated_while_running()
        state, detail = ("fail", restart) if restart else _check(cid, setup, agent)
    except Exception as e:  # report, don't crash the page
        state, detail = "fail", f"The check crashed: {e}"
    row = {"id": cid, "label": LABELS[cid], "state": state, "detail": detail, "at": time.strftime("%H:%M:%S")}
    if cid == "sandbox" and state == "fail":
        from backend import sandbox
        if sandbox.apparmor_fix_possible():
            row["fix"] = "apparmor"          # the page shows an "Allow the sandbox" button
    return row


def _check(cid: str, setup: dict, agent) -> tuple[str, str]:
    def yes_no(answer: tuple[bool, str]) -> tuple[str, str]:
        return ("ok" if answer[0] else "fail"), answer[1]

    if cid == "llm":
        llm = setup["llm"]
        if not (llm.get("api_key") or llm.get("base_url") or llm.get("auth") == "chatgpt"):
            return "not_set_up", "No API key saved yet."
        return yes_no(agent.check_llm(setup))
    if cid in ("gmail", "calendar"):
        return yes_no(agent.check_demo_mcp(cid))
    if cid in LIVE:
        return _live(cid.removesuffix("_live"), setup, agent)
    if cid == "database":
        return yes_no(agent.check_database_mcp())
    if cid == "embedding":
        return yes_no(agent.check_embedding())
    if cid == "redaction":
        if not setup["redaction"].get("enabled"):
            return "off", ("Switched off on the Setup tab (it is on by default). Personal details go to the LLM as "
                           "written.")
        return yes_no(agent.check_redaction())
    if cid == "sandbox":
        return agent.check_sandbox()   # "ok" | "warn" (not fully sandboxed) | "fail"
    raise KeyError(cid)


def _live(which: str, setup: dict, agent) -> tuple[str, str]:
    """The person's own Google account: signed in, the token still works, Google answers, and (Gmail) live mail."""
    from backend import google_api
    if (setup.get(which) or {}).get("mode") != "real" or not google_api.connected(which):
        return "not_set_up", (f"Sign in with Google on the {CARD[which]} card to use your own account in Live "
                              "Mode. Enron Demo Mode uses the demo row above either way.")
    try:
        google_api.access_token(which)
    except Exception as exc:
        return "fail", f"Signed in, but the Google sign-in no longer works ({exc}). Sign in again on the {CARD[which]} card."
    ok, mcp = agent.check_mcp(which, setup)
    if not ok:
        return "fail", mcp
    try:
        if which == "gmail":
            me = google_api.call("gmail", "GET", "https://gmail.googleapis.com/gmail/v1/users/me/profile")
            detail = f"Google answered for {me.get('emailAddress', 'your account')} ({int(me.get('messagesTotal') or 0):,} emails). {mcp}"
        else:
            now = datetime.now(timezone.utc)
            fb = google_api.call("calendar", "POST", "https://www.googleapis.com/calendar/v3/freeBusy", {
                "timeMin": now.isoformat(), "timeMax": (now + timedelta(days=7)).isoformat(), "items": [{"id": "primary"}]})
            busy = len(((fb.get("calendars") or {}).get("primary") or {}).get("busy") or [])
            detail = f"Google answered: {busy} busy slot{'s' if busy != 1 else ''} in the next 7 days. {mcp}"
    except Exception as exc:
        return "fail", f"Signed in, but Google did not answer: {exc}"
    if which == "gmail":
        if not setup["gmail"].get("live"):
            return "ok", detail + " Live mail is not started: new emails reach the app once you press Start live mail on the Gmail card."
        live = agent.live_status()
        detail += f" Live mail: {live.get('state')}. {live.get('detail', '')}".rstrip()
        if live.get("watch_expires"):
            detail += f" Watch renewed daily, current one ends {live['watch_expires']}."
        if live.get("state") not in ("live", "starting"):
            return "warn", detail
    return "ok", detail
