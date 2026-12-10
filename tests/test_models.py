"""The two local models: nothing is downloaded until a person approves it, then the download runs in the background."""
import time

import pytest

from backend import config, embedder, model_setup, redaction


@pytest.fixture()
def fresh(data_folder, monkeypatch):
    monkeypatch.setattr(model_setup, "allowed", __import__("threading").Event())
    monkeypatch.setattr(model_setup, "_jobs", {})
    return data_folder


def wait_for(which, state="ready"):
    for _ in range(200):
        m = next(x for x in model_setup.status()["models"] if x["id"] == which)
        if m["state"] in (state, "failed"):
            return m
        time.sleep(0.02)
    raise AssertionError(f"{which} did not finish")


def test_the_embedding_model_is_never_downloaded_without_approval(fresh):
    status = model_setup.status()
    emb = next(m for m in status["models"] if m["id"] == "embedding")
    assert not emb["present"] and emb["state"] == "missing" and status["needs_approval"]
    assert emb["size_mb"] == 67 and "Hugging Face" in emb["source"]
    with pytest.raises(RuntimeError, match="approve its download"):
        embedder.FastEmbedder()._load()
    assert not (config.data_dir() / "models").exists()          # nothing was fetched


def test_an_approved_download_runs_in_the_background_and_then_the_model_is_there(fresh, monkeypatch):
    class Fake:
        def _load(self):
            assert model_setup.allowed.is_set()                   # the approval is what lets it download
            folder = config.data_dir() / "models" / "models--qdrant--bge-small"
            folder.mkdir(parents=True)
            (folder / "model_optimized.onnx").write_bytes(b"x" * 1000)
    monkeypatch.setattr(embedder, "get", lambda: Fake())
    changes = []
    model_setup.download("embedding", lambda: changes.append(1))
    m = wait_for("embedding")
    for _ in range(200):                 # the model file is there a moment before the worker reports the change
        if changes:
            break
        time.sleep(0.02)
    assert m["state"] == "ready" and m["present"] and changes


def test_the_spacy_model_is_installed_on_approval_and_the_filter_reloads(fresh, monkeypatch):
    import spacy.cli
    asked, reset = [], []
    monkeypatch.setattr(spacy.cli, "download", lambda name, *rest: asked.append((name, rest)))
    monkeypatch.setattr(redaction, "reset", lambda: reset.append(1))
    model_setup.download("spacy")
    for _ in range(200):
        if model_setup._jobs["spacy"]["state"] != "downloading":
            break
        time.sleep(0.02)
    assert reset == [1] and model_setup._jobs["spacy"]["state"] == "ready"
    name, rest = asked[0]       # installed into the data folder, not the Python environment
    assert name == "en_core_web_md" and rest[3:5] == ("--target", str(model_setup.spacy_dir())) and "--no-deps" in rest
    assert model_setup.spacy_dir() == config.data_dir() / "models" / "spacy"


def test_a_spacy_model_saved_in_the_data_folder_is_found_by_any_python_environment(fresh, monkeypatch):
    import importlib.util
    import sys
    monkeypatch.setattr(sys, "path", list(sys.path))
    package = model_setup.spacy_dir() / "en_core_web_test_saved"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    assert importlib.util.find_spec("en_core_web_test_saved") is None
    model_setup.use_saved_spacy()
    model_setup._refresh_imports()
    assert importlib.util.find_spec("en_core_web_test_saved") is not None


def test_an_unknown_model_is_refused(fresh):
    with pytest.raises(ValueError):
        model_setup.download("something-else")


def test_dropping_emails_without_the_spacy_model_asks_for_the_download_or_waits_for_it(fresh, monkeypatch):
    import importlib
    import sys
    sys.path.insert(0, str(config.app_dir()))
    app = importlib.import_module("app")
    handler = next(c for c in vars(app).values() if isinstance(c, type) and hasattr(c, "_wait_for_spacy"))
    monkeypatch.setattr(model_setup, "spacy_present", lambda: (False, False))
    monkeypatch.setattr(model_setup, "downloading", lambda which: False)
    monkeypatch.setitem(app.store.setup, "redaction", {"enabled": True, "always": [], "never": []})
    assert "Press Download" in handler._wait_for_spacy("emails.zip")
    monkeypatch.setitem(app.store.setup, "redaction", {"enabled": False, "always": [], "never": []})
    assert handler._wait_for_spacy("emails.zip") == ""             # nothing is hidden, so no model is needed
    monkeypatch.setitem(app.store.setup, "redaction", {"enabled": True, "always": [], "never": []})
    calls = iter([True, False])                                     # a download already running: wait for it
    monkeypatch.setattr(model_setup, "downloading", lambda which: next(calls, False))
    present = iter([(False, False), (True, False)])
    monkeypatch.setattr(model_setup, "spacy_present", lambda: next(present))
    assert handler._wait_for_spacy("emails.zip") == ""


def test_the_setup_command_downloads_whatever_is_missing(fresh, monkeypatch, capsys):
    got = []
    monkeypatch.setattr(model_setup, "_download_embedding", lambda job: got.append("embedding"))
    monkeypatch.setattr(model_setup, "_download_spacy", lambda job: got.append("spacy"))
    monkeypatch.setattr(model_setup, "embedding_present", lambda: (False, False))
    monkeypatch.setattr(model_setup, "spacy_present", lambda: (True, False))
    model_setup.main()
    assert got == ["embedding"] and "already here" in capsys.readouterr().out
