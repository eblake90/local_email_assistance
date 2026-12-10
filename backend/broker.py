"""The gatekeeper (broker): the only way anything gets in or out of the agent sandbox.

The main app starts one sandboxed agent process per email and answers its requests over a pipe. For every request
the broker decides: is this on the allowlist? If yes it makes the call itself and hands back the result. If no, it
refuses, and the refusal is logged and shown in Agent monitoring.

    LLM calls     only the two LLM steps (identify, write) may ask; the broker adds the API key, switches provider
                  storage off, checks that no known personal detail is in the prompt, and checks the JSON answer.
    MCP calls     each fixed step may call only its own tool (config.ALLOWED_MCP). The broker sets the arguments
                  that matter itself: which email, which thread, and for a draft the recipient and the approved text.
    Checkpoints   saved to and read from SQLite for this run's thread only.

Hide personal details: each email was filtered ONCE, when it arrived (backend/ingest.py): its filtered copy, with
numbered markers such as <PERSON_1>, is what Fetch email reads through the Database MCP, and its marker key stays in
raw.sqlite. There is no second filter here. The broker loads that key to put the real values back into the draft
before a person sees it, and takes one cheap look (no language model) at every prompt for a real value from the key;
anything found is logged, never sent silently.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from . import attachments, config, ingest, llm, mcp_hub, recipients, sandbox, schemas, trace
from . import db as database

MAX_LLM_CALLS = 8            # per run; a normal run needs 2 to 4
MAX_MCP_CALLS = 16
MAX_BLOB = 4_000_000
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ADDRESS = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


class Refusal(Exception):
    """A request from the sandbox that is not allowed."""


class AgentError(RuntimeError):
    """The agent process failed or broke the protocol."""


class Session:
    """One agent process and everything the broker knows about its run."""

    def __init__(self, folder: Path, setup: dict, thread: str, email_id: str,
                 step: Callable[[str], None] | None = None, approved: dict | None = None,
                 files: list[dict] | None = None) -> None:
        self.folder, self.setup, self.thread, self.email_id = folder, setup, thread, email_id
        self.db = database.get(folder)
        self.hub = mcp_hub.get(folder)
        self.step_cb = step or (lambda _t: None)
        self.approved = approved             # set only after a person approved: {"to", "cc", "subject", "body"}
        self.files = files or []             # files the person added: memory only, never sent into the sandbox
        self.map = ingest.marker_map(self.db, email_id)   # this email's markers, from its key in raw.sqlite
        self.email: dict | None = None       # the filtered email, as the Database MCP gave it
        self.leaked: list[str] = []          # markers whose real value was seen in a prompt (should stay empty)
        self.matches: list[dict] = []
        self.calls: list[dict] = []          # every request, allowed or not (shown in Agent monitoring)
        self.usage: list[dict] = []
        self.steps: list[dict] = []
        self.llm_calls = self.mcp_calls = 0

    # --- bookkeeping ------------------------------------------------------------------------------------------------
    def note(self, kind: str, target: str, tool: str, agent: str, allowed: bool, reason: str, **extra) -> None:
        self.calls.append({"kind": kind, "target": target, "tool": tool, "agent": agent, "allowed": allowed,
                           "reason": reason})
        trace.write(self.folder, self.thread, self.email_id,
                    "refused" if not allowed else "llm" if kind == "openai" else kind,
                    f"{target}:{tool}" if tool else target, by=agent, ok=allowed, why=reason, **extra)

    # --- one request from the sandbox -------------------------------------------------------------------------------
    def handle(self, op: str, m: dict):
        if op == "step":
            name, text, ms = str(m.get("name", ""))[:40], str(m.get("text", ""))[:300], int(m.get("ms") or 0)
            self.steps.append({"name": name, "ms": ms})
            trace.write(self.folder, self.thread, self.email_id, "step", name, ms=ms)
            self.step_cb(self.map.restore(text))
            return None
        if op == "llm":
            return self.llm(m)
        if op == "mcp":
            return self.mcp(m)
        if op == "ckpt_put":
            return self.ckpt_put(m)
        if op == "ckpt_writes":
            return self.ckpt_writes(m)
        if op == "ckpt_get":
            return self.ckpt_get(m)
        self.note("other", "broker", str(op)[:40], "agent process", False, "not a request the broker knows")
        raise Refusal(f"'{op}' is not something the agent may ask for")

    def llm(self, m: dict) -> dict:
        agent, name = str(m.get("agent", "")), llm.provider_name(self.setup.get("llm", {}))
        if agent not in config.LLM_AGENTS or m.get("schema") != agent:
            self.note("openai", name, "chat", agent[:40], False, "only the identify and write agents may ask the LLM")
            raise Refusal("this step may not call the LLM")
        self.llm_calls += 1
        if self.llm_calls > MAX_LLM_CALLS:
            self.note("openai", name, "chat", agent, False, f"more than {MAX_LLM_CALLS} LLM calls in one run")
            raise Refusal("too many LLM calls in one run")
        messages = []
        for item in (m.get("messages") or [])[:6]:
            role = item.get("role") if item.get("role") in ("system", "user", "assistant") else "user"
            messages.append({"role": role, "content": str(item.get("content", ""))[:60000]})
        leaked = sorted({x for msg in messages for x in self.map.leaks(msg["content"])})
        if leaked:       # should not happen: the email was filtered when it was stored. Logged, not blocked.
            self.leaked = sorted(set(self.leaked) | set(leaked))
            trace.write(self.folder, self.thread, self.email_id, "leak_check", agent, ok=False, markers=leaked)
        key = self.setup.get("llm", {}).get("api_key", "")
        answer, used = llm.ask(self.setup.get("llm", {}), key, messages, agent)   # API key or the ChatGPT plan
        wrong = schemas.problems(answer, schemas.BY_NAME[agent])
        self.usage.append({"agent": agent, "model": used["model"], "input_tokens": used["input_tokens"],
                           "output_tokens": used["output_tokens"], "seconds": used["seconds"],
                           "retries": used["retries"], "billing": used.get("billing", "api_key"),   # chatgpt_plan: no API cost
                           "effort": used.get("effort", "")})
        self.note("openai", name, "chat", agent, True,
                  f"{used['input_tokens']} tokens in, {used['output_tokens']} out"
                  + (", personal details hidden" if self.map.on else ", personal details NOT hidden")
                  + ("" if not wrong else "; answer did not fit the shape"),
                  input_tokens=used["input_tokens"], output_tokens=used["output_tokens"], seconds=used["seconds"],
                  retries=used["retries"], model=used["model"], hidden=self.map.on, billing=used.get("billing", ""),
                  effort=used.get("effort", ""))
        return answer

    def mcp(self, m: dict) -> dict:
        step, server, tool = str(m.get("step", "")), str(m.get("server", "")), str(m.get("tool", ""))
        target = config.SERVER_NAMES.get(server, server[:40] or "unknown")
        asked = m.get("args") if isinstance(m.get("args"), dict) else {}
        try:
            if tool in config.APP_ONLY_TOOLS:
                raise Refusal(config.APP_ONLY_TOOLS[tool])
            if (server, tool) not in config.ALLOWED_MCP.get(step, []):
                raise Refusal(f"the step '{step[:40]}' may not use {tool[:40]}")
            self.mcp_calls += 1
            if self.mcp_calls > MAX_MCP_CALLS:
                raise Refusal(f"more than {MAX_MCP_CALLS} MCP calls in one run")
            args = self.fixed_args(server, tool, asked)
        except Refusal as no:
            self.note("mcp", target, tool[:40], step[:40], False, str(no))
            raise
        started = time.perf_counter()
        door = mcp_hub.door_for(self.db, self.email_id, server)   # test emails: demo Gmail and demo calendar
        result = self.hub.call(door, tool, args)
        ms = int((time.perf_counter() - started) * 1000)
        extra = {"windows": [len(m.get("thread") or []) for m in result.get("matches", [])]} \
            if tool == "search_similar" else {}
        self.note("mcp", target, tool, step, True, self.describe(tool, result), ms=ms, **extra)
        if tool == "get_email" and result.get("found"):
            self.email = result
        elif tool == "search_similar":
            self.matches = result.get("matches", [])
        elif tool == "create_draft":
            return {"saved": bool(result.get("saved")), "draft_id": result.get("draft_id", ""),
                    "where": result.get("where", "")}
        return result

    def fixed_args(self, server: str, tool: str, asked: dict) -> dict:
        """The arguments the broker really uses. What the sandbox asked for only counts where it is harmless."""
        text = lambda key, limit: self.map.restore(str(asked.get(key, "")))[:limit]   # noqa: E731
        number = lambda key, low, high, default: max(low, min(int(asked.get(key) or default), high))  # noqa: E731
        if tool == "get_email":
            return {"email_id": self.email_id}             # only this run's email, whatever was asked
        if tool == "get_thread_history":
            if not self.email:
                raise Refusal("the email has not been fetched yet")
            return {"thread_id": self.email.get("thread_id", ""), "limit": number("limit", 1, config.HISTORY_LIMIT, 5),
                    "exclude_email_id": self.email_id}
        if tool == "search_similar":
            return {"email_id": self.email_id, "k": number("k", 1, config.TOP_K, config.TOP_K)}
        if tool == "get_memory":
            return {"email_id": self.email_id}
        if tool == "find_free_slots":
            return {"from_day": str(asked.get("from_day", ""))[:10], "days": number("days", 1, 14, 5),
                    "minutes": number("minutes", 15, 240, 30), "limit": number("limit", 1, 5, 3)}
        if tool == "check_time":
            clock = lambda key: str(asked.get(key, ""))[:5] if CLOCK.match(str(asked.get(key, ""))[:5]) else ""  # noqa: E731
            day = str(asked.get("day", ""))[:10]
            if not DAY.match(day):
                raise Refusal("check_time needs a date like 2026-12-08")
            return {"day": day, "start": clock("start"), "end": clock("end")}
        if tool == "propose_event":
            return {"title": text("title", 120), "start": str(asked.get("start", ""))[:16],
                    "minutes": number("minutes", 15, 240, 30)}
        if tool == "create_draft":
            if not self.approved:
                raise Refusal("no person has approved a draft for this email")
            args = {"to": self.approved["to"], "cc": ", ".join(self.approved.get("cc") or []),
                    "subject": self.approved["subject"], "body": self.approved["body"], "in_reply_to": self.email_id}
            if self.files:                   # straight from the app's memory to the Gmail MCP; never logged
                args["attachments"] = [{"name": f["name"], "type": f["type"],
                                        "data": base64.b64encode(f["data"]).decode()} for f in self.files]
            return args
        raise Refusal(f"{tool} has no rule for its arguments")

    @staticmethod
    def describe(tool: str, result: dict) -> str:
        if tool == "get_email":
            return "the filtered copy made when the email arrived" if result.get("found") else "email not found"
        if tool == "search_similar":
            found = result.get("matches", [])
            return (f"{len(found)} past conversations (one match each), "
                    f"{sum(len(m.get('thread') or [m]) for m in found)} filtered emails in all; "
                    f"searched with: {result.get('searched_with', 'this email')}")
        if tool == "get_thread_history":
            return f"{len(result.get('history', []))} earlier emails of the conversation"
        if tool == "get_memory":
            return f"{sum(len(v) for v in result.values() if isinstance(v, list))} memory items"
        if tool == "find_free_slots":
            return f"{len(result.get('slots', []))} free times"
        if tool == "create_draft":
            return "approved text saved as a draft; recipient set by the broker"
        if tool == "propose_event":
            return "a meeting was described; nothing was added to the calendar"
        if tool == "check_time":
            return f"{len(result.get('clash', []))} clash(es) in the calendar at that time; nothing was added"
        return "ok"

    # --- short-term memory: LangGraph checkpoints, this run's thread only -----------------------------------------------
    def ckpt_put(self, m: dict) -> None:
        blob = base64.b64decode(str(m.get("blob", "")))
        if len(blob) > MAX_BLOB:
            raise Refusal("checkpoint too large")
        with self.db.tx() as con:
            con.execute("INSERT OR REPLACE INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, "
                        "parent_checkpoint_id, type, checkpoint, metadata) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (self.thread, str(m.get("ns", "")), str(m["checkpoint_id"]), str(m.get("parent_id") or "") or None,
                         str(m.get("type", "")), blob, str(m.get("metadata", "{}")).encode("utf-8")))

    def ckpt_writes(self, m: dict) -> None:
        with self.db.tx() as con:
            for w in (m.get("writes") or [])[:200]:
                blob = base64.b64decode(str(w.get("blob", "")))
                if len(blob) > MAX_BLOB:
                    raise Refusal("checkpoint write too large")
                idx = int(w.get("idx", 0))
                con.execute(("INSERT OR REPLACE" if idx < 0 else "INSERT OR IGNORE") +
                            " INTO writes (thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel,"
                            " type, value) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (self.thread, str(m.get("ns", "")), str(m["checkpoint_id"]), str(m.get("task_id", "")),
                             str(m.get("task_path", "")), idx, str(w.get("channel", "")), str(w.get("type", "")), blob))

    def ckpt_get(self, m: dict) -> dict | None:
        ns, wanted = str(m.get("ns", "")), str(m.get("checkpoint_id") or "")
        sql = ("SELECT checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata FROM checkpoints "
               "WHERE thread_id = ? AND checkpoint_ns = ? ")
        row = self.db.one(sql + ("AND checkpoint_id = ?" if wanted else "ORDER BY checkpoint_id DESC LIMIT 1"),
                          (self.thread, ns, wanted) if wanted else (self.thread, ns))
        if not row:
            return None
        writes = self.db.all("SELECT task_id, channel, type, value FROM writes WHERE thread_id = ? AND "
                             "checkpoint_ns = ? AND checkpoint_id = ? ORDER BY task_id, idx",
                             (self.thread, ns, row["checkpoint_id"]))
        b64 = lambda b: base64.b64encode(b or b"").decode("ascii")   # noqa: E731
        return {"checkpoint_id": row["checkpoint_id"], "parent_id": row["parent_checkpoint_id"] or "",
                "type": row["type"], "blob": b64(row["checkpoint"]),
                "metadata": (row["metadata"] or b"{}").decode("utf-8"),
                "writes": [{"task_id": w["task_id"], "channel": w["channel"], "type": w["type"],
                            "blob": b64(w["value"])} for w in writes]}

    # --- running the process ----------------------------------------------------------------------------------------
    def serve(self, job: dict) -> dict:
        """Starts the sandboxed process, answers its requests until it is done, and returns its last message."""
        proc = sandbox.start()
        timed_out = threading.Event()

        def stop():
            timed_out.set()
            proc.kill()
        timer = threading.Timer(config.RUN_TIMEOUT, stop)
        timer.daemon = True
        timer.start()
        try:
            proc.stdin.write(json.dumps(job) + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                if len(line) > 3 * MAX_BLOB:
                    raise AgentError("The agent process sent an oversized message.")
                try:
                    m = json.loads(line)
                    op = m["op"]
                except (ValueError, KeyError, TypeError):
                    raise AgentError("The agent process sent something that is not a valid request.") from None
                if op == "done":
                    return m
                if op == "failed":
                    raise AgentError(self.map.restore(str(m.get("error", "the agent failed")))[:500])
                try:
                    reply = {"id": m.get("id"), "ok": True, "data": self.handle(op, m)}
                except Refusal as no:
                    reply = {"id": m.get("id"), "ok": False, "error": f"refused: {no}"}
                except mcp_hub.McpError as exc:
                    reply = {"id": m.get("id"), "ok": False, "error": str(exc)[:300]}
                proc.stdin.write(json.dumps(reply, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            if timed_out.is_set():
                raise AgentError(f"The agent run took longer than {config.RUN_TIMEOUT} seconds and was stopped.")
            raise AgentError("The agent process stopped early. " + proc.error_text().strip()[-400:])
        except BrokenPipeError:
            raise AgentError("The agent process stopped early. " + proc.error_text().strip()[-400:]) from None
        finally:
            timer.cancel()
            proc.kill()
            proc.wait()
            proc.close()


def _event(event: dict | None, restore, attendees: list[dict] | None = None) -> dict | None:
    """The meeting the email invites to, for the "Add to calendar" card; markers are put back like in the draft.
    attendees are chosen by code from the people on the email (never by the LLM), like the CC suggestions."""
    if not event or not event.get("found"):
        return None
    day, start, end = (str(event.get(k, "")) for k in ("date", "start", "end"))
    return {"title": restore(str(event.get("title", "")))[:200] or "Meeting",
            "date": day if DAY.match(day) else "", "start": start if CLOCK.match(start) else "",
            "end": end if CLOCK.match(end) else "", "location": restore(str(event.get("location", "")))[:300],
            "timezone_note": restore(str(event.get("timezone_note", "")))[:80],
            "time_known": bool(CLOCK.match(start)), "checked": bool(event.get("checked")),
            "clash": [{"start": str(c.get("start", "")), "end": str(c.get("end", ""))}
                      for c in (event.get("clash") or [])[:10]],
            "mode": str(event.get("mode", "")), "online": bool(event.get("online")),
            "attendees": attendees or []}


def _one_meeting(result: dict) -> None:
    """One meeting, one box. When the email invites to a meeting but gives no clear time, the free time found for it
    fills the empty date and times of that same meeting (marked time_suggested) instead of showing a second,
    separate suggestion. A suggestion stays separate only when the invite has its own time (e.g. it clashes)."""
    event, follow = result.get("event"), result.get("follow_up")
    if not event or not follow or event.get("time_known") or not (follow.get("start") and follow.get("end")):
        return
    event.update(date=follow["start"][:10], start=follow["start"][11:16], end=follow["end"][11:16],
                 time_suggested=True, checked=True, clash=[])
    result["follow_up"] = None


def _attendees(db, email_id: str, to_addr: str, cc_suggestions: list[dict]) -> list[dict]:
    """Who to invite: the sender and everyone already on the conversation pre-ticked, the usual people as one-tap
    suggestions. The same people as the reply's To and CC, so the LLM never picks an address."""
    if not to_addr:
        return []
    name = db.value("SELECT c.name FROM emails e JOIN contacts c ON c.id = e.from_contact_id WHERE e.id = ?",
                    (email_id,)) or ""
    return [{"addr": to_addr, "name": name, "reason": "wrote this email", "prefill": True}] + \
        [dict(s) for s in cc_suggestions if s.get("addr") != to_addr]


# --- a whole run, start to "waiting for a person" -----------------------------------------------------------------------
def run(email: dict, step: Callable[[str], None] | None, setup: dict, folder: Path | None = None) -> dict:
    """Runs the agent flow for one email until it is filed or waiting for approval. Returns the result (schemas.RESULT)."""
    folder = Path(folder or config.data_dir())
    db = database.get(folder)
    email_id = email.get("db_id") if email.get("db_id") and db.one("SELECT 1 FROM emails WHERE id = ?",
                                                                    (email.get("db_id"),)) else None
    if not email_id:                            # filtered once, here, with the switch and lists as they are now
        email_id = ingest.add_incoming(db, {k: v for k, v in email.items() if k != "id"},
                                       rules=setup.get("redaction"))
    ingest.embed_new(db, email_id)              # the embed script: the new email's vector is stored before the agent runs
    stored = db.one("SELECT redaction_on, redaction_why FROM emails_filtered WHERE email_id = ?", (email_id,))
    redact_on = bool(stored["redaction_on"]) if stored else True
    why = (stored["redaction_why"] if stored else "") or ""
    thread = uuid.uuid4().hex[:16]
    superseded = _supersede(db, email_id)
    if superseded:                              # a newer email in the conversation: one reply for both
        trace.write(folder, thread, email_id, "run", "superseded", ok=True, older=superseded)
    with db.tx() as con:
        run_id = con.execute("INSERT INTO runs (email_id, thread_key, started_at, status, redacted) "
                             "VALUES (?, ?, ?, 'running', ?)", (email_id, thread, database.now(), int(redact_on))
                             ).lastrowid
    session = Session(folder, setup, thread, email_id, step)
    started = time.perf_counter()
    try:
        final = session.serve({"job": "start", "thread": thread, "email_id": email_id})
    except Exception as exc:
        seconds = round(time.perf_counter() - started, 3)
        db.run("UPDATE runs SET finished_at = ?, status = 'error', seconds = ? WHERE id = ?",
               (database.now(), seconds, run_id))
        trace.write(folder, thread, email_id, "run", "start", ok=False, seconds=seconds, error=type(exc).__name__)
        if isinstance(exc, llm.LLMError):
            raise
        error = AgentError(str(exc))
        error.broker = session.calls
        raise error from exc
    return _finish(db, folder, session, final, setup, thread, email_id, run_id, redact_on, why, superseded, started)


def _finish(db, folder: Path, session: "Session", final: dict, setup: dict, thread: str, email_id: str, run_id: int,
            redact_on: bool, why: str, superseded: list, started: float, version: int = 1, note: str = "",
            kind: str = "start") -> dict:
    """Turns what the sandbox handed back into the result the app shows, and records the run (and the draft, as
    version `version`; a rewrite stores the person's note with it)."""
    seconds = round(time.perf_counter() - started, 3)
    state = final.get("state") or {}
    restore = session.map.restore
    matches = session.matches or state.get("similar") or []     # a rewrite does not search again: same matches
    found = state.get("identify") or {}
    draft = state.get("draft") if final.get("waiting") else None
    to_addr, cc_suggestions = recipients.suggest(db, email_id, matches)   # code, never the LLM
    attendees = _attendees(db, email_id, to_addr, cc_suggestions)          # for Add to calendar, also code
    result = {
        "intent": restore(str(found.get("intent", ""))), "priority": found.get("priority", "normal"),
        "label": str(found.get("label", "Other")), "summary": restore(str(found.get("summary", ""))),
        "similar": [{"subject": mt.get("subject", ""), "score": float(mt.get("score", 0)),
                     "reply_snippet": (mt.get("reply") or "(no reply on record)")[:220],
                     "author": mt.get("reply_author", ""), "email_id": mt.get("email_id", "")}
                    for mt in matches],
        "draft": {"to": to_addr, "cc": [s["addr"] for s in cc_suggestions if s["prefill"]],
                  "subject": restore(str(draft.get("subject", ""))), "body": restore(str(draft.get("body", "")))}
        if draft else None,
        "cc_suggestions": cc_suggestions if draft else [],
        "attachment_expected": attachments.expected(
            (db.one("SELECT body FROM emails WHERE id = ?", (email_id,)) or {"body": ""})["body"] or "",
            restore(str(draft.get("body", ""))), draft.get("attachment")) if draft
        else {"needed": False, "why": "", "what": ""},
        "superseded": superseded,
        "event": _event(state.get("event"), restore, attendees),
        "follow_up": {"when": str(state["follow_up"].get("when", "")), "note": restore(str(state["follow_up"]["note"])),
                      "start": str(state["follow_up"].get("start", "")), "end": str(state["follow_up"].get("end", "")),
                      "title": restore(str(state["follow_up"].get("title") or
                                           (state.get("email") or {}).get("subject") or "Meeting"))[:200],
                      "by_rule": (found.get("label") == "Meetings"), "attendees": attendees}
        if draft and state.get("follow_up") else None,
        "redaction": {"on": redact_on, "why": why, "items": session.map.items, "kinds": session.map.kinds,
                      "leaks": len(session.leaked)},
        "broker": session.calls,
        "usage": {"model": (session.usage[-1]["model"] if session.usage else setup.get("llm", {}).get("model", "")),
                  "agents": session.usage},
        # extras the app may show
        "trace_id": thread, "db_id": email_id, "status": "awaiting" if draft else "filed",
        "checks": state.get("check") or {"ok": True, "problems": [], "tries": 0},
        "history": len(state.get("history") or []),
        "memory_used": {k: len(v) for k, v in (state.get("memory") or {}).items()},
        "tool_used": "suggest_follow_up" if state.get("follow_up") else "",
        "steps": session.steps, "seconds": seconds,
        "sandbox": sandbox.level()["name"],
        "warnings": ([] if redact_on else ["Personal details were NOT hidden from the LLM provider for this email "
                                           f"({why or 'hiding was off when it was stored'})."])
        + ([f"The leak check saw {len(session.leaked)} real value(s) from this email's marker key in a prompt."]
           if session.leaked else []),
    }
    _one_meeting(result)
    tokens_in = sum(u["input_tokens"] for u in session.usage)
    tokens_out = sum(u["output_tokens"] for u in session.usage)
    with db.tx() as con:
        con.execute("UPDATE runs SET finished_at = ?, status = ?, input_tokens = ?, output_tokens = ?, seconds = ? "
                    "WHERE id = ?", (database.now(), result["status"], tokens_in, tokens_out, seconds, run_id))
        for rank, mt in enumerate(matches, start=1):
            con.execute("INSERT OR REPLACE INTO run_matches (run_id, email_id, rank, score) VALUES (?, ?, ?, ?)",
                        (run_id, mt["email_id"], rank, float(mt.get("score", 0))))
        if result["draft"]:
            con.execute("INSERT INTO drafts (run_id, to_addr, subject, body, created_at, cc, version, note) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, to_addr, result["draft"]["subject"], result["draft"]["body"], database.now(),
                         json.dumps(result["draft"]["cc"]), version, note or None))
        con.execute("UPDATE emails SET sort_label = ? WHERE id = ?", (result["label"], email_id))
        con.execute("UPDATE emails_filtered SET sort_label = ? WHERE email_id = ?", (result["label"], email_id))
    trace.write(folder, thread, email_id, "run", kind, ok=True, seconds=seconds, status=result["status"], version=version,
                input_tokens=tokens_in, output_tokens=tokens_out, hidden=redact_on)
    return result


def rewrite(thread: str, note: str, setup: dict, folder: Path | None = None,
            step: Callable[[str], None] | None = None) -> dict:
    """"Rewrite with a note": agent 2 writes the draft again, following the person's note, then the run waits for a
    decision again. Works on a waiting draft and on a rejected one (which reopens). The note is the person's own
    instruction, so agent 2 follows it; it is filtered with this email's markers before it enters the sandbox.
    Every version is kept (drafts.version, drafts.note), at most config.MAX_REWRITES rewrites. Returns the new
    result (the same shape as run()) with "rewritten": {"version", "note"}."""
    folder = Path(folder or config.data_dir())
    db = database.get(folder)
    run_row = db.one("SELECT id, email_id, status FROM runs WHERE thread_key = ?", (thread,))
    if run_row and run_row["status"] == "superseded":
        raise AgentError("A newer email arrived in this conversation; its draft replaces this one.")
    if run_row and run_row["status"] == "answered_elsewhere":
        raise AgentError("Someone already answered this email in Gmail, so this draft was closed.")
    if not run_row or run_row["status"] not in ("awaiting", "rejected"):
        raise AgentError("Only a draft that is waiting for a decision, or was rejected, can be rewritten.")
    note = (note or "").strip()[:1000]
    if not note:
        raise AgentError("Write a note saying how the draft should change.")
    versions = db.value("SELECT coalesce(max(version), 1) FROM drafts WHERE run_id = ?", (run_row["id"],)) or 1
    if versions > config.MAX_REWRITES:
        raise AgentError(f"This draft was already rewritten {config.MAX_REWRITES} times. Edit it by hand instead.")
    email_id = run_row["email_id"]
    marks = ingest.marker_map(db, email_id)       # this email's own markers; new names in the note get new ones
    hidden = marks.hide(note)
    with db.tx() as con:
        ingest.add_key(con, email_id, marks.key())
        con.execute("UPDATE runs SET status = 'running' WHERE id = ?", (run_row["id"],))
    stored = db.one("SELECT redaction_on, redaction_why FROM emails_filtered WHERE email_id = ?", (email_id,))
    redact_on = bool(stored["redaction_on"]) if stored else True
    why = (stored["redaction_why"] if stored else "") or ""
    session = Session(folder, setup, thread, email_id, step)
    started = time.perf_counter()
    try:
        final = session.serve({"job": "rewrite", "thread": thread, "email_id": email_id,
                               "decision": {"action": "rewrite", "note": hidden}})
        if not final.get("waiting"):
            raise AgentError("The rewrite did not end with a new draft.")
    except Exception as exc:
        db.run("UPDATE runs SET status = ? WHERE id = ?", (run_row["status"], run_row["id"]))   # as it was
        trace.write(folder, thread, email_id, "run", "rewrite", ok=False, error=type(exc).__name__,
                    seconds=round(time.perf_counter() - started, 3))
        if isinstance(exc, (AgentError, llm.LLMError)):
            raise
        raise AgentError(str(exc)) from exc
    result = _finish(db, folder, session, final, setup, thread, email_id, run_row["id"], redact_on, why, [],
                     started, version=versions + 1, note=note, kind="rewrite")
    result["rewritten"] = {"version": versions + 1, "note": note}
    return result


def _supersede(db, email_id: str) -> list[str]:
    """A newer email arrived in a conversation that still has a draft waiting: that draft is closed (the new run sees
    the older email in the thread history and writes one reply for both). Returns the older emails' ids."""
    rows = db.all("SELECT r.id, r.email_id FROM runs r JOIN emails old ON old.id = r.email_id "
                  "JOIN emails new ON new.id = ? WHERE r.status = 'awaiting' AND r.email_id != new.id "
                  "AND old.thread_id = new.thread_id AND old.thread_id IS NOT NULL", (email_id,))
    if rows:
        with db.tx() as con:
            for r in rows:
                con.execute("UPDATE runs SET status = 'superseded', finished_at = ? WHERE id = ?",
                            (database.now(), r["id"]))
    return [r["email_id"] for r in rows]


def close_answered(db, email_id: str) -> int:
    """A person answered the email themselves (in Gmail): any draft waiting for it is closed. Returns how many."""
    with db.tx() as con:
        return con.execute("UPDATE runs SET status = 'answered_elsewhere', finished_at = ? WHERE email_id = ? AND "
                           "status = 'awaiting'", (database.now(), email_id)).rowcount


def _edited(draft, edits: dict | None) -> dict:
    """The recipients and subject a person left on the draft. Only what the person typed or ticked counts, never
    anything the LLM wrote; every address must look like one."""
    edits = edits or {}
    to = str(edits.get("to") or draft["to_addr"] or "").strip()
    cc = edits.get("cc") if edits.get("cc") is not None else json.loads(draft["cc"] or "[]")
    cc = [str(a).strip() for a in (cc.split(",") if isinstance(cc, str) else cc) if str(a).strip()]
    for addr in [a.strip() for a in to.split(",") if a.strip()] + cc:
        if not ADDRESS.fullmatch(addr):
            raise AgentError(f"“{addr[:80]}” is not an email address.")
    if not to:
        raise AgentError("The reply has no recipient.")
    subject = str(edits.get("subject") if edits.get("subject") is not None else draft["subject"] or "").strip()
    return {"to": to, "cc": list(dict.fromkeys(cc)), "subject": subject[:300]}


def resume(thread: str, action: str, final_body: str | None, setup: dict, folder: Path | None = None,
           step: Callable[[str], None] | None = None, edits: dict | None = None,
           files: list[dict] | None = None) -> dict:
    """Continues a waiting run after a person's decision. `edits` = the To, Cc and subject the person left on the
    draft; `files` = files the person added ([{name, type, data}], held in memory only). Returns what happened;
    memory is updated by the caller."""
    try:
        files = attachments.check(files) if action != "rejected" else []
    except ValueError as exc:
        raise AgentError(str(exc)) from exc
    folder = Path(folder or config.data_dir())
    db = database.get(folder)
    run_row = db.one("SELECT id, email_id, status, redacted FROM runs WHERE thread_key = ?", (thread,))
    if run_row and run_row["status"] == "superseded":
        raise AgentError("A newer email arrived in this conversation; its draft replaces this one.")
    if run_row and run_row["status"] == "answered_elsewhere":
        raise AgentError("Someone already answered this email in Gmail, so this draft was closed.")
    if not run_row or run_row["status"] != "awaiting":
        raise AgentError("This draft is not waiting for a decision (it may already have been decided).")
    draft = db.one("SELECT id, to_addr, cc, subject, body FROM drafts WHERE run_id = ? ORDER BY id DESC LIMIT 1",
                   (run_row["id"],))
    if not draft:
        raise AgentError("No draft is stored for this run.")
    if action == "rejected":
        decision, approved, text = "rejected", None, None
    else:
        text = draft["body"] if final_body is None else str(final_body)
        if not text.strip():
            raise AgentError("The reply is empty.")
        decision = "approved" if text.strip() == (draft["body"] or "").strip() else "edited"
        approved = {**_edited(draft, edits), "body": text}
    session = Session(folder, setup, thread, run_row["email_id"], step, approved, files)
    started = time.perf_counter()
    try:
        final = session.serve({"job": "resume", "thread": thread, "email_id": run_row["email_id"],
                               "decision": {"action": decision}})
    except Exception as exc:
        trace.write(folder, thread, run_row["email_id"], "run", "resume", ok=False, error=type(exc).__name__,
                    seconds=round(time.perf_counter() - started, 3))
        raise
    state = final.get("state") or {}
    status = "saved" if state.get("status") == "saved" else "rejected"
    db.run("UPDATE runs SET status = ?, finished_at = ? WHERE id = ?", (status, database.now(), run_row["id"]))
    trace.write(folder, thread, run_row["email_id"], "run", "resume", ok=True, status=status,
                seconds=round(time.perf_counter() - started, 3))
    return {"status": status, "decision": decision, "email_id": run_row["email_id"], "run_id": run_row["id"],
            "draft_id": draft["id"], "draft_body": draft["body"], "final_body": text, "final": approved,
            "attachments": attachments.described(files),
            "saved": state.get("saved") or {},
            "broker": session.calls, "steps": session.steps}
