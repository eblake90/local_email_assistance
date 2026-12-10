"""A stand-in LLM provider for the tests: a tiny local web server that speaks the OpenAI chat-completions format.

It keeps every request it receives, so tests can check exactly what would have left the computer. No real model.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class StubLLM:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.fail_next: list[int] = []          # HTTP codes to answer with first (e.g. [429, 429])
        self.identify = {"intent": "asks a question", "priority": "normal", "label": "Requests", "needs_reply": True,
                         "summary": "The sender asks for something.",
                         "event": {"found": False, "title": "", "date": "", "start": "", "end": "", "location": "",
                                   "timezone_note": "", "online": False}}
        self.use_tool = False
        self.attachment = {"needed": False, "what": ""}     # what agent 2 says about a file for the reply
        self.body = "Hi <PERSON_1>,\n\nThanks for your email. I will check and come back to you this week.\n\nRegards"
        self.lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with stub.lock:
                    stub.requests.append({"path": self.path, "auth": self.headers.get("Authorization", ""),
                                          "body": body})
                    code = stub.fail_next.pop(0) if stub.fail_next else 200
                if code != 200:
                    self.send_response(code)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    self.wfile.write(b'{"error": {"message": "slow down"}}')
                    return
                name = body["response_format"]["json_schema"]["name"]
                prompt = body["messages"][-1]["content"] + body["messages"][0]["content"]
                if name == "identify":
                    answer = stub.identify
                elif stub.use_tool and "No tool is available now" not in prompt:
                    answer = {"action": "use_tool", "tool": "suggest_follow_up", "meeting_minutes": 30,
                              "subject": "", "body": "", "attachment_needed": {"needed": False, "what": ""}}
                else:
                    answer = {"action": "draft", "tool": "none", "meeting_minutes": 0, "subject": "RE: your email",
                              "body": stub.body, "attachment_needed": dict(stub.attachment)}
                out = {"model": body["model"], "choices": [{"message": {"content": json.dumps(answer)}}],
                       "usage": {"prompt_tokens": len(json.dumps(body)) // 4, "completion_tokens": 40}}
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def setup(self, hide: bool = True) -> dict:
        return {"llm": {"base_url": self.url, "model": "stub-model", "api_key": "sk-test-key-123"},
                "redaction": {"enabled": hide, "always": [], "never": []}}

    def sent_text(self) -> str:
        """Everything that was sent to the provider, as one string."""
        return json.dumps([r["body"] for r in self.requests], ensure_ascii=False)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
