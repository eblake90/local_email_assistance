"""Structured logs: one JSON line per step of every run, in trace.jsonl in the data folder.

Each run has a trace id (the same id as its LangGraph thread and its row in `runs`), so everything that happened to
one email can be pulled out with one search. The lines hold names, timings, token counts and yes/no outcomes. They
never hold email text, subjects, senders or addresses.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import config

_lock = threading.Lock()


def path(folder: Path | None = None) -> Path:
    return Path(folder or config.data_dir()) / "trace.jsonl"


def write(folder: Path | None, trace_id: str, email_id: str, kind: str, name: str, **fields) -> dict:
    """kind: "step" | "llm" | "mcp" | "refused" | "run"."""
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "trace": trace_id, "email_id": email_id, "kind": kind,
            "name": name, **fields}
    with _lock:
        with path(folder).open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    return line


def read(folder: Path | None = None, trace_id: str | None = None, limit: int = 2000) -> list[dict]:
    p = path(folder)
    if not p.exists():
        return []
    out = []
    for raw in p.read_text("utf-8").splitlines()[-limit * 20:]:
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if trace_id is None or line.get("trace") == trace_id:
            out.append(line)
    return out[-limit:]


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]


def stats(folder: Path | None = None) -> dict:
    """Numbers for Agent monitoring: runs, errors, retries, average and p95 time per run and per step."""
    lines = read(folder, limit=20000)
    runs = [x for x in lines if x["kind"] == "run" and x["name"] == "start"]
    seconds = [x.get("seconds", 0.0) for x in runs if x.get("ok")]
    steps: dict[str, list[float]] = {}
    for x in lines:
        if x["kind"] == "step":
            steps.setdefault(x["name"], []).append(x.get("ms", 0) / 1000)
    return {
        "runs": len(runs), "errors": sum(1 for x in runs if not x.get("ok")),
        "refused_calls": sum(1 for x in lines if x["kind"] == "refused"),
        "retries": sum(x.get("retries", 0) for x in lines if x["kind"] == "llm"),
        "input_tokens": sum(x.get("input_tokens", 0) for x in lines if x["kind"] == "llm"),
        "output_tokens": sum(x.get("output_tokens", 0) for x in lines if x["kind"] == "llm"),
        "avg_seconds": round(sum(seconds) / len(seconds), 2) if seconds else 0.0,
        "p95_seconds": round(_p95(seconds), 2),
        "steps": {name: {"count": len(v), "avg_seconds": round(sum(v) / len(v), 3), "p95_seconds": round(_p95(v), 3)}
                  for name, v in steps.items()},
    }
