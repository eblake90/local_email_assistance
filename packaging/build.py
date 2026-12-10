"""Builds the one-file app for the computer it runs on.

    pip install -r requirements.txt pyinstaller
    python -m spacy download en_core_web_md
    python packaging/build.py

Windows gives dist/EmailAssistant.exe; Ubuntu gives dist/EmailAssistant. PyInstaller cannot cross-build, so build
each on its own system (the GitHub workflow "Build email assistant app" does both).

The file carries the agent: LangGraph, the MCP servers, the local embedding model (bge-small, downloaded once into
build/models) and Presidio with one spaCy model. If a library or the spaCy model is missing, the build stops and says
which.
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent                       # the app folder
MAP = next((p for p in (APP / "system_map.html", APP.parent / "system_map.html") if p.exists()),
           APP.parent / "system_map.html")   # shown on the How it works tab
SEP = os.pathsep  # ";" on Windows, ":" elsewhere

# What the agent needs inside the file. Each must be importable in the Python that runs this script.
BACKEND_LIBS = ("langgraph", "langchain_core", "mcp", "fastembed", "onnxruntime", "presidio_analyzer",
                "presidio_anonymizer", "spacy", "numpy")
# Bundled whole (code, data files and package metadata), because they load parts of themselves by name at run time.
COLLECT_ALL = ("langgraph", "langchain_core", "mcp", "fastembed", "presidio_analyzer", "presidio_anonymizer",
               "spacy", "thinc", "tokenizers")
# The spaCy model for Hide personal details. lg is the most accurate but about 560 MB, too big for one file;
# md (about 40 MB) is the default. Set EMAIL_ASSISTANT_SPACY_MODEL to choose another.
SPACY_MODELS = ("en_core_web_md", "en_core_web_sm")


def _have(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _spacy_model() -> str | None:
    wanted = os.environ.get("EMAIL_ASSISTANT_SPACY_MODEL")
    for name in ((wanted,) if wanted else SPACY_MODELS):
        if _have(name):
            return name
    return None


def _embedding_model(build: Path) -> Path:
    """Downloads bge-small into build/models once; the app looks in <app>/models first and never downloads."""
    sys.path.insert(0, str(APP))
    from backend import config
    from fastembed import TextEmbedding
    models = build / "models"
    if os.environ.get("EMAIL_ASSISTANT_NO_MODEL_DOWNLOAD") != "1":
        TextEmbedding(config.EMBED_MODEL, cache_dir=str(models))  # downloads on the first build only
    list(TextEmbedding(config.EMBED_MODEL, cache_dir=str(models), local_files_only=True).embed(["check"]))
    return models


def backend_args(build: Path) -> list[str]:
    missing = [n for n in BACKEND_LIBS if not _have(n)]
    model = _spacy_model()
    if missing:
        sys.exit("Cannot build, missing libraries: " + ", ".join(missing) + " (pip install -r requirements.txt)")
    if not model:
        sys.exit("Cannot build, no spaCy model (python -m spacy download en_core_web_md)")
    print(f"Bundling the agent (spaCy model {model}).")
    args = ["--collect-submodules", "backend", "--hidden-import", "backend.agent"]
    try:
        args += ["--add-data", f"{_embedding_model(build)}{SEP}models"]
    except Exception as exc:  # e.g. no internet on the build machine: the app downloads it on first use instead
        print(f"  embedding model NOT bundled ({exc}); the app will download it (about 70 MB) on first use.")
    for name in (*COLLECT_ALL, model):
        if _have(name):
            args += ["--collect-all", name]
    for name in ("onnxruntime", "numpy", "pydantic", "pydantic_core"):
        args += ["--copy-metadata", name] if _have(name) else []
    if _have("jwt"):  # ChatGPT sign-in (backend/chatgpt_auth.py imports it inside functions)
        args += ["--hidden-import", "jwt", "--collect-submodules", "jwt", "--copy-metadata", "pyjwt"]
    return args


def main() -> None:
    build = APP / "build"
    build.mkdir(exist_ok=True)
    cmd = [sys.executable, "-m", "PyInstaller", "--onefile", "--clean", "--noconfirm",
           "--name", "EmailAssistant",
           "--add-data", f"{APP / 'static'}{SEP}static",
           "--add-data", f"{MAP}{SEP}.",
           "--paths", str(APP), "--hidden-import", "app",
           "--distpath", str(APP / "dist"), "--workpath", str(build / "work"), "--specpath", str(build),
           str(HERE / ("app_windows.py" if sys.platform == "win32" else "app_linux.py"))]  # the starter of each system
    extra = backend_args(build)
    try:  # the OS keychain for the OpenAI key (Windows Credential Manager / Ubuntu Secret Service)
        import keyring  # noqa: F401
        extra += ["--collect-submodules", "keyring", "--copy-metadata", "keyring"]
    except ImportError:
        print("keyring is not installed: the built app will keep the API key in its private settings file.")
    if sys.platform == "win32":
        extra += ["--console"]  # a small window shows the address and closes the app when closed
    cmd[3:3] = extra
    subprocess.run(cmd, check=True, cwd=APP, env=dict(os.environ, PYTHONPATH=str(APP)))
    print("\nBuilt:", next((APP / "dist").glob("EmailAssistant*")))


if __name__ == "__main__":
    main()
