"""Google sign-in for the real Gmail and Calendar modes (the demo modes need none of this).

The person signs in once in their browser (the standard "installed app" flow with PKCE, answered on a local port).
One sign-in can cover Gmail and Calendar together ("both"). We ask only for what the assistant needs:

    Gmail:     read mail, create and send drafts (gmail.readonly + gmail.compose; it cannot delete or change mail),
               and read its own Pub/Sub subscription for live mail
    Calendar:  see free and busy times, and add an event the app itself created after a person's click
               (calendar.freebusy + calendar.events.owned)

Google lets the person untick boxes on its consent page, so a part is only connected when every scope it needs was
granted.

The refresh token is kept in the computer's keychain when there is one, else in a private (mode 600) file. It is
never written to the SQLite database and never enters the agent sandbox.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import config

# gmail.readonly is enough for users.watch and history.list; pubsub lets the app pull the "new mail" notices from the
# person's own Pub/Sub subscription (Google Cloud permissions limit it to that one subscription).
SCOPES = {"gmail": ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose",
                    "https://www.googleapis.com/auth/pubsub"],
          # freebusy for clash checks; events.owned (the smallest scope that can add to the primary calendar) only
          # for "Add to calendar", used by app code after a person's click
          "calendar": ["https://www.googleapis.com/auth/calendar.freebusy",
                       "https://www.googleapis.com/auth/calendar.events.owned"]}
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SERVICE = "email-assistant"
_cache: dict[str, tuple[str, float]] = {}
_lock = threading.Lock()


def _token_file(which: str) -> Path:
    return config.data_dir() / f"google_{which}_token.json"


def _save(which: str, data: dict) -> str:
    text = json.dumps(data)
    try:
        import keyring
        from keyring.backends import fail
        if not isinstance(keyring.get_keyring(), fail.Keyring):
            keyring.set_password(SERVICE, f"google_{which}", text)
            return "the system keychain"
    except Exception:
        pass
    path = _token_file(which)
    path.write_text(text, "utf-8")
    os.chmod(path, 0o600)
    return "a private file on this computer"


def _load(which: str) -> dict | None:
    try:
        import keyring
        text = keyring.get_password(SERVICE, f"google_{which}")
        if text:
            return json.loads(text)
    except Exception:
        pass
    path = _token_file(which)
    return json.loads(path.read_text("utf-8")) if path.exists() else None


def connected(which: str) -> bool:
    return _load(which) is not None


def saved_client() -> dict | None:
    """The OAuth client of an earlier sign-in (Gmail or Calendar), so a second part can be connected without
    choosing the client file again. None if nobody has signed in yet."""
    for part in ("gmail", "calendar"):
        saved = _load(part)
        if saved and saved.get("client_id"):
            return {"installed": {"client_id": saved["client_id"], "client_secret": saved.get("client_secret", "")}}
    return None


def _post(url: str, fields: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(_token_error(exc)) from exc


def _token_error(exc: urllib.error.HTTPError) -> str:
    """Google's own reason from a token answer, e.g. "Google said invalid_grant: Token has been expired or revoked."
    instead of urllib's "HTTP Error 400: Bad Request". No brackets, so the health row can wrap it in ( )."""
    try:
        body = json.loads(exc.read() or b"{}")
    except (ValueError, OSError):
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):                 # some Google answers nest it: {"error": {"status", "message"}}
        error, text = error.get("status") or "", error.get("message") or ""
    else:
        text = body.get("error_description", "") if isinstance(body, dict) else ""
    said = ": ".join(str(part) for part in (error, text) if part) or f"HTTP {exc.code}"
    return f"Google said {said}".translate({ord("("): "", ord(")"): ""}).strip()


def parts(which: str) -> list[str]:
    """"gmail", "calendar", or "both" (one sign-in for Gmail and Calendar)."""
    return ["gmail", "calendar"] if which == "both" else [which]


def sign_in(which: str, client_file: Path, open_browser=None, timeout: int = 300) -> dict:
    """Runs the browser sign-in for "gmail", "calendar" or "both". `client_file` is the OAuth client JSON
    ("Desktop app") downloaded from the person's own Google Cloud project. Returns {"where": where the token was
    stored, "connected": the parts whose scopes were all granted, "missing": the parts left out}."""
    if which not in ("gmail", "calendar", "both"):
        raise ValueError("Sign in for gmail, calendar or both.")
    wanted = [s for p in parts(which) for s in SCOPES[p]]
    client = json.loads(Path(client_file).read_text("utf-8"))
    client = client.get("installed") or client.get("web") or client
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    got: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if query.get("state", [""])[0] == state:
                got.update(code=query.get("code", [""])[0], error=query.get("error", [""])[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<p>Signed in. You can close this tab and go back to the Email Assistant.</p>")

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{httpd.server_port}"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(wanted), "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent"})
    if open_browser is None:
        import webbrowser
        open_browser = webbrowser.open
    open_browser(url)
    httpd.timeout = 1
    deadline = time.time() + timeout
    while not got and time.time() < deadline:
        httpd.handle_request()
    httpd.server_close()
    if not got.get("code"):
        raise RuntimeError(got.get("error") or "The Google sign-in was not finished in time.")
    token = _post(TOKEN_URL, {"client_id": client["client_id"], "client_secret": client.get("client_secret", ""),
                              "code": got["code"], "code_verifier": verifier, "grant_type": "authorization_code",
                              "redirect_uri": redirect})
    if not token.get("refresh_token"):
        raise RuntimeError("Google did not return a long-lived token; remove the app's access in your Google account "
                           "and sign in again.")
    granted = set(str(token.get("scope") or " ".join(wanted)).split())
    done = [p for p in parts(which) if set(SCOPES[p]) <= granted]
    if not done:
        raise RuntimeError("Google did not give the access the app needs: tick every box on Google's page and sign "
                           "in again.")
    saved = {"client_id": client["client_id"], "client_secret": client.get("client_secret", ""),
             "refresh_token": token["refresh_token"]}
    where = ""
    for p in done:                 # the same sign-in kept once for each part, so each can be signed out on its own
        where = _save(p, saved)
        _cache.pop(p, None)
    return {"where": where, "connected": done, "missing": [p for p in parts(which) if p not in done]}


def access_token(which: str) -> str:
    """A short-lived access token, renewed from the stored refresh token when needed."""
    with _lock:
        token, until = _cache.get(which, ("", 0.0))
        if token and time.time() < until - 60:
            return token
        saved = _load(which)
        if not saved:
            raise RuntimeError(f"Google {which} is not connected yet.")
        fresh = _post(TOKEN_URL, {"client_id": saved["client_id"], "client_secret": saved["client_secret"],
                                  "refresh_token": saved["refresh_token"], "grant_type": "refresh_token"})
        _cache[which] = (fresh["access_token"], time.time() + int(fresh.get("expires_in", 3600)))
        return fresh["access_token"]


class GoogleError(RuntimeError):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status          # e.g. 404 when a stored Gmail historyId is too old


def call(which: str, method: str, url: str, body: dict | None = None, params: dict | None = None,
         timeout: float = 30) -> dict:
    """One Google API request with the person's token."""
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {access_token(which)}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise GoogleError(f"Google answered {exc.code}: {exc.read()[:200].decode('utf-8', 'replace')}",
                          exc.code) from exc
