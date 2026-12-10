"""Full reset: scrub everything the app has stored about emails, for example after testing with the demo file and
before connecting a real Gmail and Calendar.

Deleted: both databases (raw.sqlite and filtered.sqlite: emails, replies, filtered copies, vectors, long-term memory,
LangGraph checkpoints, runs, drafts, approvals) and the log (trace.jsonl). Empty databases are made again at once.

Kept: the downloaded models (they hold no email data), the downloaded public Enron archive (downloads/) and, unless the person also asks to sign out, the settings, the
OpenAI key and the Google and ChatGPT sign-ins.

The files are deleted, not overwritten. On an SSD a deleted file can stay readable at disk level until the drive
reuses that space, which is why the app should run on an encrypted disk (BitLocker, LUKS).
"""
from __future__ import annotations

from pathlib import Path

from . import config, db, mcp_hub

DATA_FILES = [config.DB_NAME, config.FILTERED_DB_NAME]
SQLITE_EXTRAS = ("-wal", "-shm", "-journal")
LOG_FILES = ["trace.jsonl"]
SIGN_IN_FILES = ["settings.json", "chatgpt_plan_token.json", "google_gmail_token.json", "google_calendar_token.json"]
KEYCHAIN = [("email-assistant", "chatgpt_plan"), ("email-assistant", "google_gmail"),
            ("email-assistant", "google_calendar")]
DISK_NOTE = ("The files were deleted, not overwritten. On an SSD a deleted file can stay readable at disk level until "
             "the drive reuses the space; disk encryption (BitLocker on Windows, LUKS on Ubuntu) protects against that.")


def plan(folder: Path | None = None, sign_out: bool = False) -> dict:
    """What a reset would delete and keep, for the confirmation dialog. Changes nothing."""
    folder = Path(folder or config.data_dir())
    names = DATA_FILES + LOG_FILES + (SIGN_IN_FILES if sign_out else [])
    present = [n for n in names if (folder / n).exists()]
    delete = ["Both databases: emails, replies, filtered copies, email vectors, long-term memory, agent runs, "
              "drafts, approvals and the agents' saved progress", "The log of agent runs (trace.jsonl)"]
    keep = ["The downloaded models (no email data in them)"]
    if (folder / "downloads").is_dir() and any((folder / "downloads").iterdir()):
        keep += ["The downloaded public Enron archive (it can be imported again without downloading it)"]
    if sign_out:
        delete += ["Settings, the OpenAI key, and the Google and ChatGPT sign-ins (also removed from the keychain; "
                   "ChatGPT's sign-in is revoked at OpenAI)"]
    else:
        keep += ["Settings, the OpenAI key, and the Google and ChatGPT sign-ins"]
    return {"delete": delete, "keep": keep, "files": present, "note": DISK_NOTE, "confirm_word": "RESET"}


def _unlink(path: Path, deleted: list[str]) -> None:
    for p in [path] + ([Path(str(path) + x) for x in SQLITE_EXTRAS] if path.suffix == ".sqlite" else []):
        if p.exists():
            p.unlink()
            deleted.append(p.name)


def full_reset(folder: Path | None = None, sign_out: bool = False, stop_live=None) -> dict:
    """Deletes as described above and makes empty databases. Call only after a person confirmed, and with no agent run
    still going (the app waits for those first). stop_live: a callable that stops the live Gmail sync."""
    folder = Path(folder or config.data_dir())
    if stop_live:
        stop_live()
    mcp_hub.forget(folder)             # the MCP servers hold read-only handles on the files (Windows locks them)
    db.forget(folder)
    deleted: list[str] = []
    for name in DATA_FILES + LOG_FILES:
        _unlink(folder / name, deleted)
    signed_out = {}
    if sign_out:
        try:
            from . import chatgpt_auth
            signed_out["chatgpt"] = chatgpt_auth.sign_out().get("revoked", False)
        except Exception:
            signed_out["chatgpt"] = False
        try:
            import keyring
            for service, account in KEYCHAIN + [("email-assistant", "openai_api_key")]:
                try:
                    keyring.delete_password(service, account)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            from . import secret_store
            secret_store.save("")      # the OpenAI key's own keychain entry
        except Exception:
            pass
        from . import google_api
        google_api._cache.clear()
        for name in SIGN_IN_FILES:
            _unlink(folder / name, deleted)
    db.get(folder)                     # empty databases, ready for real mail
    return {"deleted": deleted, "signed_out": signed_out, "note": DISK_NOTE}
