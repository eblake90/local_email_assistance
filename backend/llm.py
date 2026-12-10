"""The one place that talks to the LLM provider.

Any provider with an OpenAI-compatible "chat completions" address works: OpenAI itself, Azure OpenAI in an EU
region, Mistral, or a model on this computer (Ollama). The Setup tab gives the base URL, the model and the key.

Only the broker calls this. The sandboxed agent cannot: it has no network and never sees the key.

  - store = false: the provider is asked not to keep the conversation.
  - structured output: the provider is asked for JSON in an exact shape (json_schema, strict). Providers that do
    not support that are asked for plain JSON instead, and the answer is still checked against the shape here.
  - "slow down" answers (HTTP 429) and short outages (5xx) are retried with growing pauses.

With "Continue with ChatGPT" (setup llm.auth = "chatgpt") the same call runs on the person's ChatGPT plan instead:
OpenAI's Responses API with the plan's access token, store false and stream true, as OpenAI's guide for local apps
requires (instructions instead of system messages; no temperature or max_output_tokens). When the plan's limit for
this app is reached, OpenAI never switches to another billing path by itself, and neither does this code: it stops
and says so. The person can switch back to the API key on the Setup tab.
"""
from __future__ import annotations

import json
import random
import re
import time
import urllib.error
import urllib.request

from . import config, schemas

DEFAULT_BASE_URL = "https://api.openai.com/v1"
PLAN_LIMIT_CODES = {"subscription_sharing_usage_limit_exceeded"}
_plain_json: set[str] = set()       # base URLs that turned down json_schema / store


class LLMError(RuntimeError):
    def __init__(self, message: str, status_code: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code      # the app looks at this to decide whether to retry later
        self.code = code                    # e.g. subscription_sharing_usage_limit_exceeded


def base_url(llm_setup: dict) -> str:
    return (llm_setup.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")


API_MODEL = "gpt-5.4-mini"        # default with an API key
PLAN_MODEL = "gpt-6.1-terra"       # default on the ChatGPT plan (Codex); gpt-5.4-mini is refused there
EFFORTS = ("low", "medium", "high")
_REASONING = re.compile(r"^(gpt-5|gpt-6|o\d)")   # model families that take a reasoning effort
_no_effort: set[tuple[str, str]] = set()         # (provider address, model) that refused reasoning_effort


def effort(llm_setup: dict) -> str:
    """How hard the model thinks: low, medium (default) or high."""
    value = str(llm_setup.get("reasoning_effort") or "medium").lower()
    return value if value in EFFORTS else "medium"


def default_model(llm_setup: dict) -> str:
    return PLAN_MODEL if uses_plan(llm_setup) else API_MODEL


def uses_plan(llm_setup: dict) -> bool:
    return llm_setup.get("auth") == "chatgpt"


def provider_name(llm_setup: dict) -> str:
    if uses_plan(llm_setup):
        return "The LLM (OpenAI, on your ChatGPT plan)"
    url = base_url(llm_setup)
    if "api.openai.com" in url:
        return "The LLM (OpenAI API)"
    host = url.split("//")[-1].split("/")[0]
    return "LLM on this computer" if host.split(":")[0] in ("localhost", "127.0.0.1") else f"LLM provider ({host})"


def _post(url: str, key: str, body: dict, timeout: float) -> dict:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def chat(llm_setup: dict, key: str, messages: list[dict], schema_name: str, sleep=time.sleep) -> tuple[dict, dict]:
    """One call. Returns (the JSON answer, {"model", "input_tokens", "output_tokens", "seconds", "retries"})."""
    url = base_url(llm_setup)
    model = llm_setup.get("model") or API_MODEL
    level = effort(llm_setup)
    schema = schemas.BY_NAME[schema_name]
    started = time.perf_counter()
    retries = 0
    while True:
        body: dict = {"model": model, "messages": messages}
        if _REASONING.match(model) and (url, model) not in _no_effort:
            body["reasoning_effort"] = level
        if url in _plain_json:
            body["response_format"] = {"type": "json_object"}
        else:
            body["store"] = False
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": schema_name, "strict": True, "schema": schema}}
        try:
            data = _post(url + "/chat/completions", key, body, config.LLM_TIMEOUT)
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            if exc.code == 400 and "reasoning_effort" in body and "reasoning_effort" in detail:
                _no_effort.add((url, model))              # this model or provider takes no reasoning effort
                continue
            if exc.code == 400 and url not in _plain_json and any(
                    w in detail for w in ("response_format", "json_schema", "store", "strict")):
                _plain_json.add(url)                      # this provider wants the simpler request
                continue
            if exc.code in (429, 500, 502, 503, 504) and retries < config.LLM_TRIES - 1:
                retries += 1
                wait = exc.headers.get("Retry-After", "") if exc.headers else ""
                sleep(min(float(wait), 30.0) if wait.replace(".", "", 1).isdigit()
                      else min(2 ** retries, 20) + random.random())
                continue
            if exc.code == 401:
                raise LLMError("The LLM provider did not accept the API key.", 401) from exc
            raise LLMError(f"The LLM provider answered {exc.code}: {detail[:200]}", exc.code) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if retries < config.LLM_TRIES - 1:
                retries += 1
                sleep(min(2 ** retries, 20) + random.random())
                continue
            raise LLMError(f"The LLM provider could not be reached: {exc}") from exc
    message = (data.get("choices") or [{}])[0].get("message") or {}
    if message.get("refusal"):
        raise LLMError("The model declined to answer: " + str(message["refusal"])[:200])
    text = (message.get("content") or "").strip()
    if text.startswith("```"):                             # some models wrap JSON in a code fence
        text = text.strip("`").removeprefix("json").strip()
    try:
        answer = json.loads(text)
    except ValueError as exc:
        raise LLMError("The model did not answer with JSON.") from exc
    usage = data.get("usage") or {}
    return answer, {"model": data.get("model") or model, "input_tokens": int(usage.get("prompt_tokens") or 0),
                    "output_tokens": int(usage.get("completion_tokens") or 0),
                    "seconds": round(time.perf_counter() - started, 3), "retries": retries,
                    "effort": level if "reasoning_effort" in body else ""}


def _answer_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        return json.loads(text)
    except ValueError as exc:
        raise LLMError("The model did not answer with JSON.") from exc


def plan_chat(llm_setup: dict, token: str, messages: list[dict], schema_name: str,
              sleep=time.sleep) -> tuple[dict, dict]:
    """One call on the person's ChatGPT plan (Responses API, streamed). Same return value as chat()."""
    from . import chatgpt_auth
    model = llm_setup.get("model") or PLAN_MODEL
    level = effort(llm_setup)
    instructions = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    body = {"model": model, "store": False, "stream": True, "reasoning": {"effort": level},
            "input": [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"],
            "text": {"format": {"type": "json_schema", "name": schema_name, "strict": True,
                                "schema": schemas.BY_NAME[schema_name]}}}
    if instructions:
        body["instructions"] = instructions
    started, retries = time.perf_counter(), 0
    while True:
        req = urllib.request.Request(chatgpt_auth.API_BASE + "/responses", data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json",
                                                             "Accept": "text/event-stream",
                                                             "Authorization": f"Bearer {token}"})
        try:
            done, failed = None, None
            with urllib.request.urlopen(req, timeout=config.LLM_TIMEOUT) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    event = json.loads(payload)
                    kind = event.get("type", "")
                    if kind == "response.completed":
                        done = event.get("response") or {}
                        break
                    if kind in ("response.failed", "response.incomplete", "error"):
                        failed = (event.get("response") or {}).get("error") or event.get("error") or \
                            {"code": kind, "message": str((event.get("response") or {}).get("incomplete_details"))}
                        break
            if failed:
                code = str(failed.get("code") or "")
                if code == "subscription_sharing_usage_unavailable" and retries < config.LLM_TRIES - 1:
                    retries += 1
                    sleep(min(2 ** retries, 20) + random.random())
                    continue
                raise LLMError(_plan_message(code, failed.get("message", "")), 429 if code in PLAN_LIMIT_CODES
                               else 0, code)
            if done is None:
                raise LLMError("The answer from the LLM stopped before it was complete.")
            break
        except urllib.error.HTTPError as exc:
            try:
                err = (json.loads(exc.read() or b"{}").get("error") or {})
            except ValueError:
                err = {}
            code = str(err.get("code") or "")
            if (exc.code == 503 or code == "subscription_sharing_usage_unavailable") and retries < config.LLM_TRIES - 1:
                retries += 1
                sleep(min(2 ** retries, 20) + random.random())
                continue
            if exc.code == 429 and code not in PLAN_LIMIT_CODES and retries < config.LLM_TRIES - 1:
                retries += 1                                     # an ordinary "slow down", not the plan limit
                sleep(min(2 ** retries, 20) + random.random())
                continue
            raise LLMError(_plan_message(code, err.get("message", "")) if code else
                           f"The LLM provider answered {exc.code}.", exc.code, code) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if retries < config.LLM_TRIES - 1:
                retries += 1
                sleep(min(2 ** retries, 20) + random.random())
                continue
            raise LLMError(f"The LLM provider could not be reached: {exc}") from exc
    text = "".join(part.get("text", "") for item in done.get("output") or [] if item.get("type") == "message"
                   for part in item.get("content") or [] if part.get("type") == "output_text")
    refusal = [part.get("refusal") for item in done.get("output") or [] for part in item.get("content") or []
               if part.get("type") == "refusal"]
    if refusal and not text:
        raise LLMError("The model declined to answer: " + str(refusal[0])[:200])
    usage = done.get("usage") or {}
    return _answer_json(text), {"model": done.get("model") or model, "input_tokens": int(usage.get("input_tokens") or 0),
                                "output_tokens": int(usage.get("output_tokens") or 0),
                                "seconds": round(time.perf_counter() - started, 3), "retries": retries,
                                "billing": "chatgpt_plan", "effort": level}


def _plan_message(code: str, message: str) -> str:
    return {
        "subscription_sharing_usage_limit_exceeded":
            "Your ChatGPT plan's limit for this app is reached. Manage it in ChatGPT, Settings, Usage, or switch the "
            "Setup tab to your API key.",
        "subscription_sharing_usage_unavailable": "ChatGPT could not check your plan's usage right now. Try again later.",
        "subscription_sharing_user_not_eligible":
            "This ChatGPT account cannot share its plan with other apps (a paid Go, Plus or Pro plan is needed, or a "
            "Business plan whose admin allows it).",
        "subscription_sharing_route_not_supported": "Using a ChatGPT plan is not available here.",
        "subscription_sharing_unsupported_capability": "ChatGPT plan usage does not support part of this request.",
        "subscription_sharing_invalid_user": "The ChatGPT sign-in is no longer valid. Please sign in again.",
    }.get(code, f"ChatGPT refused the request ({code}): {message[:200]}")


def ask(llm_setup: dict, key: str, messages: list[dict], schema_name: str, sleep=time.sleep) -> tuple[dict, dict]:
    """What the broker calls: the ChatGPT plan when the person chose it, else the API key (or any OpenAI-compatible
    provider). At the plan's limit it stops; it never moves to the key by itself."""
    if not uses_plan(llm_setup):
        answer, used = chat(llm_setup, key, messages, schema_name, sleep)
        return answer, {**used, "billing": "api_key"}
    from . import chatgpt_auth
    try:
        return plan_chat(llm_setup, chatgpt_auth.access_token(), messages, schema_name, sleep)
    except chatgpt_auth.SignInNeeded as exc:
        raise LLMError(str(exc), 401, "sign_in_needed") from exc


def check(llm_setup: dict, key: str) -> tuple[bool, str]:
    """For the Setup tab's Test button: one tiny call."""
    plan_note = ""
    if uses_plan(llm_setup):
        from . import chatgpt_auth
        try:
            token = chatgpt_auth.access_token()
            available = chatgpt_auth.models(token)
        except chatgpt_auth.SignInNeeded as exc:
            return False, str(exc)
        except Exception as exc:
            return False, f"ChatGPT did not answer the model list: {exc}"
        chosen = llm_setup.get("model")
        if available and chosen not in available:
            return False, (f"Your ChatGPT plan does not offer the model {chosen}. Choose one of: "
                           + ", ".join(available[:8]) + ".")
        who = chatgpt_auth.status().get("email") or "your account"
        plan_note = f" Using the ChatGPT plan of {who}; usage counts against that plan's weekly limit for this app."
    try:
        answer, usage = ask(llm_setup, key, [
            {"role": "system", "content": "Answer with JSON only."},
            {"role": "user", "content": "Classify this email: 'Lunch on Friday? Tell me if you can come.'"}],
            "identify", sleep=lambda _s: None)
    except LLMError as exc:
        return False, str(exc)
    wrong = schemas.problems(answer, schemas.IDENTIFY)
    if wrong:
        return False, f"{provider_name(llm_setup)} answered, but not in the requested shape: {wrong[0]}"
    return True, (f"{provider_name(llm_setup)} answered with model {usage['model']} in {usage['seconds']} s, in the "
                  f"requested JSON shape. Storage of the conversation was switched off in the request.{plan_note}")
