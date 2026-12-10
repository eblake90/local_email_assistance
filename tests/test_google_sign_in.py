"""One "Sign in with Google" on the Gmail card connects Gmail and Calendar; a part whose boxes were unticked on
Google's consent page is left out."""
import json
import threading
import urllib.parse
import urllib.request

import pytest

from backend import google_api


def run(monkeypatch, tmp_path, which, granted):
    client = tmp_path / "client.json"
    client.write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "sec"}}))
    saved, asked = {}, {}
    monkeypatch.setattr(google_api, "_save", lambda part, data: saved.setdefault(part, data) and "a test store")
    monkeypatch.setattr(google_api, "_post", lambda url, fields: {"refresh_token": "rt", "scope": " ".join(granted)})

    def browser(url):          # plays the person: Google sends them back to the app's local port with a code
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        asked["scope"] = q["scope"][0].split()
        back = f"{q['redirect_uri'][0]}/?code=abc&state={q['state'][0]}"
        threading.Thread(target=lambda: urllib.request.build_opener(urllib.request.ProxyHandler({})).open(back).read(),
                         daemon=True).start()
    out = google_api.sign_in(which, client, open_browser=browser, timeout=10)
    return out, saved, asked


def test_one_sign_in_connects_gmail_and_calendar(monkeypatch, tmp_path):
    every = google_api.SCOPES["gmail"] + google_api.SCOPES["calendar"]
    out, saved, asked = run(monkeypatch, tmp_path, "both", every)
    assert sorted(asked["scope"]) == sorted(every)
    assert out["connected"] == ["gmail", "calendar"] and out["missing"] == []
    assert set(saved) == {"gmail", "calendar"} and saved["gmail"]["refresh_token"] == "rt"


def test_unticked_calendar_boxes_leave_the_calendar_out(monkeypatch, tmp_path):
    out, saved, _ = run(monkeypatch, tmp_path, "both", google_api.SCOPES["gmail"])
    assert out["connected"] == ["gmail"] and out["missing"] == ["calendar"] and set(saved) == {"gmail"}


def test_nothing_granted_is_an_error(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="tick every box"):
        run(monkeypatch, tmp_path, "both", ["openid"])


def test_calendar_can_reuse_the_gmail_sign_ins_client(monkeypatch):
    store = {"gmail": {"client_id": "cid", "client_secret": "sec", "refresh_token": "rt"}}
    monkeypatch.setattr(google_api, "_load", lambda part: store.get(part))
    assert google_api.saved_client() == {"installed": {"client_id": "cid", "client_secret": "sec"}}
    store.clear()
    assert google_api.saved_client() is None


def test_an_expired_token_shows_googles_own_reason(monkeypatch, tmp_path):
    """Google answers 400 with JSON when a refresh token is expired or revoked. The error, and the health row built
    from it, must carry Google's reason (not "HTTP Error 400: Bad Request"), inside one pair of brackets."""
    import http.server

    import health

    class Google(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))   # read the request first: on Windows,
            body = json.dumps({"error": "invalid_grant",                     # answering with it unread resets the
                               "error_description": "Token has been expired or revoked."}).encode()   # connection
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Google)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(google_api, "TOKEN_URL", f"http://127.0.0.1:{server.server_port}/token")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setattr(google_api, "_load", lambda which: {"client_id": "c", "client_secret": "s",
                                                                 "refresh_token": "old"})
        google_api._cache.clear()
        with pytest.raises(RuntimeError) as err:
            google_api.access_token("gmail")
        assert str(err.value) == "Google said invalid_grant: Token has been expired or revoked."

        monkeypatch.setattr(google_api, "connected", lambda which: True)

        class Agent:
            def updated_while_running(self):
                return ""
        row = health.run("gmail_live", {"gmail": {"mode": "real"}}, Agent())
    finally:
        server.shutdown()
    assert row["state"] == "fail"
    assert "Sign in again" in row["detail"]
    assert row["detail"].split("(", 1)[1].split(")", 1)[0] == "Google said invalid_grant: Token has been expired or revoked."
