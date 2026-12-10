"""Sign in with ChatGPT: lets the app run on the person's own ChatGPT plan instead of an API key.

Follows OpenAI's guide for open-source and locally hosted apps (developers.openai.com/siwc/token-sharing-open-source,
checked 5 Dec 2026):

  - the person signs in once in their browser; the app registers itself on the fly (client_id dynamic_agent_client,
    no client secret, no partner key) and gets its own client id (oaiapp_...), which is kept and reused;
  - OAuth with PKCE (S256), answered on a loopback port: http://127.0.0.1:<port>/auth/callback;
  - scopes: openid profile email offline_access resource.invoke chatgpt.tokens.use.direct; resource
    https://api.openai.com/v1;
  - the ID token is checked against OpenAI's published keys (issuer, audience = our client id, expiry, nonce), and plan
    use needs chatgpt.tokens.use.direct among the granted scopes;
  - access tokens last one hour, refresh tokens 30 days and rotate on every refresh (refreshes are done one at a time);
  - tokens are kept in the computer's keychain (or a private mode-600 file), never in a database and never in the
    agent sandbox: the broker adds the token to each request, as it does with an API key;
  - signing out revokes the refresh token at OpenAI.

Only paid personal plans can share usage (Go, Plus, Pro; Business when the admin allows it), and each app can have a
weekly cap. A personal plan is for personal or demo use: company email should go through the API (or Azure OpenAI)
under a data processing agreement.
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
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import config

AUTH_BASE = os.environ.get("EMAIL_ASSISTANT_CHATGPT_AUTH", "https://auth.openai.com").rstrip("/")
API_BASE = os.environ.get("EMAIL_ASSISTANT_CHATGPT_API", "https://api.openai.com/v1").rstrip("/")
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
CALLBACK_PATH = "/auth/callback"
PREFERRED_PORT = 1455
APP_NAME = "Email assistant"
SERVICE = "email-assistant"
KEY_NAME = "chatgpt_plan"
MANAGE_USAGE_URL = "https://chatgpt.com/"        # then Settings, Usage (where weekly app caps are set)

_refresh_lock = threading.Lock()


class SignInNeeded(RuntimeError):
    """There is no usable ChatGPT sign-in: the person has to sign in (again) on the Setup tab."""


# --- where the tokens are kept -----------------------------------------------------------------------------------------
def _file() -> Path:
    return config.data_dir() / "chatgpt_plan_token.json"


def _save(data: dict) -> str:
    text = json.dumps(data)
    try:
        import keyring
        from keyring.backends import fail
        if not isinstance(keyring.get_keyring(), fail.Keyring):
            keyring.set_password(SERVICE, KEY_NAME, text)
            if _file().exists():
                _file().unlink()
            return "the system keychain"
    except Exception:
        pass
    path = _file()
    path.write_text(text, "utf-8")
    os.chmod(path, 0o600)
    return "a private file on this computer"


def _load() -> dict:
    try:
        import keyring
        text = keyring.get_password(SERVICE, KEY_NAME)
        if text:
            return json.loads(text)
    except Exception:
        pass
    return json.loads(_file().read_text("utf-8")) if _file().exists() else {}


def _forget_tokens(keep_client: bool = True) -> None:
    """Drops the tokens. The issued client id and the last ID token's account are kept for the next sign-in."""
    data = _load()
    kept = {k: data[k] for k in ("client_id", "email") if keep_client and k in data}
    try:
        import keyring
        keyring.delete_password(SERVICE, KEY_NAME)
    except Exception:
        pass
    if _file().exists():
        _file().unlink()
    if kept:
        _save(kept)


def host_id() -> str:
    """A stable id for this computer, made once (a random UUID: never an email or user id)."""
    path = config.data_dir() / "chatgpt_host_id"
    if not path.exists():
        path.write_text("urn:uuid:" + str(uuid.uuid4()), "utf-8")
    return path.read_text("utf-8").strip()


# --- small HTTP helpers ------------------------------------------------------------------------------------------------
def _post_form(url: str, fields: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read() or b"{}")
        except ValueError:
            detail = {}
        detail.setdefault("error", f"http_{exc.code}")
        detail["status"] = exc.code
        return detail


def _get_json(url: str, token: str = "") -> dict:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as resp:
        return json.loads(resp.read())


def _discovery() -> dict:
    return _get_json(AUTH_BASE + "/.well-known/openid-configuration")


def _check_id_token(id_token: str, client_id: str, nonce: str | None) -> dict:
    """Checks the ID token's signature against OpenAI's published keys, and its issuer, audience, expiry and nonce."""
    import jwt
    jwks_uri = _discovery()["jwks_uri"]
    key = jwt.PyJWKClient(jwks_uri).get_signing_key_from_jwt(id_token).key
    claims = jwt.decode(id_token, key, algorithms=["RS256", "ES256"], audience=client_id, issuer=AUTH_BASE,
                        options={"require": ["exp", "iss", "aud", "sub"]})
    if nonce is not None and claims.get("nonce") != nonce:
        raise SignInNeeded("The sign-in answer did not match this attempt (nonce). Please try again.")
    return claims


def _store_tokens(client_id: str, tokens: dict, claims: dict | None, old: dict | None = None) -> str:
    scope = tokens.get("scope") or (old or {}).get("scope", "")
    data = {"client_id": client_id, "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token") or (old or {}).get("refresh_token", ""),
            "id_token": tokens.get("id_token") or (old or {}).get("id_token", ""),
            "expires_at": time.time() + int(tokens.get("expires_in") or 3600), "scope": scope,
            "sub": (claims or {}).get("sub") or (old or {}).get("sub", ""),
            "email": (claims or {}).get("email") or (old or {}).get("email", ""),
            "signed_in_at": (old or {}).get("signed_in_at") or time.strftime("%Y-%m-%dT%H:%M:%S")}
    return _save(data)


# --- signing in --------------------------------------------------------------------------------------------------------
def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _listener() -> tuple[HTTPServer, dict, threading.Event]:
    got: dict = {}
    done = threading.Event()

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server's name)
            url = urllib.parse.urlparse(self.path)
            if url.path != CALLBACK_PATH:
                self.send_response(404); self.end_headers(); return
            got.update({k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()})
            page = ("<html><body style='font-family:sans-serif'><h3>You can close this tab.</h3>"
                    "<p>The email assistant has your answer.</p></body></html>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            done.set()

        def log_message(self, *_args):
            pass

    try:
        server = HTTPServer(("127.0.0.1", PREFERRED_PORT), Callback)
    except OSError:
        server = HTTPServer(("127.0.0.1", 0), Callback)     # only the port may change between sign-ins
    return server, got, done


def sign_in(open_browser=webbrowser.open, timeout: float = 300) -> dict:
    """Opens the ChatGPT sign-in in the browser and waits for the answer. Returns status()."""
    saved = _load()
    client_id = saved.get("client_id", "")
    server, got, done = _listener()                          # listening before the browser opens
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}{CALLBACK_PATH}"
    verifier, challenge = _pkce()
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    params = {"client_id": client_id or "dynamic_agent_client", "ext_agent_host_id": host_id(),
              "response_type": "code", "redirect_uri": redirect_uri, "scope": SCOPES, "resource": RESOURCE,
              "state": state, "nonce": nonce, "code_challenge_method": "S256", "code_challenge": challenge}
    if not client_id:
        params["agent_name_hint"] = APP_NAME
    if saved.get("id_token"):
        params["id_token_hint"] = saved["id_token"]
    if saved.get("email"):
        params["login_hint"] = saved["email"]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        open_browser(AUTH_BASE + "/api/accounts/authorize?" + urllib.parse.urlencode(params))
        if not done.wait(timeout):
            raise SignInNeeded("No answer from the ChatGPT sign-in within 5 minutes. Please try again.")
    finally:
        server.shutdown()
        server.server_close()
    if got.get("state") != state:
        raise SignInNeeded("The sign-in answer did not match this attempt. Please try again.")
    if got.get("error"):
        raise SignInNeeded("ChatGPT sign-in was cancelled." if got["error"] == "access_denied"
                           else f"ChatGPT sign-in failed: {got['error']}")
    client_id = got.get("client_id") or client_id
    if not client_id or not got.get("code"):
        raise SignInNeeded("The sign-in answer had no code. Please try again.")
    tokens = _post_form(AUTH_BASE + "/api/accounts/oauth/token",
                        {"grant_type": "authorization_code", "client_id": client_id, "code": got["code"],
                         "code_verifier": verifier, "redirect_uri": redirect_uri, "resource": RESOURCE})
    if tokens.get("error") or not tokens.get("access_token"):
        _save({"client_id": client_id})                     # keep the issued id for the next attempt
        raise SignInNeeded(f"ChatGPT did not hand over a token ({tokens.get('error', 'no token')}). Please try again.")
    claims = _check_id_token(tokens.get("id_token", ""), client_id, nonce)
    _store_tokens(client_id, tokens, claims)
    return status()


def access_token() -> str:
    """A valid access token, refreshed when it is close to running out. Raises SignInNeeded when there is none."""
    with _refresh_lock:                                       # refresh tokens rotate: one refresh at a time
        data = _load()
        if not data.get("access_token"):
            raise SignInNeeded("Not signed in with ChatGPT. Use Continue with ChatGPT on the Setup tab.")
        if PLAN_SCOPE not in (data.get("scope") or "").split():
            raise SignInNeeded("ChatGPT sign-in did not allow using your plan. Sign in again and allow plan usage.")
        if data.get("expires_at", 0) - time.time() > 300:
            return data["access_token"]
        tokens = _post_form(AUTH_BASE + "/api/accounts/oauth/token",
                            {"grant_type": "refresh_token", "client_id": data["client_id"],
                             "refresh_token": data.get("refresh_token", ""), "resource": RESOURCE})
        if tokens.get("error") or not tokens.get("access_token"):
            if tokens.get("error") in ("invalid_grant", "refresh_token_expired", "refresh_token_reused",
                                       "invalid_request"):
                _forget_tokens()
                raise SignInNeeded("The ChatGPT sign-in has run out. Please sign in again on the Setup tab.")
            raise SignInNeeded(f"Could not renew the ChatGPT sign-in ({tokens.get('error')}). Try again later.")
        claims = None
        if tokens.get("id_token"):
            try:
                claims = _check_id_token(tokens["id_token"], data["client_id"], None)
            except Exception:
                claims = None
        _store_tokens(data["client_id"], tokens, claims, old=data)
        return tokens["access_token"]


def sign_out() -> dict:
    """Revokes the refresh token at OpenAI and forgets the tokens. Says whether OpenAI confirmed it."""
    data = _load()
    confirmed = False
    if data.get("refresh_token"):
        try:
            endpoint = _discovery().get("revocation_endpoint")
            if endpoint:
                answer = _post_form(endpoint, {"token": data["refresh_token"], "token_type_hint": "refresh_token",
                                               "client_id": data.get("client_id", "")})
                confirmed = not answer.get("error")
        except Exception:
            confirmed = False
    _forget_tokens()
    return {"signed_in": False, "revoked": confirmed,
            "detail": "Signed out of ChatGPT." if confirmed else
                      "Signed out on this computer. OpenAI did not confirm it, so you can also disconnect the app in "
                      "ChatGPT settings."}


def status() -> dict:
    data = _load()
    signed = bool(data.get("access_token"))
    return {"signed_in": signed, "email": data.get("email", "") if signed else "",
            "plan_usage": signed and PLAN_SCOPE in (data.get("scope") or "").split(),
            "since": data.get("signed_in_at", "") if signed else "", "manage_usage_url": MANAGE_USAGE_URL}


def models(token: str) -> list[str]:
    """The models this ChatGPT account may use (entries the API lists as visible)."""
    listed = _get_json(API_BASE + "/models", token).get("data") or []
    return [m.get("slug") or m.get("id") for m in listed
            if (m.get("visibility") in (None, "list")) and (m.get("slug") or m.get("id"))]
