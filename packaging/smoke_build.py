"""Quick check of a finished one-file build: starts it, runs its own health checks, stops it.

    python packaging/smoke_build.py dist/EmailAssistant        (dist\\EmailAssistant.exe on Windows)

Passes when the agent is inside, both local models are bundled (no download prompt), and the parts that need
no account work from the file: Hide personal details
(Presidio + spaCy), the bundled embedding model, the Calendar MCP started as a helper of the file itself
(`--run backend.mcp_calendar`), and the agent sandbox (`--run-probe`). Uses a fresh, temporary data folder.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

MUST_PASS = ("redaction", "embedding", "calendar")
NOT_FAIL = ("sandbox",)


def main(exe: str) -> int:
    data = tempfile.mkdtemp(prefix="ea-smoke-")
    env = dict(os.environ, EMAIL_ASSISTANT_SKIP_SANDBOX_SETUP="1", EMAIL_ASSISTANT_NO_BROWSER="1", XDG_DATA_HOME=data,
               APPDATA=data)
    proc = subprocess.Popen([exe], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    lines, url = [], None
    found = threading.Event()

    def read():
        nonlocal url
        for line in proc.stdout:
            lines.append(line.rstrip())
            m = re.search(r"http://127\.0\.0\.1:\d+", line)
            if m and not url:
                url = m.group(0)
                found.set()
    threading.Thread(target=read, daemon=True).start()
    try:
        if not found.wait(180):
            print("The app did not start:\n" + "\n".join(lines))
            return 1
        state = json.load(urllib.request.urlopen(url + "/api/state", timeout=30))
        print("Agent:", state.get("agent"))
        ok = "LangGraph" in str(state.get("agent"))
        models = (state.get("setup") or {}).get("models") or {}
        for m in models.get("models", []):   # the file ships both models, so nothing should need a download
            good = bool(m.get("present") and m.get("bundled"))
            ok = ok and good
            print(f"{'PASS' if good else 'FAIL'}  model {m.get('id')}: present={m.get('present')} bundled={m.get('bundled')}")
        if models.get("needs_approval"):
            ok = False
            print("FAIL  the app would ask to download models; the build should ship them")
        for check in MUST_PASS + NOT_FAIL:
            req = urllib.request.Request(f"{url}/api/test/{check}", data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
            r = json.load(urllib.request.urlopen(req, timeout=300))["results"][0]
            good = r["state"] == "ok" if check in MUST_PASS else r["state"] != "fail"
            ok = ok and good
            print(f"{'PASS' if good else 'FAIL'}  {check}: {r['state']}  {r['detail']}")
        return 0 if ok else 1
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
