"""Email Assistant: the app a co-worker starts.

One file starts a small web server on this computer (127.0.0.1 only) and opens the app in the browser.
Tabs: Emails, Setup, Agent monitoring, Database (read only), How it works.

The agent is backend/agent.py (LangGraph, in a sandbox); this file is the web server and the screens' state.
"""
from __future__ import annotations

import json
import os
import queue
import random
import signal
import socket
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from email import policy as email_policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import db_view
import health
from backend import config, db_schema, model_setup, sample_download, schemas, secret_store
from backend.agent import Agent
from backend.config import data_dir
from backend.db import now as now_iso

APP_NAME = "Email Assistant"


# ---------------------------------------------------------------------------------------------------------------------
# Where things live
# ---------------------------------------------------------------------------------------------------------------------
def resource_dir() -> Path:
    """Folder holding static/ and how_it_works.html (inside the executable when packaged)."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def map_file() -> Path | None:
    """The How it works map: the bundled copy in a one-file build, else system_map.html next to the app folder."""
    for p in (resource_dir() / "system_map.html", Path(__file__).resolve().parent.parent / "system_map.html"):
        if p.exists():
            return p
    return None


# ---------------------------------------------------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------------------------------------------------
def masked(key: str) -> str:
    return f"{key[:3]}…{key[-4:]}" if len(key) > 8 else ""


DEFAULT_SETUP = {
    "llm":      {"provider": "openai", "api_key": "", "model": "gpt-5.4-mini", "status": "not_connected",
                 "base_url": "",                            # empty = OpenAI; or any OpenAI-compatible address
                 "price_in": 0.75, "price_out": 4.50,    # US$ per 1M tokens (OpenAI's gpt-5.4-mini prices, Dec 2026)
                 "max_parallel": 10,                        # emails handled at once (one agent run each)
                 # "api_key" (default) or "chatgpt": run on the person's own ChatGPT plan (Continue with ChatGPT)
                 "auth": "api_key",
                 "reasoning_effort": "medium",              # low | medium | high (models that think before answering)
                 "plan_models": []},                        # what the signed-in ChatGPT plan offers (for the model list)
    # Both use the app's own MCP servers. mode: "demo" (made-up mailbox and calendar) until the person signs in with
    # Google, then "real". live = new emails arrive in seconds (Gmail watch + Pub/Sub).
    "gmail":    {"mode": "demo", "live": False, "pubsub_topic": "", "pubsub_subscription": ""},
    "calendar": {"mode": "demo"},
    "database": {"server": "built-in", "status": "ready"},
    "redaction": {"enabled": True, "tool": "Presidio",     # hide personal details before the LLM
                  "always": [], "never": []},                       # addresses or @domains: blacklist / whitelist
    "dataset":  {"file": "", "emails": 0, "stored": 0, "held_back": 0, "status": "empty"},
    "gmail_import": {"status": "none", "count": 0, "first": "", "last": "", "months": 12, "replied_only": True,
                     "done": 0, "at": ""},   # none -> estimated -> importing -> done | failed
}


class Store:
    """Everything the screens show. One lock, and every change is pushed to open browsers as an event."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.emails: dict[str, dict] = {}
        self.order: list[str] = []
        self.activity: list[dict] = []
        self.listeners: list[queue.Queue] = []
        self.cfg_path = data_dir() / "settings.json"
        self.setup = json.loads(json.dumps(DEFAULT_SETUP))
        if self.cfg_path.exists():
            try:
                for k, v in json.loads(self.cfg_path.read_text("utf-8")).items():
                    if k in self.setup and isinstance(v, dict):
                        self.setup[k].update(v)
                    elif k == "retention_days":
                        self.setup[k] = v
            except (OSError, ValueError):
                pass
        # The API key lives in the OS keychain when there is one, else in the settings file (mode 600).
        self.setup["llm"]["api_key"], self.key_store = secret_store.load(self.setup["llm"].get("api_key", ""))
        self.demo_running = False           # True while test emails are still arriving
        self.batch: Batch | None = None     # the latest Send N test emails run
        self.test_cursor = {"held": 0}      # next held-back email to send as a test email
        self.health: dict[str, dict] = {}
        llm_cfg = self.setup["llm"]                 # gpt-5.4-mini is refused on the ChatGPT plan (Codex)
        if llm_cfg.get("auth") == "chatgpt" and llm_cfg.get("model") == "gpt-5.4-mini":
            llm_cfg["model"] = "gpt-6.1-terra"
        if self.setup["gmail_import"]["status"] in ("estimated", "importing"):  # never resume without a person
            self.setup["gmail_import"]["status"] = "none"

    # --- events -------------------------------------------------------------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self.lock:
            self.listeners.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def publish(self, kind: str, data) -> None:
        with self.lock:
            for q in list(self.listeners):
                q.put((kind, data))

    # --- activity log -------------------------------------------------------------------------------------------------
    def log(self, text: str, level: str = "info", email_id: str | None = None) -> None:
        entry = {"at": now_iso(), "text": text, "level": level, "email_id": email_id}
        with self.lock:
            self.activity.insert(0, entry)
            del self.activity[200:]
        self.publish("activity", entry)

    def forget_test(self, cid: str) -> None:
        self.health.pop(cid, None)
        self.publish("health", {"id": cid, "label": health.LABELS[cid], "state": "untested", "detail": "Press Test to check it."})

    # --- settings -----------------------------------------------------------------------------------------------------
    def save_setup(self) -> None:
        on_disk = json.loads(json.dumps(self.setup))
        if self.key_store["where"] == "keychain":
            on_disk["llm"]["api_key"] = ""  # kept in the keychain, not in this file
        self.cfg_path.write_text(json.dumps(on_disk, indent=2), "utf-8")
        try:
            os.chmod(self.cfg_path, 0o600)  # only this user can read it (the key is here when there is no keychain)
        except OSError:
            pass

    def set_api_key(self, key: str) -> None:
        """Saves (or with "" removes) the OpenAI key: keychain first, the private settings file when there is none."""
        self.setup["llm"]["api_key"] = key
        self.key_store = secret_store.save(key)
        self.save_setup()

    def public_setup(self) -> dict:
        s = json.loads(json.dumps(self.setup))
        s["llm"]["api_key"] = masked(self.setup["llm"]["api_key"])
        s["llm"]["has_key"] = bool(self.setup["llm"]["api_key"])
        s["llm"]["key_store"] = self.key_store
        s["models"] = agent.model_status()
        s["dataset"]["enron"] = sample_download.status()
        s["gmail"]["live_status"] = agent.live_status()
        try:
            s["llm"]["chatgpt"] = agent.chatgpt_status()
        except Exception as exc:
            s["llm"]["chatgpt"] = {"signed_in": False, "error": str(exc)}
        return s

    # --- emails -------------------------------------------------------------------------------------------------------
    def add_email(self, email: dict, status: str = "new") -> dict:
        e = {
            "id": email.get("id") or uuid.uuid4().hex[:10],
            "from_name": email.get("from_name", ""),
            "from_addr": email.get("from_addr", ""),
            "to": email.get("to", "me"),
            "subject": email.get("subject", "(no subject)"),
            "body": email.get("body", ""),
            "received": now_iso(),
            "status": status,         # new | queued -> working -> awaiting -> sent (saved to drafts) | sent_mail (sent) | rejected
            "steps": [],
            "result": None,
            "draft": None,
            "edited": False,
            "mode": "live" if email.get("mode") == "live" else "demo",   # Emails sub-tab: Enron demo or live Gmail
        }
        if email.get("db_id"):
            e["db_id"] = email["db_id"]        # the email's row in raw.sqlite, when it is already stored
        with self.lock:
            self.emails[e["id"]] = e
            self.order.insert(0, e["id"])
        self.publish("email", e)
        inbox.mark(e["id"])
        return e

    def update_email(self, eid: str, **changes) -> dict | None:
        with self.lock:
            e = self.emails.get(eid)
            if not e:
                return None
            e.update(changes)
            snapshot = json.loads(json.dumps(e))
        self.publish("email", snapshot)
        inbox.mark(eid)
        return snapshot

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "app": APP_NAME,
                "emails": [self.emails[i] for i in self.order],
                "activity": self.activity[:60],
                "setup": self.public_setup(),
                "demo_running": self.demo_running,
                "batch": self.batch.summary() if self.batch else None,
                "runner": runner.status(),
                "agent": agent.name,
                "has_map": map_file() is not None,
                "restart_needed": agent.updated_while_running(),
                "health": [self.health.get(cid) or {"id": cid, "label": label, "state": "untested", "detail": "Press Test to check it."}
                           for cid, label in health.CHECKS],
            }


store = Store()


agent = Agent(data_dir())
agent.set_hide_rules(store.setup["redaction"])   # each email is filtered once when stored, with these rules


class Inbox:
    """Keeps the Emails tab list in raw.sqlite (table inbox), so every email stays listed after the app restarts.
    Only Full reset (Setup) removes them. One background writer saves the latest copy of each changed card through
    the agent's own database object (raw.sqlite has a single writer). The raw email text is not copied: a card whose
    email is stored gets its body back from the emails table on start, and deleting an email (retention, forget a
    sender) deletes its card with it."""

    UNFINISHED = ("new", "queued", "working")

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.dirty: list[str] = []
        self.busy = False
        threading.Thread(target=self._loop, daemon=True, name="inbox-writer").start()

    def mark(self, eid: str) -> None:
        with self.cond:
            if eid not in self.dirty:
                self.dirty.append(eid)
            self.cond.notify_all()

    def flush(self, timeout: float = 10.0) -> bool:
        """Waits until every change so far is saved (tests, and before the app stops)."""
        end = time.time() + timeout
        with self.cond:
            while self.dirty or self.busy:
                left = end - time.time()
                if left <= 0:
                    return False
                self.cond.wait(left)
        return True

    def _loop(self) -> None:
        while True:
            with self.cond:
                while not self.dirty:
                    self.cond.wait()
                todo, self.dirty, self.busy = self.dirty, [], True
            try:
                for eid in todo:
                    self._save(eid)
            finally:
                with self.cond:
                    self.busy = False
                    self.cond.notify_all()

    def _save(self, eid: str) -> None:
        with store.lock:
            e = store.emails.get(eid)
            card = json.loads(json.dumps(e)) if e else None
        if not card:
            return
        email_id = card.get("db_id") or (card.get("result") or {}).get("db_id") or None
        if email_id:
            card.pop("body", None)          # kept once, in the emails table
        try:
            agent.db.run("INSERT INTO inbox (id, email_id, card, arrived_at, updated_at) VALUES (?, ?, ?, ?, ?) "
                         "ON CONFLICT(id) DO UPDATE SET email_id = excluded.email_id, card = excluded.card, "
                         "updated_at = excluded.updated_at",
                         (eid, email_id, json.dumps(card), card.get("received", ""), now_iso()))
        except Exception as exc:   # e.g. its email was just deleted by retention; the screen keeps working
            print(f"Could not save email {eid} to the list: {exc}", file=sys.stderr)

    def restore(self) -> int:
        """Puts the saved list back on the Emails tab, newest first. An email the app was still working on when it
        stopped is marked as a problem with a Retry button. A waiting draft whose run was closed meanwhile (a newer
        email in the conversation, or answered in Gmail) shows that."""
        try:
            rows = agent.db.all("SELECT i.id, i.email_id, i.card, e.body, e.source FROM inbox i "
                                "LEFT JOIN emails e ON e.id = i.email_id ORDER BY i.arrived_at DESC, i.rowid DESC")
        except Exception as exc:
            print(f"Could not read the saved email list: {exc}", file=sys.stderr)
            return 0
        restored = []
        for row in rows:
            try:
                card = json.loads(row["card"])
            except ValueError:
                continue
            if row["email_id"]:
                card["body"] = row["body"] or ""
            card.setdefault("body", "")
            if row["email_id"]:                       # Emails sub-tab: only real Gmail mail is live
                card["mode"] = "live" if row["source"] == "gmail" else "demo"
            card.setdefault("mode", "demo")
            if card.get("status") == "rewriting":    # closed mid-rewrite: the earlier draft is still there
                run = agent.db.one("SELECT status FROM runs WHERE thread_key = ?",
                                   ((card.get("result") or {}).get("trace_id") or "",))
                card["status"] = "awaiting" if run and run["status"] == "awaiting" else "rejected"
                card["rewrite_error"] = "The app was closed while rewriting. Press Rewrite with a note again."
            elif card.get("status") in self.UNFINISHED:
                card["status"] = "error"
                card["steps"] = (card.get("steps") or []) + [
                    {"at": now_iso(), "text": "The app was closed before this email was answered. Press Retry."}]
            elif card.get("status") == "awaiting":
                run = agent.db.one("SELECT status FROM runs WHERE thread_key = ?",
                                   ((card.get("result") or {}).get("trace_id") or "",))
                closed = {"superseded": "A newer email arrived in this conversation; its draft replaces this one.",
                          "answered_elsewhere": "Answered by hand in Gmail."}
                if run and run["status"] in closed:
                    card["status"] = run["status"]
                    card.setdefault("closed_by", {"note": closed[run["status"]]})
            restored.append(card)
        with store.lock:
            for card in restored:
                if card["id"] not in store.emails:
                    store.emails[card["id"]] = card
                    store.order.append(card["id"])
        return len(restored)


inbox = Inbox()


# ---------------------------------------------------------------------------------------------------------------------
# Running the agent on one email
# ---------------------------------------------------------------------------------------------------------------------
def run_agent(eid: str, batch: Batch | None = None) -> None:
    e = store.emails.get(eid)
    if not e:
        return
    store.update_email(eid, status="working")
    store.log(f"New email from {e['from_name'] or e['from_addr']}: “{e['subject']}”", email_id=eid)

    def step(text: str) -> None:
        with store.lock:
            steps = store.emails[eid]["steps"] + [{"at": now_iso(), "text": text}]
        store.update_email(eid, steps=steps)
        store.log(text, email_id=eid)

    tokens, cost, ok = 0, 0.0, False
    try:
        result = agent.process(e, step, store.setup)   # "slow down" answers are retried in llm.py
        hidden = result.get("redaction") or {}
        store.update_email(eid, redact={"on": bool(hidden.get("on")), "why": hidden.get("why", "")})
        problems = schemas.problems(result, schemas.RESULT, "result")
        if problems:
            raise ValueError("agent result failed the schema check: " + "; ".join(problems))
        tokens, cost, retries = run_totals(result)
        if batch and retries:
            batch.add(retries=retries)
        for warning in result.get("warnings") or []:
            store.log(warning, "warn", eid)
        store.update_email(eid, status="awaiting" if result.get("draft") else "filed", result=result,
                           draft=(result.get("draft") or {}).get("body"))
        for old in result.get("superseded") or []:     # a newer email in the same conversation: one reply for both
            closed = close_by_db_id(old, "superseded", {"email_id": eid, "note": "A newer email arrived in this "
                                                        "conversation; its draft replaces this one."})
            if closed:
                store.log("A newer email arrived in this conversation, so this draft was replaced.", "info", closed)
        if result.get("draft"):
            store.log("Draft ready. Waiting for a person to approve it.", "wait", eid)
        else:
            store.log(f"No reply needed. Filed under “{result.get('label', '')}”.", "ok", eid)
        ok = True
    except Exception as exc:  # shown to the person, never swallowed
        store.update_email(eid, status="error")
        store.log(f"The agent hit a problem: {exc}", "error", eid)
    finally:
        store.publish("trace", {})   # Agent monitoring reads trace.jsonl again
        if batch:
            batch.finish(eid, ok, tokens, cost)


def rewrite_draft(eid: str, was: str, note: str) -> None:
    """Runs "Rewrite with a note" off the request thread; the card shows the new version when it is ready."""
    e = store.emails.get(eid)

    def step(text: str) -> None:
        with store.lock:
            steps = store.emails[eid]["steps"] + [{"at": now_iso(), "text": text}]
        store.update_email(eid, steps=steps)
        store.log(text, email_id=eid)

    try:
        result = agent.rewrite(e["result"]["trace_id"], note, store.setup, step)
        problems = schemas.problems(result, schemas.RESULT, "result")
        if problems:
            raise ValueError("agent result failed the schema check: " + "; ".join(problems))
        first = (e["result"] or {}).get("draft") or {}
        drafts = e.get("drafts") or [{"n": 1, "body": first.get("body", ""), "subject": first.get("subject", ""),
                                      "note": "", "at": e.get("received", "")}]
        n = result["rewritten"]["version"]
        drafts = drafts + [{"n": n, "body": result["draft"]["body"], "subject": result["draft"]["subject"],
                            "note": note.strip()[:1000], "at": now_iso()}]
        store.update_email(eid, status="awaiting", result=result, draft=result["draft"]["body"], edited=False,
                           drafts=drafts, rewrites_left=max(0, config.MAX_REWRITES - (n - 1)), reason="")
        store.log(f"Draft {result['rewritten']['version']} is ready, rewritten from your note. Waiting for a person "
                  "to approve it.", "wait", eid)
    except Exception as exc:  # the old draft stays as it was
        store.update_email(eid, status=was, rewrite_error=str(exc)[:300])
        store.log(f"The rewrite did not work: {exc}", "error", eid)
    finally:
        store.publish("trace", {})


class Runner:
    """Each email gets its own agent run on its own thread. At most `max_parallel` (Setup) run at once; the rest wait
    in a queue, so a burst of mail is answered in parallel without going past ChatGPT's rate limits."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.active = 0
        self.waiting = 0

    @staticmethod
    def limit() -> int:
        try:
            return max(1, min(50, int(store.setup["llm"].get("max_parallel") or 10)))
        except (TypeError, ValueError):
            return 10

    def status(self) -> dict:
        return {"active": self.active, "waiting": self.waiting, "limit": self.limit()}

    def submit(self, eid: str, batch: Batch | None = None) -> None:
        with self.cond:
            self.waiting += 1
        store.publish("runner", self.status())
        threading.Thread(target=self._run, args=(eid, batch), daemon=True).start()

    def _run(self, eid: str, batch: Batch | None) -> None:
        with self.cond:
            while self.active >= self.limit():
                self.cond.wait(timeout=0.5)  # also notices a new limit from Setup
            self.waiting -= 1
            self.active += 1
        store.publish("runner", self.status())
        if batch:
            batch.start(eid)
        try:
            run_agent(eid, batch)
        finally:
            with self.cond:
                self.active -= 1
                self.cond.notify_all()
            store.publish("runner", self.status())


class Batch:
    """One press of Send N test emails: counts and timings for the results panel."""

    def __init__(self, count: int, source: str) -> None:
        self.lock = threading.Lock()
        self.id = uuid.uuid4().hex[:8]
        self.count, self.source = count, source
        self.arrived = self.done = self.errors = self.retries = self.tokens = 0
        self.active = self.peak = 0
        self.cost = 0.0
        self.arrive_at: dict[str, float] = {}
        self.waits: list[float] = []   # seconds in the queue before an agent picked the email up
        self.times: list[float] = []   # seconds from arrival to draft ready (queue wait included)
        self.t0 = time.perf_counter()
        self.t_end: float | None = None
        self.sending = True
        self.stopped = False

    def arrive(self, eid: str) -> None:
        with self.lock:
            self.arrived += 1
            self.arrive_at[eid] = time.perf_counter()
        self.publish()

    def start(self, eid: str) -> None:
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.waits.append(time.perf_counter() - self.arrive_at.get(eid, time.perf_counter()))
        self.publish()

    def add(self, retries: int = 0) -> None:
        with self.lock:
            self.retries += retries
        self.publish()

    def finish(self, eid: str, ok: bool, tokens: int, cost: float) -> None:
        with self.lock:
            self.active -= 1
            self.done += 1
            if ok:
                self.times.append(time.perf_counter() - self.arrive_at.get(eid, self.t0))
            else:
                self.errors += 1
            self.tokens += tokens
            self.cost += cost
            if not self.sending and self.done >= self.arrived:
                self.t_end = time.perf_counter()
        self.publish()

    def stop_sending(self, stopped: bool = False) -> None:
        with self.lock:
            self.sending = False
            self.stopped = stopped
            if self.done >= self.arrived:
                self.t_end = time.perf_counter()
        self.publish()

    def summary(self) -> dict:
        with self.lock:
            times = sorted(self.times)
            p95 = times[min(len(times) - 1, max(0, int(round(0.95 * len(times))) - 1))] if times else None
            return {
                "id": self.id, "count": self.count, "source": self.source, "arrived": self.arrived,
                "done": self.done, "errors": self.errors, "retries": self.retries, "active": self.active,
                "peak": self.peak, "limit": Runner.limit(), "sending": self.sending, "stopped": self.stopped,
                "finished": self.t_end is not None,
                "avg": round(sum(times) / len(times), 2) if times else None,
                "p95": round(p95, 2) if p95 is not None else None,
                "slowest": round(times[-1], 2) if times else None,
                "avg_wait": round(sum(self.waits) / len(self.waits), 2) if self.waits else None,
                "tokens": self.tokens, "cost": round(self.cost, 6),
                "seconds": round((self.t_end or time.perf_counter()) - self.t0, 1),
            }

    def publish(self) -> None:
        store.publish("batch", self.summary())


runner = Runner()


def close_by_db_id(db_id: str, status: str, closed_by: dict) -> str | None:
    """Closes the app's email whose stored row is db_id, if its draft is still waiting. Returns the app's email id."""
    with store.lock:
        eid = next((k for k, v in store.emails.items() if db_id in (v.get("db_id"), k)), None)
        waiting = bool(eid) and store.emails[eid]["status"] == "awaiting"
    if waiting:
        store.update_email(eid, status=status, closed_by=closed_by)
    return eid if waiting else None


def gmail_answered(db_id: str, info: dict) -> None:
    """The person answered an email by hand in Gmail: the reply is stored as an example, the draft is closed."""
    eid = close_by_db_id(db_id, "answered_elsewhere", {"note": info.get("note", "")})
    if eid:
        store.update_email(eid, saved_rows=info.get("saved_rows") or [])
    store.log("Answered by hand in Gmail. The reply is kept as an example for later emails"
              + ("; the waiting draft was closed." if eid else "."), "info", eid)


def gmail_arrived(email: dict) -> None:
    """A new email from the live Gmail sync: already stored, filtered and embedded. The agent drafts a reply."""
    e = store.add_email(dict(email, mode="live"), status="queued")
    store.log(f"New email from Gmail: “{e['subject']}”", "info", e["id"])
    runner.submit(e["id"])


def run_gmail_import() -> None:
    """Runs the approved import in the background. The import itself is the agent's plain script: it reads Gmail,
    embeds locally and stores in the database, without the LLM."""
    gi = store.setup["gmail_import"]
    last_push = [0.0]

    def progress(done: int, total: int) -> None:
        gi.update(done=done, count=total)
        if time.time() - last_push[0] > 0.25 or done >= total:
            last_push[0] = time.time()
            store.publish("setup", store.public_setup())

    try:
        agent.run_import(store.setup, gi["months"], gi["replied_only"], progress)
        gi.update(status="done", at=now_iso())
        store.log(f"Gmail import finished: {gi['count']:,} emails embedded on this computer. "
                  "From now on only new mail is added.", "ok")
    except Exception as exc:
        gi.update(status="failed")
        store.log(f"Gmail import failed: {exc}", "error")
    store.save_setup()
    store.publish("setup", store.public_setup())


def run_totals(result: dict) -> tuple[int, float, int]:
    """(tokens, cost in US$ from the Setup prices, retries) of one run, for the test-run panel. A run on the ChatGPT
    plan has no API cost."""
    llm = store.setup["llm"]
    tokens, cost, retries = 0, 0.0, 0
    for a in (result.get("usage") or {}).get("agents") or []:
        tokens += a["input_tokens"] + a["output_tokens"]
        retries += a.get("retries", 0)
        if a.get("billing") != "chatgpt_plan":
            cost += a["input_tokens"] / 1e6 * float(llm.get("price_in") or 0) \
                + a["output_tokens"] / 1e6 * float(llm.get("price_out") or 0)
    return tokens, cost, retries


IMPORT_LOCK = threading.Lock()       # one email file import at a time
IMPORT_CANCEL = threading.Event()    # set by Cancel; the import stops at its next progress report


class ImportCancelled(Exception):
    """The person pressed Cancel during an import."""


TEST_SIZES = (1, 5, 10, 50)
STRESS_SIZE = 50  # arrives as a burst; the others arrive 0.5 to 2 seconds apart, like real mail


NO_TEST_EMAILS = ("There are no demo emails yet. Import the Enron emails in Setup first: 10% of them are held back "
                  "and arrive here as new mail.")


def next_test_emails(n: int) -> tuple[list[dict], str]:
    """The next n emails to play new mail in Enron Demo Mode: the held-back 10% of the imported file. Each copy gets
    its own id, so the same email can be sent again; the list starts over when it runs out. Empty without a file."""
    # the held-back 10% lives in SQLite; each email carries db_id so the agent finds its stored row again
    held = agent.held_back(500) if store.setup["dataset"]["status"] == "loaded" else []
    out = []
    with store.lock:
        for _ in range(n if held else 0):
            out.append(dict(held[store.test_cursor["held"] % len(held)], id=uuid.uuid4().hex[:10], mode="demo"))
            store.test_cursor["held"] += 1
    return out, "held-back 10%"


def send_test_emails(n: int) -> None:
    emails, source = next_test_emails(n)
    batch = Batch(n, source)
    store.batch = batch
    stress = n >= STRESS_SIZE
    store.log(f"{'Stress test: ' if stress else ''}sending {n} test email{'s' if n != 1 else ''} from the {source}. "
              f"Up to {Runner.limit()} are answered at once.", "ok")
    batch.publish()
    for i, sample in enumerate(emails):
        if not store.demo_running:
            break
        e = store.add_email(sample, status="queued")
        batch.arrive(e["id"])
        runner.submit(e["id"], batch)
        if i + 1 < len(emails):
            time.sleep(random.uniform(0.02, 0.15) if stress else random.uniform(0.5, 2.0))
    batch.stop_sending(stopped=batch.arrived < n)
    store.demo_running = False
    store.publish("demo", {"running": False})


# ---------------------------------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------------------------------
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                 ".ico": "image/x-icon"}
MAX_ARCHIVE = 2048 * 1024 * 1024  # the public Enron archive is about 420 MB


class Handler(BaseHTTPRequestHandler):
    server_version = "EmailAssistant/1"

    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass

    # --- guards -------------------------------------------------------------------------------------------------------
    def _host_ok(self) -> bool:
        """Only answer pages opened as localhost / 127.0.0.1 (blocks DNS-rebinding tricks from other sites)."""
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urlparse(origin).hostname in ("127.0.0.1", "localhost")

    # --- replies ------------------------------------------------------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data).encode("utf-8"))

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _body_and_files(self) -> tuple[dict, list[dict]]:
        """A JSON body, or multipart/form-data with a `json` field and one `files` part per file. Files are kept in
        memory only, for the Gmail draft; nothing here writes them anywhere."""
        kind = self.headers.get("Content-Type") or ""
        if not kind.lower().startswith("multipart/form-data"):
            return self._body(), []
        n = int(self.headers.get("Content-Length") or 0)
        if n > 26 * 1024 * 1024:
            raise ValueError("The files are too big: Gmail takes at most 25 MB per email.")
        raw = self.rfile.read(n)
        message = BytesParser(policy=email_policy.default).parsebytes(f"Content-Type: {kind}\r\n\r\n".encode() + raw)
        body, files = {}, []
        for part in message.iter_parts() if message.is_multipart() else []:
            field = part.get_param("name", header="content-disposition")
            if field == "json":
                try:
                    body = json.loads(part.get_payload(decode=True) or b"{}")
                except ValueError as exc:
                    raise ValueError("The request could not be read.") from exc
            elif field == "files":
                files.append({"name": part.get_filename() or "attachment", "type": part.get_content_type(),
                              "data": part.get_payload(decode=True) or b""})
        if sum(len(f["data"]) for f in files) > 25 * 1024 * 1024:
            raise ValueError("The files are too big: Gmail takes at most 25 MB per email.")
        return (body if isinstance(body, dict) else {}), files

    # --- GET ----------------------------------------------------------------------------------------------------------
    def do_GET(self):
        if not self._host_ok():
            return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
        path = urlparse(self.path).path
        if path == "/":
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/how-it-works":
            m = map_file()
            if not m:
                return self._send(404, b"The map is not bundled in this build.", "text/plain")
            return self._send(200, m.read_bytes(), CONTENT_TYPES[".html"])
        if path == "/api/state":
            return self._json(store.snapshot())
        if path == "/api/version":  # "" while the code on disk is the code this app started with
            return self._json({"restart_needed": agent.updated_while_running()})
        if path == "/api/events":
            return self._events()
        if path == "/api/trace":  # the one log: every step, LLM call, MCP call and refusal (never email text)
            return self._json({"records": agent.trace(limit=5000),
                               "prices": {k: store.setup["llm"][k] for k in ("price_in", "price_out")}})
        if path == "/api/db":  # Database tab: read only
            return self._json({"databases": db_view.databases(data_dir()),
                               "agent_readable": sorted(db_schema.AGENT_READABLE)})
        if path.startswith("/api/past/") and path.endswith("/raw"):  # Tab 1: a past email as it arrived, person only
            try:
                return self._json(db_view.raw_past_email(data_dir(), unquote(path[len("/api/past/"):-len("/raw")])))
            except Exception as exc:  # sqlite3 errors, shown to the person
                return self._json({"error": f"Could not read the email: {exc}"}, 400)
        if path == "/api/db/rows":
            q = parse_qs(urlparse(self.path).query)
            try:
                return self._json(db_view.rows(data_dir(), q.get("db", [""])[0], q.get("table", [""])[0],
                                               int(q.get("offset", ["0"])[0]), int(q.get("limit", ["10"])[0]),
                                               q.get("key", [""])[0], q.get("id", [""])[0]))
            except (ValueError, OSError) as exc:
                return self._json({"error": str(exc)}, 400)
            except Exception as exc:  # sqlite3 errors, shown to the person
                return self._json({"error": f"Could not read the table: {exc}"}, 400)
        return self._send(404, b"not found", "text/plain")

    def _static(self, name: str) -> None:
        root = (resource_dir() / "static").resolve()
        p = (root / name).resolve()
        if root not in p.parents or not p.is_file():
            return self._send(404, b"not found", "text/plain")
        self._send(200, p.read_bytes(), CONTENT_TYPES.get(p.suffix, "application/octet-stream"))

    def _events(self) -> None:
        """Server-sent events: the browser keeps this open and gets every change as it happens."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        q = store.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    kind, data = q.get(timeout=15)
                    msg = f"event: {kind}\ndata: {json.dumps(data)}\n\n"
                except queue.Empty:
                    msg = ": keep-alive\n\n"
                self.wfile.write(msg.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            store.unsubscribe(q)

    # --- POST ---------------------------------------------------------------------------------------------------------
    def do_POST(self):
        if not (self._host_ok() and self._origin_ok()):
            return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
        parts = urlparse(self.path).path.strip("/").split("/")

        # /api/emails/<id>/<action>
        if len(parts) == 4 and parts[:2] == ["api", "emails"]:
            try:
                body, files = self._body_and_files()
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            if files and parts[3] not in ("approve", "send"):
                return self._json({"error": "Files go on the email when it is approved or sent."}, 400)
            return self._email_action(parts[2], parts[3], body, files)
        if parts == ["api", "setup", "llm"]:
            return self._setup_llm(self._body())
        if parts == ["api", "reset"]:
            return self._reset(self._body())
        if parts == ["api", "models", "download"]:
            return self._download_model(self._body())
        if parts == ["api", "setup", "google"]:
            return self._setup_google(self._body())
        if parts == ["api", "setup", "gmail_live"]:
            return self._setup_gmail_live(self._body())
        if parts == ["api", "setup", "chatgpt"]:
            return self._setup_chatgpt(self._body())
        if parts == ["api", "setup", "redaction"]:
            return self._setup_redaction(self._body())
        if parts == ["api", "upload", "cancel"]:   # stops a running import; the stored emails stay as they were
            running = IMPORT_LOCK.locked()
            if running:
                IMPORT_CANCEL.set()
            return self._json({"ok": True, "running": running})
        if parts == ["api", "upload"]:
            return self._upload()
        if parts == ["api", "upload", "enron"]:   # downloads the public Enron archive once, then imports it
            return self._upload_enron()
        if len(parts) == 3 and parts[:2] == ["api", "test"]:
            return self._test(parts[2])
        if parts == ["api", "sandbox", "allow"]:     # Ubuntu 23.10+: add the AppArmor rule bubblewrap needs
            from backend import sandbox
            ok, detail = sandbox.add_apparmor_rule()
            store.log(detail, "info" if ok else "warn")
            return self._json({"ok": True, "detail": detail} if ok else {"error": detail}, 200 if ok else 400)
        if len(parts) == 3 and parts[:2] == ["api", "privacy"]:
            return self._privacy(parts[2], self._body())
        if len(parts) == 3 and parts[:2] == ["api", "gmail-import"]:
            return self._gmail_import(parts[2], self._body())
        if parts == ["api", "test-emails", "send"]:
            return self._send_test_emails(self._body())
        if parts == ["api", "test-emails", "stop"]:
            if store.demo_running:
                store.demo_running = False
                store.log("Stopped sending test emails. Emails already in the queue are still answered.", "info")
            return self._json({"ok": True})
        return self._send(404, b"not found", "text/plain")

    def _email_action(self, eid: str, action: str, body: dict, files: list[dict] | None = None) -> None:
        e = store.emails.get(eid)
        if not e:
            return self._json({"error": "no such email"}, 404)
        if action == "save":
            store.update_email(eid, draft=body.get("draft", e["draft"]), edited=True)
            store.log("Draft edited by a person.", "info", eid)
        elif action in ("approve", "reject", "send"):      # send = "Approve and send"
            if not (e["result"] or {}).get("trace_id"):
                return self._json({"error": "This email has no draft waiting for a decision."}, 400)
            draft = body.get("draft", e["draft"])
            cc = body.get("cc")
            if cc is not None and not (isinstance(cc, list) and all(isinstance(a, str) for a in cc)):
                return self._json({"error": "cc must be a list of email addresses."}, 400)
            if any(body.get(k) is not None and not isinstance(body.get(k), str) for k in ("to", "subject")):
                return self._json({"error": "to and subject must be text."}, 400)
            try:   # To, Cc and subject as the person left them; the gatekeeper checks every address
                out = agent.decide(e["result"]["trace_id"], "reject" if action == "reject" else "approve",
                                   None if action == "reject" else draft, store.setup, reason=body.get("reason", ""),
                                   remember=body.get("remember"), send=action == "send", to=body.get("to"),
                                   cc=cc, subject=body.get("subject"), files=files or None)
            except Exception as exc:
                store.log(f"The decision could not be carried out: {exc}", "error", eid)
                return self._json({"error": str(exc)}, 400 if type(exc).__name__ == "AgentError" else 500)
            finally:
                store.publish("trace", {})
            note = ((body.get("remember") or {}).get("text") or "").strip()[:500]
            kept = [r for r in e.get("saved_rows") or [] if r.get("table") == "calendar_events"]   # added earlier
            store.update_email(eid, saved_rows=kept + (out.get("audit") or []))     # what was saved for audit and review
            if out.get("final"):
                store.update_email(eid, reply={k: out["final"].get(k) for k in ("to", "cc", "subject")})
            if out.get("attachments"):                    # name, type and size only; the files are already gone
                store.update_email(eid, attachments=out["attachments"])
                demo = (store.setup.get("gmail") or {}).get("mode", "demo") == "demo"
                store.log("Attached" + (" (demo)" if demo else "") + ": " + ", ".join(
                    f"{a['name']} ({a['size'] / 1024:.0f} KB)" for a in out["attachments"]) + ". Not kept by the app.",
                    "info", eid)
            store.log("Saved for audit: " + ", ".join(f"{r['db']} {r['table']}" for r in out.get("audit") or []) + ".",
                      "info", eid)
            sent = out.get("sent") or {}
            if out["status"] == "saved" and sent.get("sent"):
                where = "demo, nothing left this computer" if sent.get("mode") == "demo" else "Gmail"
                store.update_email(eid, draft=draft, edited=out["decision"] == "edited", status="sent_mail",
                                   approved_at=now_iso(), reply_author=out["author"], sent_at=sent.get("sent_at", ""),
                                   sent_where=where, remembered=note)
                store.log(f"Approved{' after edits' if out['decision'] == 'edited' else ''} and sent. The app (not the "
                          f"agent) sent the saved draft through the Gmail MCP ({where}).", "ok", eid)
            elif out["status"] == "saved":
                where = (out.get("saved") or {}).get("where") or "Gmail Drafts"
                store.update_email(eid, draft=draft, edited=out["decision"] == "edited", status="sent",
                                   approved_at=now_iso(), reply_author=out["author"], saved_where=where,
                                   remembered=note)
                store.log(f"Approved{' after edits' if out['decision'] == 'edited' else ''}. Saved as a draft through "
                          f"the Gmail MCP ({where}). Nothing was sent"
                          + (f": sending failed ({sent.get('error', '')})." if action == "send" else "."),
                          "warn" if action == "send" else "ok", eid)
            else:
                store.update_email(eid, status="rejected", reason=(body.get("reason") or "").strip()[:300], remembered=note)
                store.log("Draft rejected. Nothing was saved or sent.", "warn", eid)
            for line in out.get("learnt") or []:
                store.log("Memory: " + line, "info", eid)
        elif action == "rewrite":                          # "Rewrite with a note": agent 2 writes a new version
            note = body.get("note")
            if not isinstance(note, str) or not note.strip():
                return self._json({"error": "Write a note saying how the draft should change."}, 400)
            if not (e["result"] or {}).get("trace_id") or e["status"] not in ("awaiting", "rejected"):
                return self._json({"error": "Only a draft that is waiting, or was rejected, can be rewritten."}, 400)
            if e.get("rewrites_left", config.MAX_REWRITES) <= 0:
                return self._json({"error": f"This draft was already rewritten {config.MAX_REWRITES} times. "
                                            "Edit it by hand instead."}, 400)
            store.update_email(eid, status="rewriting", rewrite_error="")
            store.log("Rewriting the draft from your note.", "info", eid)
            threading.Thread(target=rewrite_draft, args=(eid, e["status"], note), daemon=True).start()
            return self._json({"ok": True})
        elif action == "calendar":                         # "Add to calendar": the app adds it, never the agents
            # from "event": the meeting the email invites to; from "follow_up": the time the draft suggests
            source = "follow_up" if body.get("from") == "follow_up" else "event"
            if not (e["result"] or {}).get(source) or not e["result"].get("trace_id"):
                return self._json({"error": "This email has no suggested meeting time to add." if source == "follow_up"
                                   else "This email has no meeting invite to add."}, 400)
            fields = {k: body.get(k) for k in ("title", "start", "end", "location")}
            if any(v is not None and not isinstance(v, str) for v in fields.values()):
                return self._json({"error": "title, start, end and location must be text."}, 400)
            if not (fields["start"] and fields["end"]):
                return self._json({"error": "Fill in the day, start and end time first."}, 400)
            guests = body.get("attendees") or []
            if not isinstance(guests, list) or not all(isinstance(a, str) for a in guests):
                return self._json({"error": "attendees must be a list of email addresses."}, 400)
            try:
                out = agent.add_to_calendar(e["result"]["trace_id"],
                                            fields["title"] or e["result"][source].get("title") or "Meeting",
                                            fields["start"], fields["end"], fields["location"] or "", store.setup,
                                            online=bool(body.get("online")), attendees=guests)
            except Exception as exc:
                store.log(f"Could not add the event to the calendar: {exc}", "error", eid)
                return self._json({"error": str(exc)}, 400 if type(exc).__name__ == "AgentError" else 500)
            finally:
                store.publish("trace", {})
            if not out["created"]:
                store.log(f"The calendar did not add the event: {out['error']}", "error", eid)
                return self._json({"error": out["error"] or "The calendar did not add the event."}, 400)
            added = {k: out[k] for k in ("event_id", "link", "mode", "start", "end", "title", "meet_link", "attendees",
                                         "invites_sent")} | {"added_at": now_iso()}
            store.update_email(eid, **{"calendar" if source == "event" else "follow_up_calendar": added},
                               saved_rows=(e.get("saved_rows") or []) + out["audit"])
            demo = out["mode"] == "demo"
            where = "the demo calendar, nothing left this computer" if demo else "Google Calendar"
            extra = (" with a Google Meet link" + (" (made up: demo)" if demo else "") if out["meet_link"] else "")
            if out["attendees"]:
                extra += (f"; {len(out['attendees'])} invited (no invite was sent in the demo)" if demo
                          else f"; Google emailed the invite to {len(out['attendees'])}")
            store.log(f"Added to {where}: {out['title']}, {out['start'].replace('T', ' ')} to {out['end'][11:]}"
                      f"{extra}. The app (not the agent) added it after your click.", "ok", eid)
            return self._json({"ok": True, "calendar": out})
        elif action == "retry":
            store.update_email(eid, status="queued", steps=[], result=None, draft=None, edited=False)
            runner.submit(eid)
        else:
            return self._json({"error": "unknown action"}, 400)
        return self._json({"ok": True})

    def _setup_llm(self, body: dict) -> None:
        llm = store.setup["llm"]
        new_key = body["api_key"].strip() if body.get("api_key") else None
        if body.get("model"):
            llm["model"] = body["model"].strip()
        if body.get("reasoning_effort"):
            if body["reasoning_effort"] not in ("low", "medium", "high"):
                return self._json({"error": "Reasoning must be low, medium or high."}, 400)
            llm["reasoning_effort"] = body["reasoning_effort"]
        if "base_url" in body:  # empty = OpenAI; e.g. an Azure OpenAI EU address, Mistral, or http://localhost:11434/v1
            url = str(body.get("base_url") or "").strip().rstrip("/")
            if url and not url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
                return self._json({"error": "The provider address must start with https:// (or be on this computer)."}, 400)
            llm["base_url"] = url
        for k in ("price_in", "price_out"):
            if body.get(k) not in (None, ""):
                try:
                    llm[k] = max(0.0, float(body[k]))
                except (TypeError, ValueError):
                    return self._json({"error": "Prices must be numbers (US$ per 1M tokens)."}, 400)
        if body.get("max_parallel") not in (None, ""):
            try:
                llm["max_parallel"] = max(1, min(50, int(body["max_parallel"])))
            except (TypeError, ValueError):
                return self._json({"error": "Emails at once must be a whole number from 1 to 50."}, 400)
        if body.get("disconnect"):
            new_key = ""
        if new_key is not None:
            llm["status"] = "connected" if new_key else "not_connected"
            store.set_api_key(new_key)  # keychain, or the private settings file when there is none
        else:
            llm["status"] = "connected" if llm["api_key"] else "not_connected"
            store.save_setup()
        store.forget_test("llm")
        store.log("LLM settings saved." if llm["api_key"] else "LLM key removed.", "ok")
        store.publish("setup", store.public_setup())
        return self._json(store.public_setup())

    def _reset(self, body: dict) -> None:
        """Full reset. body: {"action": "plan" | "reset", "sign_out": bool, "confirm": "RESET"}.
        plan lists what would be deleted and kept; reset needs confirm == "RESET" typed by the person."""
        sign_out = bool(body.get("sign_out"))
        if body.get("action") == "plan":
            return self._json(agent.plan_reset(sign_out))
        if body.get("action") != "reset" or body.get("confirm") != "RESET":
            return self._json({"error": "Type RESET to confirm."}, 400)
        # 1. stop: no more test emails, queued emails are dropped, wait for the runs already going
        store.demo_running = False
        with store.lock:
            store.emails.clear()
            store.order.clear()
        deadline = time.time() + 120
        while runner.active and time.time() < deadline:
            time.sleep(0.25)
        if runner.active:
            return self._json({"error": "An agent is still working on an email. Try again in a minute."}, 409)
        # 2. delete, and make empty databases
        try:
            out = agent.full_reset(sign_out)
        except Exception as exc:
            store.log(f"Full reset failed: {exc}", "error")
            return self._json({"error": f"Full reset failed: {exc}"}, 500)
        # 3. what the screens hold
        with store.lock:
            store.activity.clear()
            store.batch = None
            store.test_cursor = {"held": 0}
            store.health = {}
            if sign_out:
                store.setup = json.loads(json.dumps(DEFAULT_SETUP))
                store.key_store = secret_store.status()
            else:
                store.setup["dataset"] = json.loads(json.dumps(DEFAULT_SETUP["dataset"]))
                store.setup["gmail_import"] = json.loads(json.dumps(DEFAULT_SETUP["gmail_import"]))
                store.setup["gmail"]["live"] = False
        store.save_setup()
        store.log(f"Full reset done by a person: {len(out['deleted'])} files deleted, empty databases made"
                  + (", signed out and settings cleared" if sign_out else ", settings and sign-ins kept")
                  + ". " + out["note"], "ok")
        store.publish("reset", out)
        store.publish("setup", store.public_setup())
        return self._json({**out, "setup": store.public_setup()})

    def _download_model(self, body: dict) -> None:
        """A person pressed Download for a local model. body: {"which": "embedding" | "spacy" | "all",
        "approved": true}. Nothing is downloaded without approved: true."""
        if body.get("approved") is not True:
            return self._json({"error": "A person has to approve the download first."}, 400)
        which = body.get("which", "all")
        wanted = [m["id"] for m in agent.model_status()["models"] if not m["present"]] if which == "all" else [which]
        try:
            for w in wanted:
                info = next(m for m in agent.model_status()["models"] if m["id"] == w)
                store.log(f"Download approved by a person: {info['name']} (about {info['size_mb']} MB) from "
                          f"{info['source']}. It runs on this computer with no internet afterwards.", "ok")
                agent.download_model(w, lambda: (store.publish("models", agent.model_status()),
                                                 store.publish("setup", store.public_setup())))
        except (ValueError, StopIteration):
            return self._json({"error": f"Unknown model: {which}"}, 400)
        for cid in ("embedding", "redaction"):
            store.forget_test(cid)
        return self._json(store.public_setup())

    def _setup_google(self, body: dict) -> None:
        """Sign in with Google for the real Gmail and/or Calendar. body: {"which": "both" | "gmail" | "calendar",
        "client_json": the text of the OAuth client file from Google Cloud (Desktop app)}. Runs in the background.
        "both" is one sign-in for Gmail (with live mail) and Calendar together."""
        which = body.get("which")
        if which not in ("both", "gmail", "calendar"):
            return self._json({"error": "Sign in for both, gmail or calendar."}, 400)
        from backend import google_api
        if not body.get("client_json"):        # a second part (e.g. Calendar) reuses the client of the first sign-in
            client = google_api.saved_client()
            if not client:
                return self._json({"error": "Choose the OAuth client file from Google Cloud first."}, 400)
        else:
            try:
                client = json.loads(body.get("client_json") or "")
            except ValueError:
                return self._json({"error": "That is not the OAuth client file from Google Cloud."}, 400)

        def go() -> None:
            with tempfile.TemporaryDirectory(prefix="email-assistant-google-") as folder:
                path = Path(folder) / "client.json"
                path.write_text(json.dumps(client), "utf-8")
                names = {"gmail": "Gmail", "calendar": "Google Calendar"}
                try:
                    out = agent.connect_google(which, path)
                    for part in out["connected"]:
                        store.setup[part]["mode"] = "real"
                        store.forget_test(part)
                        store.forget_test(f"{part}_live")
                    store.log(f"Signed in to Google for {' and '.join(names[p] for p in out['connected'])}. "
                              f"The sign-in is kept in {out['where']}.", "ok")
                    if out["missing"]:
                        store.log(f"{' and '.join(names[p] for p in out['missing'])} not connected: its boxes were "
                                  "not ticked on Google's page. Sign in again and tick every box.", "warn")
                except Exception as exc:
                    store.log(f"Google sign-in did not finish: {exc}", "error")
            store.save_setup()
            store.publish("setup", store.public_setup())
        threading.Thread(target=go, name="google-sign-in", daemon=True).start()
        return self._json({"started": True, "detail": "A Google sign-in page opened in your browser."})

    def _setup_gmail_live(self, body: dict) -> None:
        """New emails in seconds. body: {"action": "start" | "stop" | "sync_now"}, optional "topic" and
        "subscription" (projects/<project>/topics/<topic>, projects/<project>/subscriptions/<name>)."""
        g = store.setup["gmail"]
        if "topic" in body:
            g["pubsub_topic"] = str(body.get("topic") or "").strip()
        if "subscription" in body:
            g["pubsub_subscription"] = str(body.get("subscription") or "").strip()
        action = body.get("action", "")
        if action == "start":
            if g.get("mode") != "real":
                return self._json({"error": "Sign in with Google for Gmail first."}, 400)
            try:
                agent.start_live(store.setup, gmail_arrived, gmail_answered)
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            g["live"] = True
            store.log("Live Gmail is on: new emails arrive within seconds (Gmail watch and Google Pub/Sub). "
                      "A notice carries no email text.", "ok")
        elif action == "stop":
            agent.stop_live()
            g["live"] = False
            store.log("Live Gmail is off.", "info")
        elif action == "sync_now":
            threading.Thread(target=agent.sync_live_now, daemon=True).start()
        store.save_setup()
        store.publish("setup", store.public_setup())
        return self._json(store.public_setup())

    def _plan_model(self) -> None:
        """On the ChatGPT plan: keep the chosen model if the plan offers it, else GPT-6.1 Terra, else the plan's first."""
        llm = store.setup["llm"]
        offered = agent.chatgpt_models()
        llm["plan_models"] = offered
        if offered and llm.get("model") in offered:
            return
        pick = "gpt-6.1-terra" if not offered or "gpt-6.1-terra" in offered else offered[0]
        if llm.get("model") != pick:
            store.log(f"Your ChatGPT plan does not offer {llm.get('model') or 'the chosen model'}, so replies now use "
                      f"{pick}. You can change it on the Setup tab.", "info")
            llm["model"] = pick

    def _setup_chatgpt(self, body: dict) -> None:
        """Continue with ChatGPT. body: {"action": "sign_in" | "sign_out" | "use_plan" | "use_key"}."""
        llm = store.setup["llm"]
        action = body.get("action", "")
        if action == "sign_in":
            def go() -> None:
                try:
                    st = agent.chatgpt_sign_in()
                    if st.get("plan_usage"):
                        llm["auth"] = "chatgpt"
                        self._plan_model()
                        store.log("Signed in with ChatGPT. Replies now use your ChatGPT plan; you can manage its "
                                  "usage in ChatGPT, Settings, Usage.", "ok")
                    else:
                        store.log("Signed in with ChatGPT, but plan usage was not allowed. The API key is still used.",
                                  "warn")
                except Exception as exc:
                    store.log(f"ChatGPT sign-in did not finish: {exc}", "error")
                store.save_setup()
                store.forget_test("llm")
                store.publish("setup", store.public_setup())
            threading.Thread(target=go, name="chatgpt-sign-in", daemon=True).start()
            return self._json({"started": True, "detail": "A ChatGPT sign-in page opened in your browser."})
        if action == "sign_out":
            out = agent.chatgpt_sign_out()
            llm["auth"] = "api_key"
            store.log(out.get("detail", "Signed out of ChatGPT."), "ok")
        elif action == "use_plan":
            if not agent.chatgpt_status().get("plan_usage"):
                return self._json({"error": "Sign in with ChatGPT first."}, 400)
            llm["auth"] = "chatgpt"
            self._plan_model()
        elif action == "use_key":
            llm["auth"] = "api_key"
        store.save_setup()
        store.forget_test("llm")
        store.publish("setup", store.public_setup())
        return self._json(store.public_setup())

    def _setup_redaction(self, body: dict) -> None:
        red = store.setup["redaction"]
        if "always" in body or "never" in body:
            for k in ("always", "never"):
                items = body.get(k, red.get(k, []))
                items = items.splitlines() if isinstance(items, str) else items
                red[k] = sorted({str(x).strip().lower() for x in items if str(x).strip()})
            store.save_setup()
            agent.set_hide_rules(red)
            store.log(f"Hide lists saved: {len(red['always'])} on Always hide, {len(red['never'])} on Never hide. "
                      "They apply to emails stored from now on.", "ok")
            store.publish("setup", store.public_setup())
            return self._json(store.public_setup())
        on = bool(body.get("enabled"))
        store.setup["redaction"]["enabled"] = on
        store.forget_test("redaction")
        store.save_setup()
        agent.set_hide_rules(store.setup["redaction"])
        store.log("Hiding personal details before the LLM: " + ("ON (Presidio, on this computer)." if on else "OFF.")
                  + " Applies to emails stored from now on; stored emails keep how they were filtered.",
                  "ok" if on else "info")
        store.publish("setup", store.public_setup())
        return self._json(store.public_setup())

    def _upload(self) -> None:
        n = int(self.headers.get("Content-Length") or 0)
        name = Path(self.headers.get("X-File-Name") or "emails").name
        if n <= 0 or n > MAX_ARCHIVE:
            return self._json({"error": f"The file is empty or larger than {MAX_ARCHIVE // (1024 * 1024):,} MB."}, 400)
        # The file goes to a temporary file in pieces (the Enron archive is about 420 MB), is read into SQLite by plain
        # code (no LLM), and the temporary copy is deleted.
        if not IMPORT_LOCK.acquire(blocking=False):
            return self._json({"error": "An email file is already being imported. Wait for it or press Cancel."}, 409)
        try:
            return self._import(name, n)
        finally:
            IMPORT_CANCEL.clear()
            IMPORT_LOCK.release()

    def _upload_enron(self) -> None:
        """Download the public Enron archive (once; kept in the data folder's downloads/) and import it like a
        dropped file. Cancel stops the download too, and the next press carries on from where it stopped."""
        if not IMPORT_LOCK.acquire(blocking=False):
            return self._json({"error": "An email file is already being imported. Wait for it or press Cancel."}, 409)
        try:
            IMPORT_CANCEL.clear()
            name = sample_download.ENRON_NAME
            if not sample_download.downloaded():
                store.log(f"Downloading the public Enron archive from {sample_download.ENRON_PAGE} "
                          "(about 420 MB, once).", "info")
                started, last = time.time(), {"at": 0.0}

                def progress(done: int, total: int) -> None:
                    now = time.time()
                    if now - last["at"] < 0.25 and done != total:
                        return
                    last["at"] = now
                    store.publish("import", {"phase": "download", "what": "Downloading the Enron emails",
                                             "done": done, "total": total, "file": name,
                                             "seconds": round(now - started, 1)})
                try:
                    sample_download.download(progress, IMPORT_CANCEL.is_set)
                except sample_download.DownloadStopped:
                    store.log("The Enron download was stopped. The part already downloaded is kept; press the "
                              "button again to carry on.", "warn")
                    store.publish("import", {"phase": "cancelled", "file": name})
                    store.publish("setup", store.public_setup())
                    return self._json({"cancelled": True, "setup": store.public_setup()})
                except Exception as exc:
                    store.log(str(exc), "error")
                    store.publish("import", {"phase": "failed", "file": name, "error": str(exc)})
                    store.publish("setup", store.public_setup())
                    return self._json({"error": str(exc)}, 502)
                store.log("The Enron archive is downloaded and kept for later imports.", "ok")
            else:
                store.log("Using the Enron archive downloaded before.", "info")
            return self._import_path(name, sample_download.downloaded())
        finally:
            IMPORT_CANCEL.clear()
            IMPORT_LOCK.release()

    @staticmethod
    def _wait_for_spacy(name: str) -> str:
        """Hide personal details runs on every stored email and needs the spaCy model. If it is downloading, wait for
        it; if nobody approved the download yet, say so plainly instead of failing half way. "" = ready to import."""
        rules = store.setup.get("redaction") or {}
        if not (rules.get("enabled", True) or rules.get("always")) or model_setup.spacy_present()[0]:
            return ""
        if model_setup.downloading("spacy"):
            store.log(f"Waiting for the spaCy model download to finish before reading {name}.", "info")
            deadline = time.time() + 600
            while model_setup.downloading("spacy") and time.time() < deadline:
                time.sleep(1)
            if model_setup.spacy_present()[0]:
                return ""
        store.log(f"{name} was not imported: Hide personal details needs the spaCy model first.", "warn")
        return ("Hide personal details needs the spaCy model first (about 35 MB, once). Press Download at the top of "
                "the Setup tab, then drop the file again. Nothing was imported.")

    def _import(self, name: str, n: int) -> None:
        IMPORT_CANCEL.clear()
        with tempfile.TemporaryDirectory(prefix="email-assistant-upload-") as folder:
            path = Path(folder) / name
            with path.open("wb") as f:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(left, 1024 * 1024))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left > 0:      # the upload stopped part way (Cancel, or the page was closed): import nothing
                store.log(f"The upload of {name} stopped part way. Nothing was imported.", "warn")
                return self._json({"error": "The upload stopped part way. Nothing was imported."}, 400)
            return self._import_path(name, path)

    def _import_path(self, name: str, path: Path) -> None:
        """Reads one email file (dropped, or the downloaded Enron archive) into the databases, with progress."""
        problem = self._wait_for_spacy(name)
        if problem:       # nothing changed: the person presses Download and drops the file again
            return self._json({"error": problem, "needs_download": "spacy"}, 409)
        before = dict(store.setup["dataset"])
        store.setup["dataset"].update(status="loading")
        started = time.time()
        last = {"phase": "", "at": 0.0, "logged": ""}

        def progress(what: str, done: int, total: int, **info) -> None:
            # Cancel: stop at the next report. Up to and during the save nothing has changed (one transaction).
            phase = info.pop("phase", "") or "read"
            if IMPORT_CANCEL.is_set() and phase != "done":
                raise ImportCancelled()
            now = time.time()
            if phase == last["phase"] and now - last["at"] < 0.25 and done < total:
                return       # about 4 updates a second
            last.update(phase=phase, at=now)
            if phase != last["logged"] and phase != "done":
                last["logged"] = phase
                store.log(f"{what}…", "info")
            store.publish("import", {"phase": phase, "what": what, "done": done, "total": total,
                                     "file": name, "seconds": round(now - started, 1), **info})
        try:
            store.log(f"Reading {name}. Nothing leaves this computer during an import.", "info")
            store.publish("import", {"phase": "read", "what": "Reading the file", "done": 0, "total": 0,
                                     "file": name, "seconds": 0})
            counts = agent.load_file(name, path, progress)
        except ImportCancelled:
            store.setup["dataset"] = before
            store.log(f"Import of {name} cancelled. The stored emails are as they were before.", "warn")
            store.publish("import", {"phase": "cancelled", "file": name})
            store.publish("setup", store.public_setup())
            return self._json({"cancelled": True, "setup": store.public_setup()})
        except Exception as exc:
            store.setup["dataset"] = before     # the import is all or nothing, so what was stored is still there
            store.log(f"The file could not be loaded: {exc}", "error")
            store.publish("import", {"phase": "failed", "file": name, "error": str(exc)})
            return self._json({"error": str(exc)}, 400)
        store.test_cursor["held"] = 0  # a new file starts its test emails from the top
        store.setup["dataset"].update(file=name, emails=counts["emails"], stored=counts["stored"],
                                      held_back=counts["held_back"], status="loaded")
        store.save_setup()
        store.log(f"Loaded {counts['emails']:,} emails from {name}: {counts['stored']:,} for the database, "
                  f"{counts['held_back']:,} held back as new mail.", "ok")
        store.publish("setup", store.public_setup())
        return self._json(store.public_setup())

    def _privacy(self, action: str, body: dict) -> None:
        """Data protection: forget one sender, or delete emails older than a number of days."""
        try:
            if action == "forget":
                out = agent.forget_contact(str(body.get("address", "")))
                store.log(f"Forget a sender: {out.get('emails', 0)} emails and everything attached to them were "
                          "deleted." if out.get("found") else "Forget a sender: no such address is stored.", "ok")
            elif action == "retention":
                days = max(0, int(body.get("days") or 0))
                store.setup["retention_days"] = days
                store.save_setup()
                out = agent.apply_retention(days)
                store.log(f"Retention: emails older than {days} days are deleted ({out.get('emails', 0)} removed now)."
                          if days else "Retention: emails are kept until deleted by hand.", "ok")
            else:
                return self._json({"error": "unknown action"}, 400)
        except Exception as exc:
            return self._json({"error": str(exc)}, 400)
        return self._json(out)

    def _test(self, which: str) -> None:
        ids = [c for c, _ in health.CHECKS] if which == "all" else [which]
        if any(i not in health.LABELS for i in ids):
            return self._json({"error": "unknown check"}, 400)
        results = []
        for cid in ids:
            r = health.run(cid, store.setup, agent)
            if cid == "llm" and store.setup["llm"]["api_key"]:
                r["detail"] += f" Key kept in {store.key_store['label']}."
            if cid == "database" and IMPORT_LOCK.locked():
                r["detail"] += (" An email import is still running: its emails are saved in one step at the end, so "
                                "they are counted once it finishes.")
            store.health[cid] = r
            store.publish("health", r)
            results.append(r)
            if r["state"] == "fail":
                store.log(f"Test failed: {r['label']}. {r['detail']}", "error")
        if which == "all":     # "not set up" (live Google not signed in) and "off" are counted apart, not as failures
            counted = [r for r in results if r["state"] not in ("not_set_up", "off")]
            ok = sum(r["state"] == "ok" for r in counted)
            extra = [f"{n} {label}" for n, label in (
                (sum(r["state"] == "not_set_up" for r in results), "not set up"),
                (sum(r["state"] == "off" for r in results), "switched off or not in use")) if n]
            store.log(f"Tested everything: {ok} of {len(counted)} OK" + (" · " + " · ".join(extra) if extra else "") + ".",
                      "ok" if ok == len(counted) else "warn")
        return self._json({"results": results})

    def _gmail_import(self, action: str, body: dict) -> None:
        gi = store.setup["gmail_import"]
        if store.setup["gmail"]["mode"] != "real":
            return self._json({"error": "Sign in with Google for Gmail first."}, 400)
        if action == "estimate":
            months = int(body.get("months") or 12)
            replied = bool(body.get("replied_only", True))
            try:
                est = agent.estimate_import(store.setup, months, replied)
            except Exception as exc:
                return self._json({"error": f"Could not count the emails: {exc}"}, 502)
            gi.update(status="estimated", months=months, replied_only=replied, count=int(est["count"]),
                      first=est.get("first", ""), last=est.get("last", ""), done=0)
            store.log(f"Gmail import checked: {gi['count']:,} emails from {gi['first']} to {gi['last']}. "
                      "Waiting for approval.", "wait")
        elif action == "approve":
            if gi["status"] != "estimated":
                return self._json({"error": "Check what would be imported first."}, 400)
            gi.update(status="importing", done=0)
            store.log(f"Gmail import approved by a person: {gi['count']:,} emails, read-only.", "ok")
            threading.Thread(target=run_gmail_import, daemon=True).start()
        elif action == "cancel":
            gi.update(status="none", done=0)
            store.log("Gmail import cancelled. Nothing was imported.", "info")
        else:
            return self._json({"error": "unknown action"}, 400)
        store.save_setup()
        store.publish("setup", store.public_setup())
        return self._json(store.public_setup())

    def _send_test_emails(self, body: dict) -> None:
        try:
            n = int(body.get("count", 1))
        except (TypeError, ValueError):
            n = 0
        if n not in TEST_SIZES:
            return self._json({"error": f"Send one of {', '.join(map(str, TEST_SIZES))} test emails."}, 400)
        if store.demo_running:
            return self._json({"error": "Test emails are still arriving. Wait for them, or press Stop."}, 409)
        if store.setup["dataset"]["status"] != "loaded" or not agent.held_back(1):
            return self._json({"error": NO_TEST_EMAILS, "needs_import": True}, 409)
        store.demo_running = True
        threading.Thread(target=send_test_emails, args=(n,), daemon=True).start()
        store.publish("demo", {"running": True})
        return self._json({"ok": True})


# ---------------------------------------------------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------------------------------------------------
def free_port(preferred: int = 8765) -> int:
    for port in (preferred, 0):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("no free port")


def main() -> None:
    if int(store.setup.get("retention_days") or 0) > 0:
        try:
            removed = agent.apply_retention(int(store.setup["retention_days"])).get("emails", 0)
            if removed:
                store.log(f"Retention: {removed} emails older than {store.setup['retention_days']} days were deleted.", "ok")
        except Exception as exc:
            store.log(f"The retention check could not run: {exc}", "error")
    kept = inbox.restore()
    if kept:
        store.log(f"{kept:,} email{'s' if kept != 1 else ''} from earlier are back on the Emails tab.", "info")
    missing = [m["name"] for m in agent.model_status()["models"] if not m["present"]]
    if missing:
        store.log(f"Not on this computer yet: {', '.join(missing)}. The Setup tab asks before downloading "
                  "(once; they run offline afterwards).", "wait")
    g = store.setup["gmail"]
    if g.get("mode") == "real" and g.get("live"):
        try:
            agent.start_live(store.setup, gmail_arrived, gmail_answered)
            store.log("Live Gmail started: anything that arrived while the app was closed is read first.", "ok")
        except Exception as exc:
            store.log(f"Live Gmail could not start: {exc}", "error")
    port = int(os.environ.get("EMAIL_ASSISTANT_PORT") or free_port())
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{port}/"
    print(f"{APP_NAME} is running at {url}", flush=True)
    print("Keep this window open while you use the app. Close it (or press Ctrl+C) to stop.", flush=True)
    if not os.environ.get("EMAIL_ASSISTANT_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    def stop(*_):   # closing the window or a plain kill: stop the same way as Ctrl+C, so the email list is saved
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        inbox.flush(3)


if __name__ == "__main__":
    main()
