"""Full reset: every stored email and everything made from them goes; models stay; sign-ins stay unless asked."""
import json

import pytest

from backend import config, db as database, ingest
from backend.agent import Agent


@pytest.fixture()
def no_keychain():
    import keyring
    from keyring.backends import fail
    before = keyring.get_keyring()
    keyring.set_keyring(fail.Keyring())
    yield
    keyring.set_keyring(before)


def fill_extras(folder):
    for name in ("trace.jsonl",):
        (folder / name).write_text('{"x": 1}\n')
    (folder / "models").mkdir(exist_ok=True)
    (folder / "models" / "model_optimized.onnx").write_bytes(b"model")
    (folder / "settings.json").write_text(json.dumps({"llm": {"model": "gpt-test"}}))
    (folder / "google_gmail_token.json").write_text('{"refresh_token": "r"}')
    (folder / "chatgpt_plan_token.json").write_text('{"client_id": "oaiapp_x"}')


def test_plan_lists_what_goes_and_what_stays_and_changes_nothing(loaded, data_folder):
    fill_extras(data_folder)
    agent = Agent(data_folder)
    plan = agent.plan_reset()
    assert config.DB_NAME in plan["files"] and "trace.jsonl" in plan["files"] and plan["confirm_word"] == "RESET"
    assert "settings.json" not in plan["files"] and any("models" in k for k in plan["keep"])
    assert "SSD" in plan["note"]
    assert "settings.json" in agent.plan_reset(sign_out=True)["files"]
    assert database.get(data_folder).value("SELECT count(*) FROM emails") > 0


def test_full_reset_scrubs_the_emails_and_keeps_models_settings_and_sign_ins(loaded, data_folder, no_keychain):
    db, counts = loaded
    assert db.value("SELECT count(*) FROM embeddings") > 0
    fill_extras(data_folder)
    agent = Agent(data_folder)
    out = agent.full_reset()
    assert config.DB_NAME in out["deleted"] and config.FILTERED_DB_NAME in out["deleted"]
    fresh = database.get(data_folder)
    for table in ("emails", "replies", "emails_filtered", "replies_filtered", "embeddings", "runs", "checkpoints",
                  "preferences", "contact_notes", "org_facts", "contacts", "threads"):
        assert fresh.value(f"SELECT count(*) FROM {table}") == 0, table
    for name in ("trace.jsonl",):
        assert not (data_folder / name).exists(), name
    for name in ("settings.json", "google_gmail_token.json", "chatgpt_plan_token.json", "models/model_optimized.onnx"):
        assert (data_folder / name).exists(), name
    # the empty databases work straight away, for real mail
    eid = ingest.add_incoming(fresh, {"from_addr": "ann@acme.com", "from_name": "Ann", "subject": "Hi", "body": "Hello"},
                              source="gmail")
    assert fresh.value("SELECT count(*) FROM emails_filtered WHERE email_id = ?", (eid,)) == 1
    agent.close()


def test_full_reset_with_sign_out_also_clears_settings_and_sign_ins(loaded, data_folder, no_keychain):
    fill_extras(data_folder)
    agent = Agent(data_folder)
    out = agent.full_reset(sign_out=True)
    for name in ("settings.json", "google_gmail_token.json", "chatgpt_plan_token.json"):
        assert not (data_folder / name).exists(), name
    assert (data_folder / "models" / "model_optimized.onnx").exists()
    assert "chatgpt" in out["signed_out"]
    agent.close()
