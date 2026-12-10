"""The sandboxed agent process.

    python -m backend.child        (started by the broker, inside the sandbox)

It runs the LangGraph flow for ONE email and then ends. It has no network, no files and no API key. Its only
contact with the outside is one pipe to the broker: it writes a request as a line of JSON and reads the answer as a
line of JSON. The broker decides whether each request is allowed.

    child -> broker   {"id": 3, "op": "mcp", "step": "retrieve", "server": "database", "tool": "search_similar", ...}
    broker -> child   {"id": 3, "ok": true, "data": {...}}       or   {"id": 3, "ok": false, "error": "refused: ..."}
"""
from __future__ import annotations

import json
import sys
import threading


class Refused(RuntimeError):
    """The broker said no."""


class Pipe:
    """The child's end of the pipe. One request at a time (LangGraph saves checkpoints from a helper thread)."""

    def __init__(self, reader, writer) -> None:
        self.reader, self.writer = reader, writer
        self.lock = threading.Lock()
        self.count = 0

    def send(self, message: dict) -> None:
        self.writer.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.writer.flush()

    def request(self, op: str, **fields):
        with self.lock:
            self.count += 1
            self.send({"id": self.count, "op": op, **fields})
            line = self.reader.readline()
            if not line:
                raise Refused("the broker closed the pipe")
            answer = json.loads(line)
            if not answer.get("ok"):
                raise Refused(answer.get("error") or "refused")
            return answer.get("data")

    # what the graph uses (graph.Gateway)
    def mcp(self, step: str, server: str, tool: str, args: dict) -> dict:
        return self.request("mcp", step=step, server=server, tool=tool, args=args) or {}

    def llm(self, agent: str, messages: list[dict], schema: str) -> dict:
        return self.request("llm", agent=agent, messages=messages, schema=schema) or {}

    def step(self, name: str, text: str, ms: int) -> None:
        self.request("step", name=name, text=text, ms=ms)


def main() -> None:
    reader = sys.stdin
    writer = sys.stdout
    sys.stdout = sys.stderr                 # a stray print() must never corrupt the pipe
    for stream in (reader, writer):
        stream.reconfigure(encoding="utf-8")
    pipe = Pipe(reader, writer)
    job = json.loads(reader.readline())     # {"job": "start" | "resume" | "rewrite", "thread": ..., "email_id": ..., "decision": ...}
    try:
        from langgraph.types import Command

        from . import graph
        from .checkpoint import BrokerSaver
        flow = graph.build(pipe, BrokerSaver(pipe.request))
        config = {"configurable": {"thread_id": job["thread"]}, "recursion_limit": 30}
        if job["job"] == "resume":
            state = flow.invoke(Command(resume=job["decision"]), config, durability="sync")
        elif job["job"] == "rewrite":      # back to wait_for_approval's exit with the note, waiting or rejected alike
            flow.update_state(config, {"decision": job["decision"], "status": "decided",
                                       "check": {"ok": True, "problems": [], "tries": 0}}, as_node="wait_for_approval")
            state = flow.invoke(None, config, durability="sync")
        else:
            state = flow.invoke({"email_id": job["email_id"]}, config, durability="sync")
        waiting = bool(state.pop("__interrupt__", None))
        pipe.send({"op": "done", "waiting": waiting, "state": state})
    except Exception as exc:
        pipe.send({"op": "failed", "error": f"{type(exc).__name__}: {exc}"})
        sys.exit(1)


if __name__ == "__main__":
    main()
