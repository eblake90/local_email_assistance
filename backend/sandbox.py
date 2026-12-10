"""Starts the agent process inside a sandbox.

What the agent process gets, on every system:
    no network            it cannot reach the LLM provider, Gmail or anything else by itself
    no personal files     it cannot see the data folder, the database, the home folder or the keychain
    read-only code        it cannot change its own code, prompts or settings
    one pipe              stdin and stdout, to the broker

Ubuntu:   bubblewrap (the system package; Ubuntu 24.04 does not allow a bundled copy to create a sandbox).
Windows:  an AppContainer with no capabilities, inside a Job Object (see win_sandbox.py).

If no sandbox can be started the app does not quietly run the agent without one: the run fails with a message that
says what to install. Only an explicit EMAIL_ASSISTANT_ALLOW_UNSANDBOXED=1 (for development) lets it run as a plain
process, and the health check then shows a warning.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import config

PROBE = ("import socket, sys, os\n"
         "try:\n"
         "    socket.create_connection(('1.1.1.1', 443), timeout=2); print('NETWORK-OPEN')\n"
         "except OSError:\n"
         "    print('network-closed')\n"
         "try:\n"
         "    open(os.path.join(sys.argv[1], 'probe.txt'), 'w').close(); print('CODE-WRITABLE')\n"
         "except OSError:\n"
         "    print('code-read-only')\n"
         "try:\n"
         "    os.listdir(sys.argv[2]); print('data-visible')\n"
         "except OSError:\n"
         "    print('data-hidden')\n")

_level: dict = {"at": 0.0, "value": None}
_level_lock = threading.Lock()


class SandboxUnavailable(RuntimeError):
    pass


def allow_unsandboxed() -> bool:
    return os.environ.get("EMAIL_ASSISTANT_ALLOW_UNSANDBOXED") == "1"


def _python_command(module: str | None, code: str | None = None, args: tuple[str, ...] = ()) -> list[str]:
    if code is not None:
        return ([sys.executable, "--run-probe", *args] if config.frozen()
                else [sys.executable, "-I", "-c", code, *args])
    return config.module_command(module, *args)


def library_dirs() -> list[Path]:
    """Folders the running Python loads its libraries from (a virtual environment, or `pip install --user`). Never a
    folder that contains the data folder."""
    data = config.data_dir().resolve()
    out = []
    for entry in sys.path:
        p = Path(entry).resolve() if entry else None
        if p and p.is_dir() and p not in out and not _touches(p, data):
            out.append(p)
    return out


def _touches(p: Path, data: Path) -> bool:
    """True for the data folder, a folder that contains it, or a folder inside it (the saved spaCy model sits in
    data/models; binding it would also show the data folder's path inside the sandbox)."""
    return p == data or p in data.parents or data in p.parents


def _child_env() -> dict:
    paths = [str(config.app_dir())] + ([] if config.frozen() else [str(p) for p in library_dirs()])
    env = {"PYTHONPATH": os.pathsep.join(dict.fromkeys(paths)), "PYTHONIOENCODING": "utf-8",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "LANG": "C.UTF-8"}
    env.update({k: v for k, v in os.environ.items() if k.startswith("_PYI_") or k == "_MEIPASS2"})  # one-file build
    return env


# --- Ubuntu: bubblewrap --------------------------------------------------------------------------------------------
def code_paths() -> list[Path]:
    """What the sandbox may read besides the system: the Python that runs the app, its libraries and the app's own
    code. In the one-file build that is the program file itself and its unpacked code, never the folder the file sits
    in (often Downloads). Never the data folder or a folder that contains it."""
    if config.frozen():
        exe = Path(sys.executable)
        needed = {exe.absolute(), exe.resolve(), config.app_dir().resolve()}
    else:
        needed = {Path(p).resolve() for p in (sys.prefix, sys.base_prefix, sys.exec_prefix, config.app_dir())}
        needed.add(Path(sys.executable).resolve().parent)
        needed.add(Path(sys.executable).absolute().parent)
        needed.update(library_dirs())
    data = config.data_dir().resolve()
    return [p for p in sorted(needed) if p.exists() and not str(p).startswith("/usr/") and str(p) != "/usr"
            and not _touches(p, data)]


def bwrap_command(inner: list[str]) -> list[str]:
    """The bubblewrap command line: an empty world with a read-only system, read-only code, and nothing else."""
    cmd = [shutil.which("bwrap") or "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
           "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--chdir", "/tmp"]
    for name in ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32"):
        p = Path(name)
        if p.is_symlink():
            cmd += ["--symlink", os.readlink(p), name]
        elif p.exists():
            cmd += ["--ro-bind", name, name]
    for name in ("/etc/ld.so.cache", "/etc/alternatives"):
        if Path(name).exists():
            cmd += ["--ro-bind", name, name]
    for p in code_paths():
        cmd += ["--ro-bind", str(p), str(p)]
    for key, value in {**_child_env(), "PATH": "/usr/bin:/bin", "HOME": "/tmp"}.items():
        cmd += ["--setenv", key, value]
    return cmd + inner


def probe_command() -> list[str]:
    return _python_command(None, PROBE, (str(config.app_dir()), str(config.data_dir())))


def judge(out: str) -> tuple[bool, str]:
    """Reads what the probe printed from inside a sandbox: (is it tight?, plain words)."""
    words = out.split()
    if len(words) < 3 or not set(words) <= {"NETWORK-OPEN", "network-closed", "CODE-WRITABLE", "code-read-only",
                                            "data-visible", "data-hidden"}:
        return False, "the test process did not run (" + (out.strip().splitlines() or ["no output"])[-1][:200] + ")"
    wrong = [w for w in words if w in ("NETWORK-OPEN", "CODE-WRITABLE", "data-visible")]
    return (not wrong), ("a test process inside it had no network, could not write to the app's code and could not "
                         "see the data folder" if not wrong else "the test process could still: " + ", ".join(wrong))


def _run_probe(wrap) -> tuple[bool, str]:
    try:
        r = subprocess.run(wrap(probe_command()), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if r.returncode != 0:
        return False, ((r.stderr or "").strip().splitlines() or [f"exit code {r.returncode}"])[-1]
    return judge(r.stdout)


APPARMOR_PROFILE = Path("/etc/apparmor.d/email-assistant-bwrap")
APPARMOR_TEXT = """# Email Assistant: lets bubblewrap (the agent sandbox) create user namespaces on Ubuntu 23.10+.
abi <abi/4.0>,
include <tunables/global>

profile email-assistant-bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/email-assistant-bwrap>
}
"""


def userns_restricted() -> bool:
    """Ubuntu 23.10+ blocks unprivileged user namespaces through AppArmor unless a profile allows them."""
    try:
        return Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1"
    except OSError:
        return False


def apparmor_fix_possible() -> bool:
    """True when the AppArmor profile is what is missing: bubblewrap is the system one, Ubuntu restricts user
    namespaces, and the profile is not there yet."""
    return (sys.platform.startswith("linux") and shutil.which("bwrap") == "/usr/bin/bwrap" and userns_restricted()
            and not APPARMOR_PROFILE.exists())


def add_apparmor_rule(timeout: int = 300) -> tuple[bool, str]:
    """Writes the profile and loads it, as root through pkexec (Ubuntu's own password window). It lets only
    /usr/bin/bwrap create user namespaces; nothing else on the system changes."""
    if not apparmor_fix_possible():
        return True, "Nothing to add: the AppArmor profile is already there or not needed."
    if not shutil.which("pkexec"):
        return False, ("This system has no password window (pkexec). Close the app and start it with "
                       "`.venv/bin/python packaging/app_linux.py` in a terminal, which asks for the password there.")
    script = f'cat > "{APPARMOR_PROFILE}" && apparmor_parser -r "{APPARMOR_PROFILE}"'
    try:
        r = subprocess.run(["pkexec", "/bin/sh", "-c", script], input=APPARMOR_TEXT, text=True,
                           capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"The rule was not added ({exc})."
    if r.returncode in (126, 127) and not APPARMOR_PROFILE.exists():
        return False, "The password window was closed, so nothing was changed."
    if r.returncode != 0:
        return False, "The rule was not added: " + ((r.stderr or "").strip().splitlines() or [f"exit code {r.returncode}"])[-1]
    level(refresh=True)
    return True, "Added the AppArmor profile for bubblewrap."


def _linux_level() -> dict:
    path = shutil.which("bwrap")
    if not path:
        return {"state": "fail", "name": "none",
                "detail": "bubblewrap is not installed. Run `sudo apt install bubblewrap` (the Ubuntu build offers to "
                          "install it when it starts), then test again."}
    ok, why = _run_probe(bwrap_command)
    if not ok and why.startswith("the test process could still"):   # it started, but something leaked in
        return {"state": "fail", "name": "none",
                "detail": f"bubblewrap started, but the sandbox is not tight: {why}. The agent will not run until "
                          "this is fixed; this is a bug in the app, not in your setup."}
    if not ok:
        return {"state": "fail", "name": "none",
                "detail": f"bubblewrap is installed but could not start a safe sandbox ({why}). On Ubuntu 23.10 and "
                          "newer it needs a small AppArmor rule for bubblewrap: press Allow the sandbox (Ubuntu asks for "
                          "your password once)."
                          if apparmor_fix_possible() else
                          f"bubblewrap is installed but could not start a safe sandbox ({why})."}
    version = ""
    try:
        version = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5).stdout.split()[-1]
    except Exception:
        pass
    return {"state": "ok", "name": "bubblewrap",
            "detail": f"bubblewrap {version}: on. Checked just now: {why}. The agent runs inside it."}


def level(refresh: bool = False) -> dict:
    """{"state": "ok" | "warn" | "fail", "name": ..., "detail": ...}, checked by really starting a sandbox."""
    with _level_lock:
        if _level["value"] and not refresh and time.time() - _level["at"] < 300:
            return _level["value"]
        if sys.platform.startswith("linux"):
            value = _linux_level()
        elif sys.platform == "win32":
            from . import win_sandbox
            value = win_sandbox.level(probe_command(), judge, _child_env())
        else:
            value = {"state": "fail", "name": "none", "detail": "No sandbox is built for this system (only Ubuntu "
                                                                 "and Windows)."}
        if value["state"] == "fail" and allow_unsandboxed():
            value = {"state": "warn", "name": "process only",
                     "detail": "NOT sandboxed: EMAIL_ASSISTANT_ALLOW_UNSANDBOXED=1 is set, so the agent runs as a "
                               "plain process. " + value["detail"]}
        _level.update(at=time.time(), value=value)
        return value


class Process:
    """A running agent process: text lines in and out, and a way to stop it."""

    def __init__(self, popen: subprocess.Popen, errors) -> None:
        self.popen, self.errors = popen, errors
        self.stdin, self.stdout = popen.stdin, popen.stdout

    def kill(self) -> None:
        try:
            self.popen.kill()
        except OSError:
            pass

    def wait(self, timeout: float = 10) -> int:
        try:
            return self.popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            return -9

    def error_text(self) -> str:
        try:
            self.errors.seek(0)
            return self.errors.read().decode("utf-8", "replace")[-2000:]
        except Exception:
            return ""

    def close(self) -> None:
        for stream in (self.stdin, self.stdout, self.errors):
            try:
                stream.close()
            except Exception:
                pass


def start(module: str = "backend.child") -> Process:
    """Starts one agent process in the best sandbox this system has. Raises SandboxUnavailable if there is none."""
    state = level()
    inner = _python_command(module)
    if state["state"] == "fail":
        raise SandboxUnavailable("The agent sandbox is not available, so the agent was not started. "
                                 + state["detail"])
    if state["name"] == "process only":
        cmd, env = inner, {**os.environ, **_child_env()}
    elif sys.platform == "win32":
        from . import win_sandbox
        return win_sandbox.start(inner, _child_env())
    else:
        cmd, env = bwrap_command(inner), None
    errors = tempfile.TemporaryFile()
    popen = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, env=env,
                             text=True, encoding="utf-8", bufsize=1,
                             cwd=None if env is None else str(config.app_dir()))
    return Process(popen, errors)
