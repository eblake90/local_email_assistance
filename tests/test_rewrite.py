"""Rewrite with a note: agent 2 writes a new version from the reviewer's note, on a waiting or a rejected draft."""
import json

import pytest

from backend import broker, config, trace
from test_agent import agent, run_one, stub  # noqa: F401  (fixtures)
from test_agent import pytestmark  # noqa: F401  (needs the real sandbox)

NEW = "Hi <PERSON_1>,\n\nThank you for the invitation. I cannot make it this week; could we meet next week?\n\nRegards"


def last_write_prompt(stub) -> str:
    asks = [r["body"] for r in stub.requests if r["body"]["response_format"]["json_schema"]["name"] == "write"]
    return json.dumps(asks[-1]["messages"], ensure_ascii=False)


def test_rewrite_a_waiting_draft_then_approve_it(agent, stub, loaded):
    db, _ = loaded
    email, setup, first = run_one(agent, stub)
    stub.body = NEW
    out = agent.rewrite(first["trace_id"], "Decline politely and suggest next week.", setup)
    assert out["status"] == "awaiting" and out["rewritten"] == {"version": 2,
                                                                "note": "Decline politely and suggest next week."}
    assert "next week" in out["draft"]["body"] and "<PERSON_" not in out["draft"]["body"]
    assert out["draft"]["to"] == first["draft"]["to"] and out["similar"] == first["similar"]
    prompt = last_write_prompt(stub)
    assert "Instruction from the person reviewing this draft (follow it)" in prompt and "Decline politely" in prompt
    assert "Your previous draft" in prompt and "I will check and come back to you" in prompt
    rows = db.all("SELECT version, note FROM drafts d JOIN runs r ON r.id = d.run_id WHERE r.thread_key = ? "
                  "ORDER BY d.id", (first["trace_id"],))
    assert [(r["version"], r["note"]) for r in rows] == [(1, None), (2, "Decline politely and suggest next week.")]
    done = agent.decide(first["trace_id"], "approve", out["draft"]["body"], setup)
    assert done["status"] == "saved" and done["decision"] == "approved"
    assert db.value("SELECT body FROM replies WHERE email_id = ? ORDER BY id DESC LIMIT 1",
                    (first["db_id"],)) == out["draft"]["body"]
    names = [x for x in trace.read(agent.folder, first["trace_id"]) if x["kind"] == "run"]
    assert any(x["name"] == "rewrite" and x.get("version") == 2 for x in names)


def test_rewrite_after_reject_reopens_the_draft(agent, stub, loaded):
    db, _ = loaded
    _, setup, first = run_one(agent, stub)
    assert agent.decide(first["trace_id"], "reject", None, setup)["status"] == "rejected"
    stub.body = NEW
    out = agent.rewrite(first["trace_id"], "Shorter, and offer next week.", setup)
    assert out["status"] == "awaiting" and out["rewritten"]["version"] == 2
    assert db.value("SELECT status FROM runs WHERE thread_key = ?", (first["trace_id"],)) == "awaiting"
    assert agent.decide(first["trace_id"], "approve", out["draft"]["body"], setup)["status"] == "saved"


def test_the_note_is_filtered_before_chatgpt_sees_it(agent, stub):
    email, setup, first = run_one(agent, stub)
    real = email["from_name"]
    note = f"Tell {real} to call me on +356 7912 3456 next week."
    stub.body = NEW
    out = agent.rewrite(first["trace_id"], note, setup)
    prompt = last_write_prompt(stub)
    assert real not in prompt and "7912 3456" not in prompt and "<PERSON_1>" in prompt
    assert out["rewritten"]["note"] == note                    # the person's own words stay in raw.sqlite only


def test_at_most_three_rewrites(agent, stub):
    _, setup, first = run_one(agent, stub)
    for n in range(config.MAX_REWRITES):
        assert agent.rewrite(first["trace_id"], f"Version {n + 2}, please.", setup)["rewritten"]["version"] == n + 2
    with pytest.raises(broker.AgentError, match="already rewritten 3 times"):
        agent.rewrite(first["trace_id"], "One more.", setup)
    with pytest.raises(broker.AgentError, match="Write a note"):
        broker.rewrite(first["trace_id"], "  ", setup, agent.folder)
