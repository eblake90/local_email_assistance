"""Brief item 1: the importer, the split, the filtered copies and the vectors."""
import fixtures
from backend import embedder, enron, ingest, redaction


def test_pair_from_enron_style_message():
    import random
    _, raw = fixtures.message(3, random.Random(1))
    pair = enron.pair_from_message(raw)
    assert pair["from_name"] == "Luca Borg"
    assert pair["subject"].startswith("Forecast numbers")
    assert "demand forecast" in pair["body"] and "Original Message" not in pair["body"]
    assert pair["reply"].startswith("Luca,") and "forecast is attached" in pair["reply"]
    assert pair["to"] == "dana.whitfield@example.com"
    assert pair["received"].startswith("2001-05-04T09:")


def test_messages_without_a_quoted_original_are_skipped():
    assert enron.pair_from_message(fixtures.not_a_reply(1)[1]) is None


def test_archive_gives_unique_pairs_and_respects_the_cap(tmp_path):
    archive = fixtures.make_archive(tmp_path / "mail.tar.gz", pairs=60)
    assert len(enron.pairs(archive, max_pairs=5000, per_mailbox=1000)) == 60      # 10 newsletters + 1 duplicate dropped
    assert len(enron.pairs(archive, max_pairs=25, per_mailbox=1000)) == 25


def test_ingest_splits_filters_and_embeds(loaded):
    db, counts = loaded
    assert counts["emails"] == 60 and counts["stored"] == 54 and counts["held_back"] == 6
    assert db.value("SELECT count(*) FROM emails WHERE split = 'knowledge'") == 54
    assert db.value("SELECT count(*) FROM embeddings") == 54                     # the held-back 10% is not embedded
    assert db.value("SELECT count(*) FROM replies WHERE author = 'human'") == 54  # and its real replies are not stored
    assert db.value("SELECT count(*) FROM emails_filtered") == 60
    assert db.value("PRAGMA foreign_key_check") is None
    raw = db.one("SELECT e.body, f.body AS filtered, c.name FROM emails e JOIN emails_filtered f ON f.email_id = e.id"
                 " JOIN contacts c ON c.id = e.from_contact_id WHERE c.name = 'Maria Camilleri' LIMIT 1")
    assert "Maria Camilleri" in raw["body"]
    assert "Camilleri" not in raw["filtered"] and "<PERSON_1>" in raw["filtered"]   # numbered per email
    vector = embedder.unpack(db.value("SELECT vector FROM embeddings LIMIT 1"))
    assert vector.shape == (384,) and abs(float(vector @ vector) - 1.0) < 1e-4


def test_same_file_gives_the_same_split(loaded, tmp_path):
    db, _ = loaded
    first = {r[0] for r in db.all("SELECT id FROM emails WHERE split = 'held_back'")}
    archive = fixtures.make_archive(tmp_path / "again.tar.gz")
    ingest.ingest(db, ingest.read_file(archive.name, archive), archive.name)
    assert {r[0] for r in db.all("SELECT id FROM emails WHERE split = 'held_back'")} == first


def test_run_map_hides_and_restores():
    m = redaction.RunMap(True, redaction.known_from("Maria Camilleri", "maria.camilleri@example.com"))
    hidden = m.hide("Maria asked whether maria.camilleri@example.com is right. Call +356 2123 4567.")
    assert "Maria" not in hidden and "example.com" not in hidden and "<PERSON_1>" in hidden
    assert m.restore(hidden).startswith("Maria asked whether maria.camilleri@example.com")
    assert m.hide(hidden) == hidden                       # placeholders are left alone the second time
    assert redaction.RunMap(False).hide("Maria Camilleri") == "Maria Camilleri"


def test_each_email_is_filtered_once_with_its_own_markers():
    emails = [{"from_name": "Maria Camilleri", "from_addr": "maria.camilleri@example.com", "to": "me@work.example",
               "subject": "Hello from Maria", "body": "Hi, Maria here. Call me on +356 2123 4567.",
               "reply": "Thanks Maria, will do.", "attachments": [{"name": "Maria CV.pdf", "type": "pdf", "size": 9}]},
              {"from_name": "Joe Borg", "from_addr": "joe@friends.example", "to": "me@work.example",
               "subject": "Lunch", "body": "Joe Borg here, lunch at noon?", "reply": "", "attachments": []}]
    first, second = redaction.mark_many(emails, {"enabled": True, "always": [], "never": ["@friends.example",
                                                                                         "me@work.example"]})
    f = first["fields"]
    assert first["on"] and f["from_name"] == "<PERSON_1>" and f["from_addr"] == "<EMAIL_ADDRESS_1>"
    # one numbering per email: the first name gets its own marker, the same one in body, reply and attachment name
    assert f["body"] == "Hi, <PERSON_2> here. Call me on <PHONE_NUMBER_1>." and f["reply"] == "Thanks <PERSON_2>, will do."
    assert f["attachments"][0]["name"] == "<PERSON_2> CV.pdf" and "Maria" not in str(f)
    key = {ph: value for ph, value, _ in first["key"]}
    assert key["<PERSON_1>"] == "Maria Camilleri" and key["<EMAIL_ADDRESS_1>"] == "maria.camilleri@example.com"
    back = redaction.RunMap.from_key(True, [(ph, v) for ph, v, _ in first["key"]])
    assert back.restore(f["reply"]) == "Thanks Maria, will do." and back.items == first["items"] == 4
    # everyone on the second email is on the Never hide list: stored as it is, with no key
    assert second["on"] is False and second["key"] == [] and second["fields"]["body"] == emails[1]["body"]
    assert "Never" in second["why"]


def test_hide_rules_decide_per_email():
    e = {"from_addr": "a@client.example", "to": "me@work.example"}
    assert redaction.decide(e, {"enabled": False, "always": ["@client.example"]})["on"] is True
    assert redaction.decide(e, {"enabled": True, "never": ["@client.example", "me@work.example"]})["on"] is False
    assert redaction.decide(e, {"enabled": True, "never": ["@client.example"]})["on"] is True     # not everyone
    assert redaction.decide(e, {"enabled": False})["on"] is False


def test_import_reports_every_step_and_a_cancel_during_the_save_changes_nothing(loaded, tmp_path):
    """The import's progress bar, and its Cancel: the save is one transaction over both files, so stopping part way
    leaves raw.sqlite and filtered.sqlite exactly as they were."""
    import pytest
    db, _ = loaded
    count = lambda: [db.value(f"SELECT count(*) FROM {t}") for t in ("emails", "emails_filtered", "embeddings")]  # noqa: E731
    before = count()
    archive = fixtures.make_archive(tmp_path / "bigger.tar.gz", pairs=300)
    seen = []

    def progress(what, done, total, **info):
        seen.append((info.get("phase"), done, total, info))
        if info.get("phase") == "save" and done >= 500:
            raise KeyboardInterrupt      # stands in for the app's ImportCancelled

    emails = ingest.read_file(archive.name, archive, 5000, progress)
    reads = [s for s in seen if s[0] == "read"]
    assert reads and reads[-1][3]["read"] == reads[-1][3]["size"] > 0 and reads[-1][3]["scanned"] > 300
    emails = [dict(e, subject=f"{e['subject']} ({i})") for i, e in enumerate(emails * 3)]   # past 500 to save
    with pytest.raises(KeyboardInterrupt):
        ingest.ingest(db, emails, archive.name, progress)
    assert {s[0] for s in seen} >= {"read", "hide", "embed", "save"}
    assert count() == before
