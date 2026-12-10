"""Reads the public Enron email archive and takes out email + reply pairs.

The archive (enron_mail_20150507.tar.gz from https://www.cs.cmu.edu/~enron/) is a folder of mailboxes, one small
text file per message. When someone replied in Outlook, the reply carries the email it answers underneath a line
that says "-----Original Message-----". So one such message gives us both halves of a pair:

    the text above the line          = the reply that was sent
    the quoted block below the line  = the email that was being answered (its From, Sent, To, Subject and body)

Nothing is downloaded here: the person loads the file they downloaded themselves. The archive is read as a stream
and reading stops as soon as enough pairs are found, so the whole 1.7 GB is rarely unpacked.
"""
from __future__ import annotations

import email
import hashlib
import re
import time
import tarfile
import zipfile
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterable, Iterator

ORIGINAL = re.compile(r"^[ \t>]*-{2,}\s*Original Message\s*-{2,}[ \t]*$", re.IGNORECASE | re.MULTILINE)
FORWARDED = re.compile(r"-{4,}\s*Forwarded by|^\s*-{2,}\s*Forwarded Message", re.IGNORECASE | re.MULTILINE)
HEADER = re.compile(r"^[ \t>]*(From|Sent|To|Cc|Bcc|Subject|Date|Importance):[ \t]*(.*)$", re.IGNORECASE)
ADDRESS = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
RE_PREFIX = re.compile(r"^\s*((re|fw|fwd)\s*:\s*)+", re.IGNORECASE)
SENT_FORMATS = ("%A, %B %d, %Y %I:%M %p", "%A, %B %d, %Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %I:%M:%S %p",
                "%a %m/%d/%Y %I:%M %p", "%B %d, %Y %I:%M %p")
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar", ".zip")


def is_archive(name: str) -> bool:
    return name.lower().endswith(ARCHIVE_SUFFIXES)


def _person(value: str) -> tuple[str, str]:
    """('First Last', address or '') from an Outlook-style From value such as 'Smith, John' or 'J S <j@x.com>'."""
    found = ADDRESS.search(value)
    addr = found.group(0).lower() if found else ""
    name = re.sub(r"\[mailto:[^\]]*\]|<[^>]*>|\(.*?\)|[\"']", " ", value)
    name = ADDRESS.sub(" ", name)
    name = re.sub(r"/[A-Za-z]+(?=/|@|\s|$)|@\w+", " ", name)     # Lotus Notes tails: /HOU/ECT@ECT
    name = " ".join(name.split()).strip(" ,;")
    if "," in name:                                              # "Smith, John J." -> "John J. Smith"
        last, _, first = name.partition(",")
        name = f"{first.strip()} {last.strip()}".strip()
    if not name and addr:
        name = addr.split("@")[0].replace(".", " ").title()
    return name, addr


def _made_up_address(name: str) -> str:
    """The quoted block often has a name but no address. We do not invent a real-looking one."""
    slug = re.sub(r"[^a-z0-9]+", ".", name.lower()).strip(".") or "unknown"
    return f"{slug}@unknown.invalid"


def _when(value: str, fallback: str) -> str:
    value = " ".join((value or "").split())
    for fmt in SENT_FORMATS:
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    return fallback


def _clean(text: str) -> str:
    lines = [re.sub(r"^[ \t]*>+ ?", "", ln.rstrip()) for ln in text.replace("\r", "").split("\n")]
    out = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", out)


def pair_from_message(raw: bytes) -> dict | None:
    """One email + reply pair from one message file, or None when it is not a reply that quotes its original."""
    try:
        msg = email.message_from_bytes(raw)
        body = msg.get_payload(decode=True) if not msg.is_multipart() else None
    except Exception:
        return None
    if not body:
        return None
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
    cut = ORIGINAL.search(text)
    if not cut:
        return None
    reply = _clean(text[: cut.start()])
    if not (15 <= len(reply) <= 5000) or FORWARDED.search(reply):
        return None
    # the quoted header block, then the original body up to the next quoted message
    fields: dict[str, str] = {}
    lines = text[cut.end():].lstrip("\r\n").replace("\r", "").split("\n")
    i, last = 0, None
    while i < len(lines):
        m = HEADER.match(lines[i])
        if m:
            last = m.group(1).lower()
            fields[last] = m.group(2).strip()
        elif lines[i].strip() and last and lines[i][:1] in " \t" and i > 0:
            fields[last] += " " + lines[i].strip()            # a long To: line carried on
        elif not lines[i].strip() and fields:
            break
        elif fields or lines[i].strip():
            break                                              # not a header block we understand
        i += 1
    if "from" not in fields:
        return None
    rest = "\n".join(lines[i:])
    nxt = ORIGINAL.search(rest)
    original = _clean(rest[: nxt.start()] if nxt else rest)
    if not (20 <= len(original) <= 8000):
        return None

    try:
        sent_at = parsedate_to_datetime(msg.get("Date", "")).strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        sent_at = ""
    name, addr = _person(fields["from"])
    if not name and not addr:
        return None
    if not addr:                                   # Outlook quotes the name only; the reply went to that person
        sent_to = ADDRESS.findall(msg.get("To", "") or "")
        if len(sent_to) == 1:
            addr = sent_to[0].lower()
    replier_name, replier_addr = _person(f'{msg.get("X-From", "")} <{msg.get("From", "")}>')
    subject = " ".join((fields.get("subject") or RE_PREFIX.sub("", msg.get("Subject", "") or "")).split())
    base = RE_PREFIX.sub("", subject).strip().lower()
    people = "|".join(sorted([addr or name.lower(), replier_addr]))
    return {
        "from_name": name, "from_addr": addr or _made_up_address(name),
        "to": replier_addr or "me", "to_name": replier_name,
        "cc": ", ".join(ADDRESS.findall(fields.get("cc", ""))).lower(),
        "subject": subject or "(no subject)", "body": original, "reply": reply,
        "received": _when(fields.get("sent", "") or fields.get("date", ""), sent_at), "replied": sent_at,
        "thread_id": "t" + hashlib.blake2b(f"{base}|{people}".encode(), digest_size=8).hexdigest(),
    }


def _messages_from_tar(path: Path, where: dict) -> Iterator[tuple[str, bytes]]:
    where.update(read=0, size=path.stat().st_size, unit="bytes")
    with path.open("rb") as raw, tarfile.open(fileobj=raw, mode="r|*") as tar:   # a stream: nothing is unpacked to disk
        for member in tar:
            where["read"] = raw.tell()                # compressed bytes read so far, for the progress bar
            if member.isfile() and member.size < 200_000:
                f = tar.extractfile(member)
                if f:
                    yield member.name, f.read()
    where["read"] = where["size"]


def _messages_from_zip(path: Path, where: dict) -> Iterator[tuple[str, bytes]]:
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        where.update(read=0, size=len(infos), unit="files")
        for i, info in enumerate(infos):
            where["read"] = i + 1
            if not info.is_dir() and info.file_size < 200_000:
                yield info.filename, z.read(info)


def _messages_from_dir(path: Path, where: dict) -> Iterator[tuple[str, bytes]]:
    files = sorted(path.rglob("*"))
    where.update(read=0, size=len(files), unit="files")
    for i, p in enumerate(files):
        where["read"] = i + 1
        if p.is_file() and p.stat().st_size < 200_000:
            yield str(p.relative_to(path)), p.read_bytes()


def messages(path: Path, where: dict | None = None) -> Iterable[tuple[str, bytes]]:
    """Every file in the archive (or folder) as (name, bytes). `where` is filled in as it goes: read, size and unit
    ("bytes" of the compressed file, or "files"), so a progress bar can show how far through it is."""
    path = Path(path)
    where = where if where is not None else {}
    if path.is_dir():
        return _messages_from_dir(path, where)
    if path.name.lower().endswith(".zip"):
        return _messages_from_zip(path, where)
    return _messages_from_tar(path, where)


def _mailbox(name: str) -> str:
    """'maildir/allen-p/sent/12.' -> 'allen-p'."""
    parts = name.replace("\\", "/").strip("/").split("/")
    if "maildir" in parts and parts.index("maildir") + 1 < len(parts):
        return parts[parts.index("maildir") + 1]
    return parts[0] if len(parts) > 1 else ""


def pairs(path: Path, max_pairs: int = 5000, per_mailbox: int | None = None,
          progress: Callable[..., None] | None = None) -> list[dict]:
    """Up to max_pairs email + reply pairs. The same exchange is often saved in several folders and mailboxes, so
    duplicates are dropped; a cap per mailbox keeps one busy person from filling the whole set.
    progress(found, max_pairs, scanned=files looked at, read=..., size=..., unit="bytes"|"files"), about 4 a second."""
    per_mailbox = per_mailbox or max(50, max_pairs // 20)
    seen: set[bytes] = set()
    per: dict[str, int] = {}
    out: list[dict] = []
    read = 0
    where: dict = {}
    last = time.monotonic()
    for name, raw in messages(path, where):
        read += 1
        if progress and read % 50 == 0 and time.monotonic() - last >= 0.25:
            last = time.monotonic()
            progress(len(out), max_pairs, scanned=read, **where)
        box = _mailbox(name)
        if per.get(box, 0) >= per_mailbox:
            continue
        if b"Original Message" not in raw:
            continue
        pair = pair_from_message(raw)
        if not pair:
            continue
        key = hashlib.blake2b((pair["body"][:300] + "|" + pair["reply"][:300]).encode(), digest_size=12).digest()
        if key in seen:
            continue
        seen.add(key)
        per[box] = per.get(box, 0) + 1
        out.append(pair)
        if len(out) >= max_pairs:
            break
    if progress:
        progress(len(out), max_pairs, scanned=read, **where)
    return out
