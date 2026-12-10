"""Shared test set-up. Tests never touch the real data folder, the real embedding model or a real LLM provider."""
import os
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tests"))
os.environ["EMAIL_ASSISTANT_EMBEDDER"] = "hash"       # a stand-in for the embedding model (cannot be downloaded in CI)


@pytest.fixture()
def data_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    from backend import config, db
    folder = config.data_dir()
    yield folder
    db.forget(folder)


@pytest.fixture()
def loaded(data_folder, tmp_path):
    """A data folder with 60 made-up email + reply pairs imported (54 knowledge, 6 held back)."""
    import fixtures
    from backend import db, ingest
    archive = fixtures.make_archive(tmp_path / "enron_mail_test.tar.gz")
    database = db.get(data_folder)
    counts = ingest.ingest(database, ingest.read_file(archive.name, archive), archive.name)
    return database, counts
