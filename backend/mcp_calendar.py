"""Calendar MCP server: the calendar door.

    python -m backend.mcp_calendar demo      # a made-up working week, the same every time for the same dates
    python -m backend.mcp_calendar real      # the person's Google Calendar

Tools:
  find_free_slots, check_time, propose_event   read only. The agents' fixed steps may use them; nothing is written.
  create_event                                 adds one event, optionally with a Google Meet link and invites (Google
                                               emails them). Only the app calls it, outside the sandbox, after a
                                               person clicks "Add to calendar"; the broker refuses it from the agents.
Times are read and written in the Google Calendar's own time zone, never this computer's.
Demo mode keeps added events in this process only: a made-up Meet link, and nothing leaves the machine.
"""
from __future__ import annotations

import hashlib
import sys
import time
import uuid
from datetime import date, datetime, timedelta

from mcp.server.mcpserver import MCPServer

from . import mcp_errors

server = MCPServer("email-assistant-calendar",
                   instructions="Find free times, check a time for clashes, and add an event when the app asks.")
tool = mcp_errors.tool(server)
MODE = "demo"
DAY_START, DAY_END = 9, 17      # working hours
_demo_events: list[dict] = []   # events "added" in demo mode, kept in memory only


def _busy_demo(day: date) -> list[tuple[datetime, datetime]]:
    """Two or three made-up meetings per working day, fixed for a given date."""
    seed = int(hashlib.blake2b(day.isoformat().encode(), digest_size=4).hexdigest(), 16)
    busy = []
    for n in range(2 + seed % 2):
        hour = DAY_START + (seed >> (n * 5)) % (DAY_END - DAY_START - 1)
        start = datetime(day.year, day.month, day.day, hour, 30 if (seed >> n) & 1 else 0)
        busy.append((start, start + timedelta(minutes=60)))
    for e in _demo_events:
        begin = datetime.fromisoformat(e["start"])
        if begin.date() == day:
            busy.append((begin, datetime.fromisoformat(e["end"])))
    return busy


_zone_cache: dict = {}


def _zone():
    """The time zone the person's Google Calendar is set to (e.g. Europe/Berlin), so times never depend on this
    computer's own clock settings. Falls back to the computer's zone if it cannot be read."""
    if "zone" not in _zone_cache:
        from . import google_api
        name, zone = "", None
        try:
            name = google_api.call("calendar", "GET",
                                   "https://www.googleapis.com/calendar/v3/calendars/primary/events",
                                   params={"maxResults": 1}).get("timeZone", "")
            if name:
                from zoneinfo import ZoneInfo           # needs the tzdata package on Windows
                zone = ZoneInfo(name)
        except Exception:
            zone = None
        _zone_cache["name"] = name
        _zone_cache["zone"] = zone or datetime.now().astimezone().tzinfo
    return _zone_cache["zone"]


def _zone_name(_zone_obj=None) -> str:
    """The calendar's zone name (e.g. Europe/Berlin), even when this computer cannot look the zone up itself."""
    return _zone_cache.get("name", "")


def _busy_real(first: date, last: date) -> list[tuple[datetime, datetime]]:
    from . import google_api
    zone = _zone()
    body = {"timeMin": datetime(first.year, first.month, first.day, tzinfo=zone).isoformat(),
            "timeMax": datetime(last.year, last.month, last.day, 23, 59, tzinfo=zone).isoformat(),
            "items": [{"id": "primary"}]}
    data = google_api.call("calendar", "POST", "https://www.googleapis.com/calendar/v3/freeBusy", body)
    out = []
    for b in data.get("calendars", {}).get("primary", {}).get("busy", []):
        out.append((datetime.fromisoformat(b["start"].replace("Z", "+00:00")).astimezone(zone).replace(tzinfo=None),
                    datetime.fromisoformat(b["end"].replace("Z", "+00:00")).astimezone(zone).replace(tzinfo=None)))
    return out


def _parse_day(text: str) -> date:
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return date.today() + timedelta(days=1)


@tool()
def find_free_slots(from_day: str = "", days: int = 5, minutes: int = 30, limit: int = 5) -> dict:
    """Free times in working hours (Monday to Friday, 9 to 17) starting at `from_day` (YYYY-MM-DD, default tomorrow)."""
    days, minutes, limit = max(1, min(int(days), 14)), max(15, min(int(minutes), 240)), max(1, min(int(limit), 10))
    first = max(_parse_day(from_day), date.today() + timedelta(days=1))
    last = first + timedelta(days=days - 1)
    real_busy = _busy_real(first, last) if MODE == "real" else None
    slots, day = [], first
    while day <= last and len(slots) < limit:
        if day.weekday() < 5:
            busy = [b for b in real_busy if b[0].date() == day] if real_busy is not None else _busy_demo(day)
            start = datetime(day.year, day.month, day.day, DAY_START)
            end_of_day = datetime(day.year, day.month, day.day, DAY_END)
            taken_today = 0
            while start + timedelta(minutes=minutes) <= end_of_day and taken_today < 2 and len(slots) < limit:
                end = start + timedelta(minutes=minutes)
                if all(end <= b0 or start >= b1 for b0, b1 in busy):
                    slots.append({"start": start.strftime("%Y-%m-%dT%H:%M"), "end": end.strftime("%Y-%m-%dT%H:%M"),
                                  "day": start.strftime("%A %d %B")})
                    taken_today += 1
                    start = end + timedelta(minutes=90)        # spread the offers over the day
                else:
                    start += timedelta(minutes=30)
        day += timedelta(days=1)
    return {"mode": MODE, "minutes": minutes, "slots": slots}


def _clock(day: date, text: str) -> datetime | None:
    try:
        hour, minute = (int(x) for x in (text or "").split(":")[:2])
        return datetime(day.year, day.month, day.day, hour, minute)
    except ValueError:
        return None


@tool()
def check_time(day: str, start: str = "", end: str = "") -> dict:
    """Busy times on `day` (YYYY-MM-DD) that overlap start to end (HH:MM; end defaults to one hour later). With no
    start, every busy time that day. Reads only: nothing is added."""
    try:
        when = date.fromisoformat((day or "")[:10])
    except ValueError:
        return {"mode": MODE, "day": "", "clash": [], "reason": "day must look like 2026-12-08"}
    busy = _busy_real(when, when) if MODE == "real" else _busy_demo(when)
    begin = _clock(when, start)
    finish = _clock(when, end) if begin else None
    if begin and (not finish or finish <= begin):
        finish = begin + timedelta(minutes=60)
    clash = [b for b in busy if b[0].date() == when and (not begin or (b[0] < finish and b[1] > begin))]
    return {"mode": MODE, "day": when.isoformat(),
            "clash": [{"start": b0.strftime("%Y-%m-%dT%H:%M"), "end": b1.strftime("%Y-%m-%dT%H:%M")}
                      for b0, b1 in sorted(clash)]}


def _demo_meet_link(seed: str) -> str:
    letters = "".join(chr(97 + b % 26) for b in hashlib.blake2b(seed.encode(), digest_size=10).digest())
    return f"https://meet.google.com/{letters[:3]}-{letters[3:7]}-{letters[7:10]}"


@tool()
def create_event(title: str, start: str, end: str, location: str = "", description: str = "", online: bool = False,
                 attendees: list[str] | None = None) -> dict:
    """Adds one event (start and end like 2026-12-08T10:00, in the calendar's own time zone). online adds a Google
    Meet link; attendees are invited by Google (invites are emailed only when there are attendees). Called only by the
    app after a person clicked "Add to calendar"; the agents can never reach it. Demo mode keeps it in memory: no
    link is made and no invite leaves this machine."""
    try:
        begin, finish = datetime.fromisoformat(start[:16]), datetime.fromisoformat(end[:16])
    except ValueError:
        return {"created": False, "reason": "start and end must look like 2026-12-08T10:00"}
    if finish <= begin:
        return {"created": False, "reason": "the end must be after the start"}
    title, location, description = (title or "Meeting")[:200], (location or "")[:300], (description or "")[:1000]
    guests = list(dict.fromkeys(a.strip().lower() for a in (attendees or []) if "@" in str(a)))[:20]
    when = {"start": begin.strftime("%Y-%m-%dT%H:%M"), "end": finish.strftime("%Y-%m-%dT%H:%M")}
    if MODE != "real":
        event_id = f"demo-event-{len(_demo_events) + 1}"
        _demo_events.append({"id": event_id, "title": title, "start": begin.isoformat(), "end": finish.isoformat()})
        return {"created": True, "mode": MODE, "event_id": event_id, "link": "", **when,
                "meet_link": _demo_meet_link(event_id + title) if online else "", "attendees": guests,
                "invites_sent": False,
                "note": "Demo calendar only: no meeting link was made and no invite left this machine."}
    from . import google_api
    zone = _zone()
    name = _zone_name(zone)
    # with the calendar's zone named, the wall-clock time is taken as it is; without one, the computer's offset
    stamp = (lambda t: {"dateTime": t.strftime("%Y-%m-%dT%H:%M:00"), "timeZone": name}) if name else \
        (lambda t: {"dateTime": t.replace(tzinfo=zone).isoformat()})
    body = {"summary": title, "location": location, "description": description,
            "start": stamp(begin), "end": stamp(finish)}
    if guests:
        body["attendees"] = [{"email": a} for a in guests]
    if online:
        body["conferenceData"] = {"createRequest": {"requestId": uuid.uuid4().hex,
                                                    "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
    params = {"conferenceDataVersion": 1 if online else 0, "sendUpdates": "all" if guests else "none"}
    try:
        made = google_api.call("calendar", "POST",
                               "https://www.googleapis.com/calendar/v3/calendars/primary/events", body, params)
    except google_api.GoogleError as exc:
        if exc.status == 403:
            return {"created": False, "reason": "Google refused: sign in to Google Calendar again on the Setup tab "
                                                "and allow adding events."}
        raise
    meet = _meet_link(made)
    if online and not meet and made.get("id"):            # Google may still be making the link: ask once more
        time.sleep(1.5)
        meet = _meet_link(google_api.call(
            "calendar", "GET", f"https://www.googleapis.com/calendar/v3/calendars/primary/events/{made['id']}"))
    return {"created": True, "mode": MODE, "event_id": made.get("id", ""), "link": made.get("htmlLink", ""), **when,
            "time_zone": name, "meet_link": meet, "attendees": guests, "invites_sent": bool(guests),
            "note": "" if meet or not online else "The event was added, but Google did not make a Meet link."}


def _meet_link(event: dict) -> str:
    if event.get("hangoutLink"):
        return event["hangoutLink"]
    for point in (event.get("conferenceData") or {}).get("entryPoints") or []:
        if point.get("entryPointType") == "video" and point.get("uri"):
            return point["uri"]
    return ""


@tool()
def propose_event(title: str, start: str, minutes: int = 30) -> dict:
    """Describes a possible meeting for a person to accept. Nothing is added to the calendar."""
    minutes = max(15, min(int(minutes), 240))
    try:
        begin = datetime.fromisoformat(start)
    except ValueError:
        return {"proposed": False, "reason": "start must look like 2026-12-08T10:00"}
    end = begin + timedelta(minutes=minutes)
    return {"proposed": True, "created": False, "mode": MODE, "title": (title or "Meeting")[:120],
            "start": begin.strftime("%Y-%m-%dT%H:%M"), "end": end.strftime("%Y-%m-%dT%H:%M"),
            "when": begin.strftime("%A %d %B %Y, %H:%M") + end.strftime(" to %H:%M"),
            "note": "A suggestion only. A person decides whether it goes in the calendar."}


def main() -> None:
    global MODE
    MODE = sys.argv[1] if len(sys.argv) > 1 else "demo"
    server.run("stdio")


if __name__ == "__main__":
    main()
