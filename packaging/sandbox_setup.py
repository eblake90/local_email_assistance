"""Linux: makes sure bubblewrap (the agent sandbox) is installed and works, before the app starts.

Each step asks first (it needs your password once, through sudo or a pkexec window):
  1. bubblewrap missing -> apt-get install bubblewrap. It comes from Ubuntu's own archive, so Ubuntu's security
     fixes keep arriving with the normal system updates.
  2. blocked by Ubuntu's AppArmor user-namespace rule (Ubuntu 23.10+) -> add a small AppArmor profile that lets
     /usr/bin/bwrap (and nothing else) create user namespaces.
  3. start a test sandbox, on every start, to prove it works: no network, read-only code, no data folder.
If a step is declined or fails, the app still starts, and the health check shows what is missing.
Set EMAIL_ASSISTANT_SKIP_SANDBOX_SETUP=1 to skip all of this.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

def userns_restricted() -> bool:
    from backend import sandbox
    return sandbox.userns_restricted()


def _ask(question: str) -> bool:
    if not sys.stdin or not sys.stdin.isatty():
        return bool(shutil.which("pkexec"))  # no terminal: pkexec shows its own password window, which is the ask
    try:
        return input(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes")
    except EOFError:
        return False


def _root(cmd: list[str], stdin: str | None = None) -> bool:
    """Runs one command as root: sudo in a terminal, pkexec (a password window) otherwise."""
    if os.geteuid() == 0:
        runner: list[str] = []
    elif sys.stdin and sys.stdin.isatty() and shutil.which("sudo"):
        runner = ["sudo"]
    elif shutil.which("pkexec"):
        runner = ["pkexec"]
    else:
        print("  Needs administrator rights, but neither sudo nor pkexec is available.")
        return False
    print("  Running:", " ".join(runner + cmd))
    return subprocess.run(runner + cmd, input=stdin, text=True).returncode == 0


def ensure_bubblewrap() -> None:
    """Installs and allows bubblewrap where needed, then tests the sandbox the agent will really run in."""
    if os.environ.get("EMAIL_ASSISTANT_SKIP_SANDBOX_SETUP"):
        return
    from backend import sandbox
    if not shutil.which("bwrap"):
        apt = shutil.which("apt-get")
        if not apt:
            print("Please install bubblewrap with your package manager (e.g. `sudo dnf install bubblewrap` or "
                  "`sudo pacman -S bubblewrap`), then start the app again.")
        elif _ask("bubblewrap, the sandbox the agent runs in, is not installed. Install it now (asks for your "
                  "password)?"):
            _root([apt, "install", "-y", "bubblewrap"])
    state = sandbox.level(refresh=True)
    if state["state"] != "ok" and shutil.which("bwrap") == "/usr/bin/bwrap" and userns_restricted() \
            and not sandbox.APPARMOR_PROFILE.exists() and _ask("Ubuntu's AppArmor rule is blocking the sandbox. Add a small profile "
                                              "that lets only bubblewrap create its sandbox (asks for your password)?"):
        if _root(["tee", str(sandbox.APPARMOR_PROFILE)], stdin=sandbox.APPARMOR_TEXT) \
                and _root(["apparmor_parser", "-r", str(sandbox.APPARMOR_PROFILE)]):
            state = sandbox.level(refresh=True)
    print("Agent sandbox:", state["detail"])
