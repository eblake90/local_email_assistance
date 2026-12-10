"""A stand-in for OpenAI's "Sign in with ChatGPT" for the tests: sign-in pages, token endpoint, published keys,
revocation, the model list and the streamed Responses API. A tiny local web server, no real account.

It checks what OpenAI's guide for local apps requires (PKCE, loopback redirect, resource, store false, stream true,
no system messages) and keeps every request so tests can look at exactly what would have left the computer.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

CLIENT_ID = "oaiapp_test"
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"


class StubChatGPT:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(RSAAlgorithm.to_jwk(self.key.public_key()))
        self.jwks = {"keys": [dict(jwk, kid="stub-key", use="sig", alg="RS256")]}
        self.requests: list[dict] = []
        self.codes: dict[str, dict] = {}         # code -> what the authorize request asked for
        self.access = ""                         # the access token currently valid
        self.refresh = ""                        # the refresh token currently valid (they rotate)
        self.used_refresh: set[str] = set()
        self.revoked: list[str] = []
        self.scope = SCOPE
        self.expires_in = 3600
        self.limit_reached = False               # answer subscription_sharing_usage_limit_exceeded
        self.identify = {"intent": "asks to meet", "priority": "normal", "label": "Meetings", "needs_reply": True,
                         "summary": "The sender asks about lunch on Friday.",
                         "event": {"found": False, "title": "", "date": "", "start": "", "end": "", "location": "",
                                   "timezone_note": "", "online": False}}
        self.write = {"action": "draft", "tool": "none", "meeting_minutes": 0, "subject": "Re: lunch",
                      "body": "Hi <PERSON_1>,\n\nFriday works for me.\n\nRegards",
                      "attachment_needed": {"needed": False, "what": ""}}
        self.lock = threading.Lock()
        self._n = 0
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _json(self, code: int, data: dict) -> None:
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                url = urllib.parse.urlparse(self.path)
                query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                with stub.lock:
                    stub.requests.append({"method": "GET", "path": url.path, "query": query,
                                          "auth": self.headers.get("Authorization", "")})
                if url.path == "/.well-known/openid-configuration":
                    return self._json(200, {"issuer": stub.url, "jwks_uri": stub.url + "/jwks",
                                            "revocation_endpoint": stub.url + "/oauth/revoke"})
                if url.path == "/jwks":
                    return self._json(200, stub.jwks)
                if url.path == "/api/accounts/authorize":
                    return self._authorize(query)
                if url.path == "/v1/models":
                    if self.headers.get("Authorization") != f"Bearer {stub.access}":
                        return self._json(401, {"error": {"code": "invalid_token"}})
                    return self._json(200, {"data": [{"slug": "gpt-test", "visibility": "list"},
                                                     {"slug": "gpt-hidden", "visibility": "hide"}]})
                self._json(404, {})

            def _authorize(self, q: dict) -> None:
                redirect = q["redirect_uri"]
                assert redirect.startswith("http://127.0.0.1:") and redirect.endswith("/auth/callback"), redirect
                assert q["code_challenge_method"] == "S256" and q["response_type"] == "code"
                assert q["scope"] == SCOPE and q["resource"] == "https://api.openai.com/v1"
                assert q["client_id"] in ("dynamic_agent_client", CLIENT_ID)
                assert q["ext_agent_host_id"].startswith("urn:uuid:")
                with stub.lock:
                    stub._n += 1
                    code = f"code-{stub._n}"
                    stub.codes[code] = q
                answer = urllib.parse.urlencode({"code": code, "state": q["state"], "client_id": CLIENT_ID})
                self.send_response(302)
                self.send_header("Location", f"{redirect}?{answer}")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                url = urllib.parse.urlparse(self.path)
                if self.headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
                    body = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}
                else:
                    body = json.loads(raw or b"{}")
                with stub.lock:
                    stub.requests.append({"method": "POST", "path": url.path, "body": body,
                                          "auth": self.headers.get("Authorization", "")})
                if url.path == "/api/accounts/oauth/token":
                    return self._token(body)
                if url.path == "/oauth/revoke":
                    stub.revoked.append(body.get("token", ""))
                    return self._json(200, {})
                if url.path == "/v1/responses":
                    return self._responses(body)
                self._json(404, {})

            def _token(self, f: dict) -> None:
                if f.get("client_id") != CLIENT_ID or f.get("resource") != "https://api.openai.com/v1":
                    return self._json(400, {"error": "invalid_client"})
                if f.get("grant_type") == "authorization_code":
                    asked = stub.codes.pop(f.get("code", ""), None)
                    if not asked:
                        return self._json(400, {"error": "invalid_grant"})
                    challenge = base64.urlsafe_b64encode(
                        hashlib.sha256(f["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                    if challenge != asked["code_challenge"] or f.get("redirect_uri") != asked["redirect_uri"]:
                        return self._json(400, {"error": "invalid_grant"})
                    return self._json(200, stub._new_tokens(nonce=asked.get("nonce")))
                if f.get("grant_type") == "refresh_token":
                    assert "scope" not in f
                    token = f.get("refresh_token", "")
                    if token in stub.used_refresh:
                        return self._json(400, {"error": "refresh_token_reused"})
                    if token != stub.refresh:
                        return self._json(400, {"error": "invalid_grant"})
                    stub.used_refresh.add(token)
                    return self._json(200, stub._new_tokens(nonce=None))
                self._json(400, {"error": "unsupported_grant_type"})

            def _responses(self, body: dict) -> None:
                if self.headers.get("Authorization") != f"Bearer {stub.access}":
                    return self._json(401, {"error": {"code": "subscription_sharing_invalid_user",
                                                      "message": "bad token"}})
                # what OpenAI's guide requires on this route
                assert body["store"] is False and body["stream"] is True and isinstance(body["input"], list)
                assert all(item["role"] != "system" for item in body["input"])
                assert not {"temperature", "max_output_tokens", "metadata", "user"} & set(body)
                assert body["text"]["format"]["type"] == "json_schema"
                if stub.limit_reached:
                    return self._json(429, {"error": {"code": "subscription_sharing_usage_limit_exceeded",
                                                      "message": "limit"}})
                answer = {"id": "resp_1", "model": body["model"], "status": "completed",
                          "output": [{"type": "message", "role": "assistant",
                                      "content": [{"type": "output_text", "text": json.dumps(
                                          stub.write if body["text"]["format"]["name"] == "write"
                                          else stub.identify)}]}],
                          "usage": {"input_tokens": 42, "output_tokens": 17}}
                events = [{"type": "response.created", "response": {"id": "resp_1"}},
                          {"type": "response.output_text.delta", "delta": "{"},
                          {"type": "response.completed", "response": answer}]
                data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _new_tokens(self, nonce) -> dict:
        with self.lock:
            self._n += 1
            self.access, self.refresh = f"at-{self._n}", f"rt-{self._n}"
        claims = {"iss": self.url, "aud": CLIENT_ID, "sub": "user-123", "email": "person@example.com",
                  "iat": int(time.time()), "exp": int(time.time()) + 3600}
        if nonce:
            claims["nonce"] = nonce
        id_token = jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "stub-key"})
        return {"access_token": self.access, "refresh_token": self.refresh, "id_token": id_token,
                "token_type": "Bearer", "expires_in": self.expires_in, "scope": self.scope}

    def paths(self) -> list[str]:
        return [r["path"] for r in self.requests]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
