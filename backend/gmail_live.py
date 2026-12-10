"""Real Gmail: the one-time import of past emails, and new emails arriving in seconds.

One-time import (only after a person approves it on the Setup tab):
    the emails of the last N months  ->  each paired with the reply the person sent  ->  filtered copy + vector
    (ingest.add_pairs). Plain code: no LLM and no agent takes part, and nothing leaves this computer.

New emails, live (no checking every few minutes):
    Gmail users.watch  ->  Google Pub/Sub topic  ->  the app pulls from the person's own subscription
    ->  history.list from the last historyId (kept in raw.sqlite)  ->  each new inbox email is saved, filtered and
    embedded  ->  the agent drafts a reply.

  - The watch covers INBOX and SENT. A reply the person writes by hand in Gmail is stored as a human reply on the
    email it answers (filtered, with the email's vector, so later runs use it as an example) and closes any draft
    still waiting for that email. Mail the app sent itself (Approve and send) is recognised and skipped.
  - A notice carries only the mailbox address and a historyId, never any email text.
  - The app pulls (it holds a request open until a notice arrives), so it needs no public web address.
  - Gmail stops a watch after 7 days: it is renewed once a day.
  - Google says notices can be late or dropped (at most one a second per mailbox), so history.list also runs at start
    and after 30 quiet minutes. If the stored historyId is too old (404), the newest inbox emails are read instead.
  - Drafts are skipped, and so is any message deleted before the app reads it (Gmail answers 404 for it): a draft
    being typed is saved as a new message on every pause and the old copy deleted.
  - gmail.readonly is enough for watch and history.list; the pubsub scope lets the app read its own subscription.

Admin set-up, once per Google Cloud project (the same project as the OAuth client): create a topic, give
gmail-api-push@system.gserviceaccount.com the Pub/Sub Publisher role on it, and make one pull subscription per
co-worker that only that person may read (Pub/Sub Subscriber on that subscription alone).
"""
from __future__ import annotations

import base64
import json
import re
import socket
import threading
import time
import urllib.error
from datetime import date, timedelta
from typing import Callable

from . import broker, config, google_api, ingest, memory
from .db import Database
from .gmail_parse import to_email

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
PUBSUB = "https://pubsub.googleapis.com/v1"
WATCH_RENEW = 24 * 3600          # Gmail ends a watch after 7 days; renew daily
QUIET_RESYNC = 30 * 60           # history.list after this long without a notice
PULL_WAIT = 55                   # seconds one pull may wait for a notice
FALLBACK_QUERY = "in:inbox newer_than:2d"
HISTORY_KEY = "gmail_history_id"


def _call(method: str, url: str, body: dict | None = None, params: dict | None = None, timeout: float = 30) -> dict:
    return google_api.call("gmail", method, url, body, params, timeout)


# --- the one-time import -----------------------------------------------------------------------------------------------
def _after(months: int) -> str:
    return (date.today() - timedelta(days=30 * max(1, int(months)))).strftime("%Y/%m/%d")


def _ids(q: str, cap: int) -> list[dict]:
    """[{id, threadId}] for a Gmail search, newest first, at most cap."""
    out, token = [], None
    while len(out) < cap:
        params = {"q": q, "maxResults": min(500, cap - len(out))}
        if token:
            params["pageToken"] = token
        page = _call("GET", GMAIL + "/messages", params=params)
        out += page.get("messages", [])
        token = page.get("nextPageToken")
        if not token:
            break
    return out[:cap]


def _candidates(months: int, replied_only: bool, cap: int) -> list[dict]:
    after = _after(months)
    inbox = _ids(f"in:inbox after:{after}", cap * 2 if replied_only else cap)
    if replied_only:
        answered = {m["threadId"] for m in _ids(f"in:sent after:{after}", cap * 2)}
        inbox = [m for m in inbox if m["threadId"] in answered]
    return inbox[:cap]


def _day(message_id: str) -> str:
    meta = _call("GET", f"{GMAIL}/messages/{message_id}", params={"format": "minimal"})
    return time.strftime("%Y-%m-%d", time.localtime(int(meta.get("internalDate", 0)) / 1000))


def estimate(months: int, replied_only: bool, cap: int = config.MAX_PAIRS) -> dict:
    """How many emails the import would bring in, and their date range, for the person to approve."""
    found = _candidates(months, replied_only, cap)
    if not found:
        return {"count": 0, "first": "", "last": ""}
    return {"count": len(found), "first": _day(found[-1]["id"]), "last": _day(found[0]["id"])}


_QUOTE = re.compile(r"^(On .{0,200}wrote:|-{2,} ?Original Message ?-{2,}|From: .+)$", re.MULTILINE)


def _own_words(body: str) -> str:
    """A reply without the quoted email under it."""
    cut = _QUOTE.search(body or "")
    text = body[:cut.start()] if cut else (body or "")
    return "\n".join(line for line in text.splitlines() if not line.startswith(">")).strip()


def pairs_of_thread(thread: dict, wanted: set[str], replied_only: bool) -> list[dict]:
    """Each wanted incoming email of a thread, with the first reply the person sent after it."""
    messages = sorted(thread.get("messages", []), key=lambda m: int(m.get("internalDate", 0)))
    out = []
    for i, m in enumerate(messages):
        if m["id"] not in wanted or "SENT" in m.get("labelIds", []):
            continue
        reply = next((r for r in messages[i + 1:] if "SENT" in r.get("labelIds", [])), None)
        if replied_only and not reply:
            continue
        e = to_email(m)
        e["attachments_json"] = json.dumps(e.pop("files")) if e.get("files") else None
        if reply:
            sent = to_email(reply)
            e["reply"], e["replied"] = _own_words(sent["body"]), sent["received"]
        out.append(e)
    return out


def run_import(db: Database, months: int, replied_only: bool, progress: Callable[[int, int], None] | None = None,
               cap: int = config.MAX_PAIRS) -> dict:
    """The approved one-time import. progress(done, total) counts emails read from Gmail."""
    tick = progress or (lambda *_: None)
    found = _candidates(months, replied_only, cap)
    wanted = {m["id"] for m in found}
    threads = list(dict.fromkeys(m["threadId"] for m in found))
    emails, done = [], 0
    tick(0, len(found))
    for t in threads:
        thread = _call("GET", f"{GMAIL}/threads/{t}", params={"format": "full"})
        got = pairs_of_thread(thread, wanted, replied_only)
        emails += got
        done += sum(1 for m in thread.get("messages", []) if m["id"] in wanted)
        tick(min(done, len(found)), len(found))
    counts = ingest.add_pairs(db, emails, "gmail")
    if not db.setting(HISTORY_KEY):        # live sync starts from here: nothing before it is fetched twice
        db.set_setting(HISTORY_KEY, str(_call("GET", GMAIL + "/profile").get("historyId", "")))
    return {"count": len(found), **counts}


# --- new emails, live --------------------------------------------------------------------------------------------------
class LiveSync:
    """Keeps Gmail's watch alive and turns its notices into new emails for the agent. One per data folder."""

    def __init__(self, db: Database, on_new: Callable[[dict], None], topic: str, subscription: str,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 on_answered: Callable[[str, dict], None] | None = None) -> None:
        if not re.fullmatch(r"projects/[^/]+/topics/[^/]+", topic or ""):
            raise ValueError("The Pub/Sub topic must look like projects/<project>/topics/<topic>.")
        if not re.fullmatch(r"projects/[^/]+/subscriptions/[^/]+", subscription or ""):
            raise ValueError("The Pub/Sub subscription must look like projects/<project>/subscriptions/<name>.")
        self.db, self.on_new, self.topic, self.subscription = db, on_new, topic, subscription
        self.on_answered = on_answered or (lambda *_: None)
        self.clock, self.sleep = clock, sleep
        self.stopped = threading.Event()
        self.lock = threading.Lock()                      # one history sync at a time
        self.thread: threading.Thread | None = None
        self.watched_at = 0.0
        self.last_sync = 0.0
        self.state = {"state": "off", "detail": "", "watch_expires": "", "last_notice": "", "last_sync": "",
                      "new_emails": 0, "answered_by_hand": 0, "notices": 0, "resyncs": 0, "fallbacks": 0}

    # Gmail and Pub/Sub
    def watch(self) -> None:
        # SENT too: a reply the person writes in Gmail closes the waiting draft and is kept as an example
        answer = _call("POST", GMAIL + "/watch", {"topicName": self.topic, "labelIds": ["INBOX", "SENT"],
                                                  "labelFilterBehavior": "INCLUDE"})
        if not self.db.setting("my_addresses"):          # never suggested as a CC, never treated as a sender
            mine = str(_call("GET", GMAIL + "/profile").get("emailAddress", "")).strip().lower()
            if mine:
                self.db.set_setting("my_addresses", mine)
        self.watched_at = self.clock()
        expires = int(answer.get("expiration") or 0) / 1000
        self.state["watch_expires"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(expires)) if expires else ""
        if not self.db.setting(HISTORY_KEY) and answer.get("historyId"):
            self.db.set_setting(HISTORY_KEY, str(answer["historyId"]))

    def pull(self) -> list[dict]:
        try:
            answer = _call("POST", f"{PUBSUB}/{self.subscription}:pull", {"maxMessages": 10}, timeout=PULL_WAIT + 10)
        except (socket.timeout, TimeoutError):
            return []
        except urllib.error.URLError as exc:            # the wait ran out with no notice
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                return []
            raise
        return answer.get("receivedMessages") or []

    def ack(self, received: list[dict]) -> None:
        ids = [r["ackId"] for r in received if r.get("ackId")]
        if ids:
            _call("POST", f"{PUBSUB}/{self.subscription}:acknowledge", {"ackIds": ids})

    def sync(self, why: str = "notice") -> list[str]:
        """Reads what changed in the inbox since the stored historyId and hands each new email to the agent.
        Returns the ids of the emails it handed over."""
        with self.lock:
            start = self.db.setting(HISTORY_KEY)
            if not start:
                self.db.set_setting(HISTORY_KEY, str(_call("GET", GMAIL + "/profile").get("historyId", "")))
                self._synced(why)
                return []
            found, newest = [], start
            try:
                token = None
                while True:
                    params = {"startHistoryId": start, "historyTypes": "messageAdded"}   # labels checked below
                    if token:
                        params["pageToken"] = token
                    page = _call("GET", GMAIL + "/history", params=params)
                    for h in page.get("history", []):
                        # a draft is saved again on every pause in typing, each time as a new message that is then
                        # deleted: drafts are skipped here, before anyone asks Gmail for them
                        found += [m["message"]["id"] for m in h.get("messagesAdded", [])
                                  if m.get("message") and "DRAFT" not in (m["message"].get("labelIds") or [])]
                    newest = str(page.get("historyId") or newest)
                    token = page.get("nextPageToken")
                    if not token:
                        break
            except google_api.GoogleError as exc:
                if exc.status != 404:
                    raise
                # the stored point is too old for Gmail: read the newest inbox emails instead
                self.state["fallbacks"] += 1
                found = [m["id"] for m in _ids(FALLBACK_QUERY, 50)]
                newest = str(_call("GET", GMAIL + "/profile").get("historyId", ""))
            handed = []
            for mid in dict.fromkeys(found):
                if self.db.one("SELECT 1 FROM emails WHERE id = ?", (mid,)):
                    continue
                try:
                    message = _call("GET", f"{GMAIL}/messages/{mid}", params={"format": "full"})
                except google_api.GoogleError as exc:
                    if exc.status == 404:                   # deleted since (an old copy of a draft, or binned):
                        continue                            # nothing to answer, and it must not block the rest
                    raise
                labels = message.get("labelIds", [])
                if "SENT" in labels and "DRAFT" not in labels:
                    self._sent_by_hand(message)
                    continue
                if "INBOX" not in labels or "DRAFT" in labels:
                    continue
                e = to_email(message)
                eid = ingest.add_incoming(self.db, {**e, "attachments_json": json.dumps(e["files"]) if e["files"]
                                                    else None}, source="gmail")
                ingest.embed_new(self.db, eid)
                handed.append(eid)
                self.on_new({"id": eid, "db_id": eid, "from_name": e["from_name"], "from_addr": e["from_addr"],
                             "to": e["to"], "subject": e["subject"], "body": e["body"], "received": e["received"]})
            if newest:
                self.db.set_setting(HISTORY_KEY, newest)    # only after the emails are stored: a crash re-reads them
            self.state["new_emails"] += len(handed)
            self._synced(why)
            return handed

    def _sent_by_hand(self, message: dict) -> None:
        """A message the person sent. If the app sent it (Approve and send), it is stored already. Otherwise it is a
        reply written by hand in Gmail: it is kept as a human reply on the email it answers (the newest stored email
        of that Gmail thread before it), and any draft waiting for that email is closed."""
        if self.db.one("SELECT 1 FROM approvals WHERE sent_message_id = ?", (message["id"],)):
            return
        sent = to_email(message)
        answered = self.db.one("SELECT id FROM emails WHERE thread_id = ? AND received_at <= ? "
                               "ORDER BY received_at DESC, id DESC LIMIT 1",
                               (message.get("threadId", ""), sent["received"]))
        if not answered:
            return                                          # a new email the person started; nothing to answer
        audit = memory.store_manual_reply(self.db, answered["id"], _own_words(sent["body"]), sent["received"])
        if not audit:
            return
        closed = broker.close_answered(self.db, answered["id"])
        self.state["answered_by_hand"] += 1
        self.on_answered(answered["id"], {"note": "Answered by hand in Gmail; the reply is kept as an example.",
                                          "closed_drafts": closed, "saved_rows": audit})

    def _synced(self, why: str) -> None:
        self.last_sync = self.clock()
        self.state["last_sync"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.last_sync))
        if why != "notice":
            self.state["resyncs"] += 1

    # the loop
    def step(self) -> None:
        """One turn of the loop: renew the watch when due, wait for a notice, read the changes."""
        if self.clock() - self.watched_at >= WATCH_RENEW:
            self.watch()
        received = self.pull()
        if received:
            self.state["notices"] += len(received)
            self.state["last_notice"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self.sync("notice")
            self.ack(received)                              # acknowledged only once the emails are stored
        elif self.clock() - self.last_sync >= QUIET_RESYNC:
            self.sync("quiet")

    def run(self) -> None:
        pause = 2.0
        self.state.update(state="starting", detail="Starting the Gmail watch.")
        while not self.stopped.is_set():
            try:
                if not self.watched_at:
                    self.watch()
                    self.sync("startup")
                self.state.update(state="live", detail="New emails arrive within seconds.")
                self.step()
                pause = 2.0
            except Exception as exc:                        # keep going: a network hiccup must not stop new mail
                self.state.update(state="error", detail=f"Gmail live sync: {exc}"[:300])
                self.sleep(pause)
                pause = min(pause * 2, 120)
        self.state.update(state="off", detail="Stopped.")

    def start(self) -> None:
        self.thread = threading.Thread(target=self.run, name="gmail-live", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()

    def status(self) -> dict:
        return {**self.state, "topic": self.topic, "subscription": self.subscription}


def decode_notice(received: dict) -> dict:
    """What a notice says (for tests and logs): only {"emailAddress", "historyId"}."""
    data = (received.get("message") or {}).get("data", "")
    return json.loads(base64.b64decode(data + "==").decode() or "{}") if data else {}
