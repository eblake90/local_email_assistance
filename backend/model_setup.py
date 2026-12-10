"""The two local models, downloaded once and only after a person says yes.

  - the embedding model (bge-small, about 67 MB, from Hugging Face), which turns each email into a vector;
  - the spaCy English model (en_core_web_md, about 35 MB, from spaCy's model releases on GitHub), which the "Hide
    personal details" filter (Presidio) uses to find names and places.

Both are kept in the app's data folder (models/), so a new Python environment or a full reset keeps them; only the
one-file build carries its own. Both run on this computer with no internet once they are here. Nothing is downloaded behind the person's back: until
the Setup tab's Download button is pressed, the embedder only loads a model that is already on disk. The one-file
build ships both models, so it never asks.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from . import config

SPACY_MODEL = "en_core_web_md"           # the same model the one-file build ships
SPACY_ANY = ("en_core_web_lg", "en_core_web_md", "en_core_web_sm")
MODELS = {
    "embedding": {"name": config.EMBED_MODEL, "purpose": "turns each email into a vector, so similar emails can be found",
                  "size_mb": 67, "source": "Hugging Face (Qdrant/bge-small-en-v1.5-onnx-Q)"},
    "spacy": {"name": f"spaCy {SPACY_MODEL}", "purpose": "finds names and places for Hide personal details",
              "size_mb": 35, "source": "spaCy's model releases on GitHub (explosion/spacy-models)"},
}

allowed = threading.Event()              # set once a person approved a download of the embedding model
_jobs: dict[str, dict] = {}
_lock = threading.Lock()


def _bundled_models() -> Path:
    return config.app_dir() / "models"


def _cache() -> Path:
    return config.data_dir() / "models"


def _folder_bytes(folder: Path) -> int:
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file()) if folder.exists() else 0


def embedding_present() -> tuple[bool, bool]:
    """(present, bundled)"""
    if _bundled_models().exists():
        return True, True
    return any(_cache().rglob("model_optimized.onnx")), False


_imports = threading.Lock()


def _refresh_imports() -> None:
    """One thread at a time: two threads clearing Python's import caches together can fail with a KeyError."""
    with _imports:
        importlib.invalidate_caches()


def spacy_dir() -> Path:
    """Where the spaCy model is installed: the data folder, next to the embedding model, not the Python environment,
    so a new environment (such as a fresh .venv) still finds it."""
    return _cache() / "spacy"


def use_saved_spacy() -> None:
    """Lets Python import a spaCy model saved in the data folder."""
    folder = str(spacy_dir())
    if spacy_dir().exists() and folder not in sys.path:
        sys.path.append(folder)


def spacy_present() -> tuple[bool, bool]:
    use_saved_spacy()
    _refresh_imports()
    found = any(importlib.util.find_spec(m) for m in SPACY_ANY)
    return found, bool(getattr(sys, "frozen", False)) and found


def status() -> dict:
    out = []
    for key, info in MODELS.items():
        present, bundled = embedding_present() if key == "embedding" else spacy_present()
        job = _jobs.get(key, {})
        out.append({"id": key, **info, "present": present, "bundled": bundled,
                    "state": "ready" if present else job.get("state", "missing"),
                    "done_mb": job.get("done_mb", 0), "error": job.get("error", "")})
    return {"models": out, "needs_approval": any(m["state"] in ("missing", "failed") for m in out),
            "offline_after": "Both run on this computer with no internet once downloaded."}


def _download_embedding(job: dict) -> None:
    from . import embedder
    allowed.set()
    watching = threading.Event()

    def watch() -> None:                  # fastembed shows no progress of its own: count the bytes on disk
        while not watching.wait(0.5):
            job["done_mb"] = round(_folder_bytes(_cache()) / 1e6, 1)
    threading.Thread(target=watch, daemon=True).start()
    try:
        model = embedder.get()
        if hasattr(model, "_load"):
            model._load()
    finally:
        watching.set()
        job["done_mb"] = round(_folder_bytes(_cache()) / 1e6, 1)


def _download_spacy(job: dict) -> None:
    if getattr(sys, "frozen", False):
        raise RuntimeError("the one-file build ships its spaCy model; there is nothing to download")
    from spacy.cli import download as spacy_download   # the model package that fits this spaCy version
    spacy_dir().mkdir(parents=True, exist_ok=True)
    spacy_download(SPACY_MODEL, False, False, None, "--target", str(spacy_dir()), "--no-deps", "--upgrade",
                   "--quiet")
    use_saved_spacy()
    _refresh_imports()
    from . import redaction
    redaction.reset()


def downloading(which: str) -> bool:
    return _jobs.get(which, {}).get("state") == "downloading"


def download(which: str, on_change: Callable[[], None] = lambda: None) -> dict:
    """Starts downloading one model ("embedding" or "spacy") in the background. Call only after a person approved
    it. Returns status() at once; on_change() is called while it runs and when it ends."""
    if which not in MODELS:
        raise ValueError(f"unknown model {which}")
    with _lock:
        if _jobs.get(which, {}).get("state") == "downloading":
            return status()
        job = _jobs[which] = {"state": "downloading", "done_mb": 0, "error": "", "started": time.time()}

    def run() -> None:
        ticker = threading.Event()

        def tick() -> None:
            while not ticker.wait(1.0):
                on_change()
        threading.Thread(target=tick, daemon=True).start()
        try:
            (_download_embedding if which == "embedding" else _download_spacy)(job)
            job["state"] = "ready"
        except Exception as exc:
            job.update(state="failed", error=str(exc)[:300])
        finally:
            ticker.set()
            on_change()
    threading.Thread(target=run, name=f"download-{which}", daemon=True).start()
    return status()


def main() -> None:
    """python -m backend.model_setup: downloads both models now, into the app's data folder. Running it is the person's
    approval (the README's setup command does it), so the Setup tab never has to ask afterwards."""
    for key, fetch in (("embedding", _download_embedding), ("spacy", _download_spacy)):
        present = (embedding_present() if key == "embedding" else spacy_present())[0]
        info = MODELS[key]
        if present:
            print(f"{info['name']}: already here.")
            continue
        print(f"Downloading {info['name']} (about {info['size_mb']} MB) from {info['source']}...", flush=True)
        job = {"state": "downloading", "done_mb": 0, "error": ""}
        stop = threading.Event()

        def show() -> None:                                   # one line that counts up
            while not stop.wait(0.5):
                if job["done_mb"]:
                    print(f"\r  {job['done_mb']:.1f} of about {info['size_mb']} MB", end="", flush=True)
        threading.Thread(target=show, daemon=True).start()
        try:
            fetch(job)
        finally:
            stop.set()
            if job["done_mb"]:
                print()
        print(f"{info['name']}: ready. It runs on this computer with no internet from now on.", flush=True)


if __name__ == "__main__":
    # run the copy of this module that the rest of the app imports (backend.model_setup), not this __main__ copy:
    # otherwise the approval set here is not the one the embedding model checks
    importlib.import_module(__spec__.name if __spec__ else "backend.model_setup").main()
