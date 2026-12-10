"""The agent, as the app sees it.

    from backend.agent import Agent
    agent = Agent()

The app calls process() for each new email and decide() when a person approves, edits or rejects a draft. Everything
else here is what the Setup, Database and Agent monitoring tabs ask for.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from . import broker, codeprint, config, embedder, ingest, llm, mcp_hub, memory, redaction, retention, sandbox, trace
from . import db as database


_live: dict = {}   # data folder -> its running LiveSync


class Agent:
    name = "LangGraph agent (two LLM steps, sandboxed)"

    def __init__(self, folder: Path | None = None) -> None:
        self.folder = Path(folder or config.data_dir())
        database.get(self.folder)     # makes the two empty database files on the first start
        ingest.backfill_first_names(self.db)   # emails stored before first names had their own marker

    @staticmethod
    def updated_while_running() -> str:
        """The restart message when the code on disk changed since the app started, else ""."""
        return codeprint.changed()

    def _same_code(self) -> None:
        # each run starts a fresh sandbox and MCP servers from the files on disk; never mix them with old code
        if codeprint.changed():
            raise broker.AgentError(codeprint.RESTART)

    @property
    def db(self) -> database.Database:
        return database.get(self.folder)

    # --- the two calls that matter ----------------------------------------------------------------------------------
    def process(self, email: dict, step: Callable[[str], None], setup: dict) -> dict:
        """One email in, one result out (schemas.RESULT). Safe to call from many threads at once:
        every call gets its own sandboxed process and its own LangGraph thread."""
        self._same_code()
        self._modes(setup)
        return broker.run(email, step, setup, self.folder)

    def decide(self, trace_id: str, action: str, final_body: str | None = None, setup: dict | None = None,
               reason: str = "", remember: dict | None = None, step: Callable[[str], None] | None = None,
               send: bool = False, to: str | None = None, cc: list[str] | None = None,
               subject: str | None = None, files: list[dict] | None = None) -> dict:
        """A person's decision on a waiting draft. action: "approve" (final_body = the text as the person left it)
        or "reject". to / cc / subject: the recipients and subject as the person left them (None = as drafted); the
        gatekeeper checks every address before the draft is saved. On approval the text is saved as a Gmail draft
        through the Gmail MCP. With send=True (the person clicked "Approve and send") the app itself, outside the
        sandbox, then sends that exact saved draft. files: [{name, type, data (bytes)}] the person added; they go
        into the Gmail draft from memory and are never stored (25 MB at most).
        Returns {"status": "saved" | "rejected", "decision", "author", "saved", "sent", "learnt": [...],
        "audit": [rows written, ids only], "broker": [...], "approval_id", "final": {to, cc, subject, body}}."""
        self._same_code()
        self._modes(setup or {})
        edits = {k: v for k, v in (("to", to), ("cc", cc), ("subject", subject)) if v is not None}
        outcome = broker.resume(trace_id, "rejected" if action.startswith("reject") else "approved", final_body,
                                setup or {}, self.folder, step, edits=edits, files=files)
        learnt = memory.learn(self.db, outcome, reason=reason, remember=remember)
        sent = None
        if send and outcome["status"] == "saved":
            sent = self._send(trace_id, outcome, learnt)
        trace.write(self.folder, trace_id, outcome["email_id"], "audit", outcome["decision"], ok=True,
                    rows=[{k: v for k, v in r.items() if k != "label"} for r in learnt["audit"]],
                    sent=bool(sent and sent.get("sent")))
        return {"status": outcome["status"], "decision": outcome["decision"], "author": learnt["author"],
                "saved": outcome["saved"], "sent": sent, "learnt": learnt["learnt"], "audit": learnt["audit"],
                "broker": outcome["broker"], "approval_id": learnt["approval_id"], "final": outcome.get("final") or {},
                "attachments": outcome.get("attachments") or []}

    def _send(self, trace_id: str, outcome: dict, learnt: dict) -> dict:
        """Sends the draft that was just saved, exactly as it is (its recipient and text were fixed by the gatekeeper
        when it was saved). App code, outside the sandbox: the agents have no way to call this."""
        draft_id = (outcome.get("saved") or {}).get("draft_id", "")
        try:
            if not draft_id:
                raise RuntimeError("no saved draft to send")
            result = mcp_hub.get(self.folder).call(mcp_hub.gmail_for(self.db, outcome["email_id"]), "send_draft",
                                                  {"draft_id": draft_id})
        except Exception as exc:
            result = {"sent": False, "error": str(exc)[:300]}
        if result.get("sent"):
            at = database.now()
            self.db.run("UPDATE approvals SET sent_at = ?, sent_message_id = ? WHERE id = ?",
                        (at, result.get("message_id", ""), learnt["approval_id"]))
            learnt["audit"].append({"db": "raw.sqlite", "table": "approvals", "key": "id", "id": learnt["approval_id"],
                                    "label": "when it was sent and Gmail's message id"})
            result["sent_at"] = at
        trace.write(self.folder, trace_id, outcome["email_id"], "send", "gmail:send_draft", by="app",
                    ok=bool(result.get("sent")), mode=result.get("mode", ""), error=result.get("error", ""))
        return result

    def rewrite(self, trace_id: str, note: str, setup: dict | None = None,
                step: Callable[[str], None] | None = None) -> dict:
        """"Rewrite with a note": agent 2 writes a new version of a waiting or rejected draft, following the person's
        note (filtered like the email before the LLM sees it). Returns a new result (schemas.RESULT) with
        "rewritten": {"version", "note"}; the draft then waits for a decision again. At most 3 rewrites per email."""
        self._same_code()
        self._modes(setup or {})
        return broker.rewrite(trace_id, note, setup or {}, self.folder, step)

    def add_to_calendar(self, trace_id: str, title: str, start: str, end: str, location: str = "",
                        setup: dict | None = None, online: bool = False, attendees: list[str] | None = None) -> dict:
        """Adds the meeting from an invite to the calendar, as the person left it (start and end like
        2026-12-08T10:00, in the calendar's own time zone). online adds a Google Meet link; attendees (addresses the
        person kept or typed) get Google's invite email. App code, outside the sandbox, after a person clicked "Add to
        calendar": the agents have no way to call it. Demo mode adds it to the demo calendar only, with a made-up link
        and no invites. Returns {"created", "event_id", "link", "mode", "start", "end", "title", "meet_link",
        "attendees", "invites_sent", "audit": [rows written, ids only], "error"}."""
        self._same_code()
        self._modes(setup or {})
        run = self.db.one("SELECT id, email_id FROM runs WHERE thread_key = ? ORDER BY id DESC LIMIT 1", (trace_id,))
        if not run:
            raise broker.AgentError("There is no agent run with that id.")
        title = (title or "").strip()[:200] or "Meeting"
        subject = self.db.value("SELECT subject FROM emails WHERE id = ?", (run["email_id"],)) or ""
        guests = []                                           # checked like CC: real addresses only, at most 20
        for addr in attendees or []:
            addr = str(addr).strip().lower()
            if not addr:
                continue
            if not broker.ADDRESS.fullmatch(addr):
                raise broker.AgentError(f"“{addr[:80]}” is not an email address.")
            if addr not in guests and addr not in ingest.own_addresses(self.db):
                guests.append(addr)
        if len(guests) > 20:
            raise broker.AgentError("At most 20 people can be invited from here.")
        try:
            door = mcp_hub.calendar_for(self.db, run["email_id"])   # a test email never reaches the real calendar
            result = mcp_hub.get(self.folder).call(door, "create_event", {
                "title": title, "start": start, "end": end, "location": (location or "")[:300],
                "description": f"Added from the email: {subject}"[:1000], "online": bool(online),
                "attendees": guests})
        except Exception as exc:
            result = {"created": False, "reason": str(exc)[:300]}
        audit = []
        if result.get("created"):
            with self.db.tx() as con:
                row = con.execute("INSERT INTO calendar_events (email_id, run_id, event_id, title, starts_at, ends_at,"
                                  " location, mode, created_at, meet_link, attendees, invites_sent, time_zone) "
                                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                  (run["email_id"], run["id"], result.get("event_id", ""), title, result.get("start"),
                                   result.get("end"), location or "", result.get("mode", ""), database.now(),
                                   result.get("meet_link", ""), json.dumps(result.get("attendees") or []),
                                   int(bool(result.get("invites_sent"))), result.get("time_zone", ""))).lastrowid
            audit.append({"db": "raw.sqlite", "table": "calendar_events", "key": "id", "id": row,
                          "label": "the event added to the calendar: its time, Meet link, who was invited and the "
                                   "calendar's event id"})
        trace.write(self.folder, trace_id, run["email_id"], "calendar", "calendar:create_event", by="app",
                    ok=bool(result.get("created")), mode=result.get("mode", ""), error=result.get("reason", ""),
                    rows=[{k: v for k, v in r.items() if k != "label"} for r in audit])
        return {"created": bool(result.get("created")), "event_id": result.get("event_id", ""),
                "link": result.get("link", ""), "mode": result.get("mode", ""), "start": result.get("start", start),
                "end": result.get("end", end), "title": title, "meet_link": result.get("meet_link", ""),
                "attendees": result.get("attendees") or [], "invites_sent": bool(result.get("invites_sent")),
                "note": result.get("note", ""), "audit": audit, "error": result.get("reason", "")}

    def set_hide_rules(self, rules: dict) -> None:
        """Saves the "Hide personal details" switch and the Always/Never hide lists where the import and the live
        sync read them. Each email is filtered once, when it is stored, so a change only affects emails stored after
        it."""
        keep = {"enabled": bool(rules.get("enabled", True)), "always": list(rules.get("always") or []),
                "never": list(rules.get("never") or [])}
        if ingest.hide_rules(self.db) != keep:
            self.db.set_setting(ingest.RULES_KEY, json.dumps(keep))

    def _modes(self, setup: dict) -> None:
        if "redaction" in setup:
            self.set_hide_rules(setup["redaction"])
        hub = mcp_hub.get(self.folder)
        for which in ("gmail", "calendar"):
            hub.set_mode(which, "real" if (setup.get(which) or {}).get("mode") == "real" else "demo")

    # --- loading emails ---------------------------------------------------------------------------------------------
    def load_file(self, name: str, path: Path, progress: Callable[[str, int, int], None] | None = None,
                  max_pairs: int = config.MAX_PAIRS) -> dict:
        """Reads an uploaded file (the Enron archive, or .json/.csv/.mbox/.eml) into the database: 90% stored and
        embedded, 10% held back. Returns {"file", "emails", "stored", "held_back", "with_reply", "model"}."""
        emails = ingest.read_file(name, Path(path), max_pairs, progress)
        return ingest.ingest(self.db, emails, name, progress)

    def held_back(self, limit: int = 50, offset: int = 0) -> list[dict]:
        """Held-back emails, to play the part of new mail. Each has db_id; pass the dict to process() unchanged."""
        rows = self.db.all(
            "SELECT e.id, e.to_addr, e.subject, e.body, e.received_at, c.name, c.address FROM emails e "
            "LEFT JOIN contacts c ON c.id = e.from_contact_id WHERE e.split = 'held_back' AND e.source = 'upload' "
            "ORDER BY e.id LIMIT ? OFFSET ?", (limit, offset))
        return [{"id": r["id"], "db_id": r["id"], "from_name": r["name"] or "", "from_addr": r["address"] or "",
                 "to": r["to_addr"] or "me", "subject": r["subject"] or "", "body": r["body"] or "",
                 "received": r["received_at"] or ""} for r in rows]

    def dataset(self) -> dict:
        one = self.db.value
        return {"emails": one("SELECT count(*) FROM emails"),
                "stored": one("SELECT count(*) FROM emails WHERE split = 'knowledge'"),
                "held_back": one("SELECT count(*) FROM emails WHERE split = 'held_back'"),
                "with_reply": one("SELECT count(DISTINCT email_id) FROM replies"),
                "embedded": one("SELECT count(*) FROM embeddings"),
                "agent_replies": one("SELECT count(*) FROM replies WHERE author != 'human'")}

    # --- data protection --------------------------------------------------------------------------------------------
    def forget_contact(self, address: str) -> dict:
        return retention.forget_contact(self.db, address)

    def apply_retention(self, days: int) -> dict:
        return retention.apply_retention(self.db, days)

    # --- monitoring -------------------------------------------------------------------------------------------------
    def monitoring(self) -> dict:
        """Runs, errors, retries, tokens, average and p95 seconds per run and per step (from trace.jsonl)."""
        return trace.stats(self.folder)

    def trace(self, trace_id: str | None = None, limit: int = 2000) -> list[dict]:
        """Lines of trace.jsonl, oldest first: one run's when trace_id is given, else the latest of all runs."""
        return trace.read(self.folder, trace_id, limit)

    # --- health checks (Setup tab Test buttons) ---------------------------------------------------------------------
    def check_embedding(self) -> tuple[bool, str]:
        return embedder.check()

    def check_redaction(self) -> tuple[bool, str]:
        return redaction.check()

    def check_sandbox(self) -> tuple[str, str]:
        state = sandbox.level(refresh=True)
        return state["state"], state["detail"]

    def check_llm(self, setup: dict) -> tuple[bool, str]:
        return llm.check(setup.get("llm", {}), setup.get("llm", {}).get("api_key", ""))

    def check_database_mcp(self) -> tuple[bool, str]:
        try:
            hub = mcp_hub.get(self.folder)
            tools = hub.tools("database")
            counts = hub.call("database", "count_emails")
        except Exception as exc:
            return False, f"The Database MCP server did not answer: {exc}"
        demo, live = counts.get("demo") or {}, counts.get("live") or {}
        return True, (f"The Database MCP answered over the MCP protocol. Tools: {', '.join(tools)}. Through a "
                      f"read-only connection (filtered copies only) it sees Enron Demo Mode: "
                      f"{demo.get('knowledge', 0):,} stored emails ({demo.get('with_reply', 0):,} with a reply, "
                      f"{demo.get('embedded', 0):,} embedded) and {demo.get('held_back', 0):,} held back as new mail; "
                      f"Live Mode: {live.get('knowledge', 0):,} stored emails ({live.get('with_reply', 0):,} with a "
                      f"reply, {live.get('embedded', 0):,} embedded) and {live.get('held_back', 0):,} new. "
                      "Each mode is only answered from its own emails.")

    def check_demo_mcp(self, which: str) -> tuple[bool, str]:
        """The demo mailbox or demo calendar that Enron Demo Mode always uses, even while Google is signed in."""
        name = mcp_hub.DEMO_DOORS[which]
        try:
            tools = mcp_hub.get(self.folder).tools(name)
        except Exception as exc:
            return False, f"The demo {config.SERVER_NAMES[which]} did not answer: {exc}"
        return True, (f"The {config.SERVER_NAMES[which]} answered in demo mode. Tools: {', '.join(tools)}. "
                      "Enron Demo Mode always uses it, even while Google is signed in, so nothing from a demo email "
                      "reaches your real " + ("Gmail." if which == "gmail" else "Google Calendar."))

    def check_mcp(self, which: str, setup: dict | None = None) -> tuple[bool, str]:
        """which: "gmail" | "calendar". With setup, the server is first switched to the mode the setup asks for
        (demo or real), so the answer describes the server that runs will really use."""
        try:
            if setup is not None:
                self._modes(setup)
            hub = mcp_hub.get(self.folder)
            tools = hub.tools(which)
        except Exception as exc:
            return False, f"The {config.SERVER_NAMES[which]} did not answer: {exc}"
        mode = hub.modes[which]
        return True, (f"The {config.SERVER_NAMES[which]} answered in {mode} mode. Tools: {', '.join(tools)}."
                      + (" Only the app may send a saved draft, after a person clicks Approve and send." if which == "gmail" else " Only the app may add an event, after a person clicks Add to calendar."))

    # --- Continue with ChatGPT: run on the person's ChatGPT plan instead of an API key -------------------------------
    def chatgpt_sign_in(self) -> dict:
        """Opens the ChatGPT sign-in in the browser and waits (up to 5 minutes). Returns chatgpt_status()."""
        from . import chatgpt_auth
        return chatgpt_auth.sign_in()

    def chatgpt_sign_out(self) -> dict:
        from . import chatgpt_auth
        return chatgpt_auth.sign_out()

    def chatgpt_models(self) -> list[str]:
        """The models the signed-in ChatGPT plan offers ([] if it cannot be read)."""
        from . import chatgpt_auth
        try:
            return chatgpt_auth.models(chatgpt_auth.access_token())
        except Exception:
            return []

    def chatgpt_status(self) -> dict:
        """{"signed_in", "email", "plan_usage", "since", "manage_usage_url"}"""
        from . import chatgpt_auth
        return chatgpt_auth.status()

    def connect_google(self, which: str, client_file: Path) -> dict:
        """Opens the Google sign-in in the browser for "gmail", "calendar" or "both".
        Returns {"where", "connected", "missing"} (see google_api.sign_in)."""
        from . import google_api
        return google_api.sign_in(which, Path(client_file))

    # --- the two local models: downloaded once, only after a person says yes --------------------------------------
    def model_status(self) -> dict:
        from . import model_setup
        return model_setup.status()

    def download_model(self, which: str, on_change=lambda: None) -> dict:
        from . import model_setup
        return model_setup.download(which, on_change)

    # --- full reset ----------------------------------------------------------------------------------------------
    def plan_reset(self, sign_out: bool = False) -> dict:
        """What a full reset would delete and keep (for the confirmation dialog). Changes nothing."""
        from . import reset
        return reset.plan(self.folder, sign_out)

    def full_reset(self, sign_out: bool = False) -> dict:
        """Deletes every stored email and everything made from them, then makes empty databases. The models stay;
        settings and sign-ins stay unless sign_out. Call only with no agent run going."""
        from . import reset
        return reset.full_reset(self.folder, sign_out, stop_live=self.stop_live)

    # --- real Gmail: the one-time import and new emails live -----------------------------------------------------
    def estimate_import(self, setup: dict, months: int, replied_only: bool) -> dict:
        """{"count", "first", "last"} of the emails a one-time import would bring in (for the person to approve)."""
        from . import gmail_live
        return gmail_live.estimate(months, replied_only)

    def run_import(self, setup: dict, months: int, replied_only: bool, progress=None) -> dict:
        """The approved one-time import: past emails and the person's replies, filtered and embedded here."""
        from . import gmail_live
        if "redaction" in setup:
            self.set_hide_rules(setup["redaction"])
        return gmail_live.run_import(self.db, months, replied_only, progress)

    def start_live(self, setup: dict, on_new: Callable[[dict], None],
                   on_answered: Callable[[str, dict], None] | None = None) -> dict:
        """Starts the live Gmail sync (watch + Pub/Sub pull + history.list). on_new(email) gets each new email,
        already stored, filtered and embedded; pass it to process() unchanged. on_answered(email_id, info) is called
        when the person answered an email by hand in Gmail: its waiting draft is closed and info = {note,
        closed_drafts, saved_rows}. Returns live_status()."""
        from . import gmail_live
        if "redaction" in setup:
            self.set_hide_rules(setup["redaction"])
        self.stop_live()
        g = setup.get("gmail") or {}
        sync = gmail_live.LiveSync(self.db, on_new, g.get("pubsub_topic", ""), g.get("pubsub_subscription", ""),
                                    on_answered=on_answered)
        _live[self.folder] = sync
        sync.start()
        return sync.status()

    def stop_live(self) -> None:
        sync = _live.pop(self.folder, None)
        if sync:
            sync.stop()

    def sync_live_now(self) -> list[str]:
        sync = _live.get(self.folder)
        return sync.sync("asked") if sync else []

    def live_status(self) -> dict:
        sync = _live.get(self.folder)
        return sync.status() if sync else {"state": "off", "detail": "Live Gmail sync is not running."}

    def close(self) -> None:
        self.stop_live()
        mcp_hub.forget(self.folder)
        database.forget(self.folder)
