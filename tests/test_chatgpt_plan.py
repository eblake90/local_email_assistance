"""Continue with ChatGPT: signing in, keeping and renewing the tokens, calls on the plan, the plan limit, signing out.

All against a stand-in for OpenAI (tests/stub_chatgpt.py). Never a real account.
"""
import json
import os
import time
import urllib.request

import pytest

from backend import chatgpt_auth, config, llm, sandbox
from stub_chatgpt import CLIENT_ID, StubChatGPT

MESSAGES = [{"role": "system", "content": "Answer with JSON only."},
            {"role": "user", "content": "Lunch on Friday? Tell me if you can come."}]


@pytest.fixture()
def openai(data_folder, monkeypatch):
    import keyring
    from keyring.backends import fail
    before = keyring.get_keyring()
    keyring.set_keyring(fail.Keyring())               # tests never touch the real keychain
    s = StubChatGPT()
    monkeypatch.setattr(chatgpt_auth, "AUTH_BASE", s.url)
    monkeypatch.setattr(chatgpt_auth, "API_BASE", s.url + "/v1")
    monkeypatch.setattr(chatgpt_auth, "PREFERRED_PORT", 0)
    yield s
    s.close()
    keyring.set_keyring(before)


def browser(url):
    """Plays the person's browser: opens the sign-in page, which sends it straight back to the app."""
    with urllib.request.urlopen(url, timeout=10) as resp:
        assert b"close this tab" in resp.read()


def plan_setup(**extra):
    return {"auth": "chatgpt", "model": "gpt-test", **extra}


def test_sign_in_registers_the_app_checks_the_id_token_and_keeps_tokens_out_of_the_database(openai, data_folder):
    status = chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    assert status["signed_in"] and status["plan_usage"] and status["email"] == "person@example.com"
    first = [r for r in openai.requests if r["path"] == "/api/accounts/authorize"][0]["query"]
    assert first["client_id"] == "dynamic_agent_client" and first["agent_name_hint"] == "Email assistant"
    saved = json.loads((data_folder / "chatgpt_plan_token.json").read_text())
    assert saved["client_id"] == CLIENT_ID and saved["access_token"] == openai.access
    if os.name == "posix":
        assert (data_folder / "chatgpt_plan_token.json").stat().st_mode & 0o077 == 0     # private file
    for name in (config.DB_NAME, config.FILTERED_DB_NAME):                                # never in SQLite
        path = data_folder / name
        if path.exists():
            assert openai.access.encode() not in path.read_bytes()
    # signing in again reuses the issued client id and does not register a second app
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    second = [r for r in openai.requests if r["path"] == "/api/accounts/authorize"][1]["query"]
    assert second["client_id"] == CLIENT_ID and "agent_name_hint" not in second
    assert second["ext_agent_host_id"] == first["ext_agent_host_id"]


def test_a_forged_id_token_is_refused(openai, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import rsa
    monkeypatch.setattr(openai, "key", rsa.generate_private_key(public_exponent=65537, key_size=2048))
    with pytest.raises(Exception):
        chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    assert not chatgpt_auth.status()["signed_in"]


def test_a_plan_call_uses_the_responses_api_with_storage_off_and_no_api_cost(openai):
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    answer, used = llm.ask(plan_setup(), "", MESSAGES, "identify", sleep=lambda _s: None)
    assert answer["label"] == "Meetings" and used["billing"] == "chatgpt_plan"
    assert used["input_tokens"] == 42 and used["output_tokens"] == 17 and used["model"] == "gpt-test"
    sent = [r for r in openai.requests if r["path"] == "/v1/responses"][0]
    assert sent["auth"] == f"Bearer {openai.access}"
    assert sent["body"]["instructions"] == "Answer with JSON only." and sent["body"]["store"] is False
    assert sent["body"]["text"]["format"]["strict"] is True


def test_tokens_are_renewed_before_they_run_out_and_the_refresh_token_rotates(openai, data_folder):
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    path = data_folder / "chatgpt_plan_token.json"
    saved = json.loads(path.read_text())
    old_refresh = saved["refresh_token"]
    saved["expires_at"] = time.time() + 60                       # under the five-minute margin
    path.write_text(json.dumps(saved))
    token = chatgpt_auth.access_token()
    renewed = json.loads(path.read_text())
    assert token == openai.access != saved["access_token"]
    assert renewed["refresh_token"] == openai.refresh != old_refresh
    assert renewed["email"] == "person@example.com" and renewed["client_id"] == CLIENT_ID
    assert chatgpt_auth.access_token() == token                  # still fresh: no second refresh
    assert openai.paths().count("/api/accounts/oauth/token") == 2


def test_a_refused_refresh_means_signing_in_again(openai, data_folder):
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    path = data_folder / "chatgpt_plan_token.json"
    saved = json.loads(path.read_text())
    saved.update(expires_at=0, refresh_token="rt-stolen-and-wrong")
    path.write_text(json.dumps(saved))
    with pytest.raises(llm.LLMError) as err:
        llm.ask(plan_setup(), "", MESSAGES, "identify", sleep=lambda _s: None)
    assert err.value.code == "sign_in_needed"
    assert not chatgpt_auth.status()["signed_in"]
    assert json.loads(path.read_text()) == {"client_id": CLIENT_ID, "email": "person@example.com"}


def test_the_plan_limit_stops_by_default(openai):
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    openai.limit_reached = True
    with pytest.raises(llm.LLMError) as err:
        llm.ask(plan_setup(), "sk-test-key-123", MESSAGES, "identify", sleep=lambda _s: None)
    assert err.value.code == "subscription_sharing_usage_limit_exceeded" and "Settings, Usage" in str(err.value)
    assert openai.paths().count("/v1/responses") == 1           # the limit is not retried


def test_the_setup_test_button_checks_the_plan_offers_the_chosen_model(openai):
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    ok, detail = llm.check(plan_setup(), "")
    assert ok and "ChatGPT plan of person@example.com" in detail
    ok, detail = llm.check(plan_setup(model="gpt-hidden"), "")
    assert not ok and "gpt-test" in detail


def test_sign_out_revokes_the_refresh_token(openai):
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    refresh = openai.refresh
    out = chatgpt_auth.sign_out()
    assert out["revoked"] and openai.revoked == [refresh] and not chatgpt_auth.status()["signed_in"]
    with pytest.raises(chatgpt_auth.SignInNeeded):
        chatgpt_auth.access_token()


@pytest.mark.skipif(sandbox.level()["state"] != "ok", reason="no working sandbox on this machine")
def test_a_whole_run_on_the_plan_adds_the_token_outside_the_sandbox(openai, loaded, data_folder):
    from backend.agent import Agent
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    agent = Agent(data_folder)
    try:
        email = agent.held_back()[0]
        setup = {"llm": plan_setup(api_key=""), "redaction": {"enabled": True, "always": [], "never": []}}
        result = agent.process(dict(email, id="app-id-1"), lambda _t: None, setup)
    finally:
        agent.close()
    assert result["status"] == "awaiting"
    calls = [r for r in openai.requests if r["path"] == "/v1/responses"]
    assert len(calls) == 2 and all(r["auth"] == f"Bearer {openai.access}" for r in calls)
    assert email["from_addr"] not in json.dumps([r["body"] for r in calls])
    assert [u.get("billing") for u in result["usage"]["agents"]] == ["chatgpt_plan", "chatgpt_plan"]
    # the token is in no database, log or checkpoint: only in the token store
    for path in data_folder.rglob("*"):
        if path.is_file() and path.name != "chatgpt_plan_token.json":
            assert openai.access.encode() not in path.read_bytes(), path.name


def test_the_plan_request_carries_the_model_and_the_reasoning_effort(openai):
    chatgpt_auth.sign_in(open_browser=browser, timeout=10)
    _, used = llm.ask(plan_setup(model="gpt-6.1-terra", reasoning_effort="high"), "", MESSAGES, "identify",
                      sleep=lambda _s: None)
    sent = [r for r in openai.requests if r["path"] == "/v1/responses"][-1]["body"]
    assert sent["model"] == "gpt-6.1-terra" and sent["reasoning"] == {"effort": "high"} and used["effort"] == "high"
    llm.ask({"auth": "chatgpt"}, "", MESSAGES, "identify", sleep=lambda _s: None)   # nothing chosen: the plan defaults
    sent = [r for r in openai.requests if r["path"] == "/v1/responses"][-1]["body"]
    assert sent["model"] == llm.PLAN_MODEL == "gpt-6.1-terra" and sent["reasoning"] == {"effort": "medium"}


def test_the_api_key_path_sends_reasoning_effort_only_where_it_is_taken(monkeypatch):
    import io
    import json
    import urllib.error
    sent = []
    answer = {"choices": [{"message": {"content": json.dumps({"x": 1})}}], "usage": {}}

    def post(url, key, body, timeout):
        sent.append(dict(body))
        if body.get("model") == "gpt-5-old" and "reasoning_effort" in body:
            raise urllib.error.HTTPError(url, 400, "bad", {}, io.BytesIO(b'{"error": "Unsupported parameter: reasoning_effort"}'))
        return answer

    monkeypatch.setattr(llm, "_post", post)
    monkeypatch.setattr(llm.schemas, "BY_NAME", {**llm.schemas.BY_NAME, "t": {"type": "object"}})
    _, used = llm.chat({"model": "gpt-5.4-mini", "reasoning_effort": "low"}, "k", MESSAGES, "t")
    assert sent[-1]["reasoning_effort"] == "low" and used["effort"] == "low"
    llm.chat({"model": "llama3"}, "k", MESSAGES, "t")
    assert "reasoning_effort" not in sent[-1]                     # not a model that thinks first
    _, used = llm.chat({"model": "gpt-5-old"}, "k", MESSAGES, "t")
    assert "reasoning_effort" not in sent[-1] and used["effort"] == ""   # refused once, then left out
