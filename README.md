# Local Email Assistant

An AI helper for a busy inbox that runs on your own computer.

For every new email it:

1. works out what the email is about and whether it needs a reply,
2. writes a draft reply in the style of your past replies,
3. waits for you to approve, edit or reject it.

**The AI can never send anything on its own.** You decide every reply.

**Architecture and design:** the system map explains the architecture, the agent flow, the memory strategy and the
monitoring. Open [`system_map.html`](system_map.html) in a web browser (or the **How it works** tab in the app) and
turn on **Story mode** to follow one email step by step, from arrival to the approved reply.

![The Emails tab](docs/images/emails.png)

---

## What you see

**Open an email** to see what the AI found, the draft it wrote and, for meetings, a suggested calendar entry.
Approve, edit, rewrite with a note, or reject.

![An open email with its draft reply](docs/images/email-open.png)

**Setup** is where you connect the AI and load emails. For a demo, download the public Enron emails with one click.

![The Setup tab](docs/images/setup.png)

**Agent monitoring** shows what each email cost and how long it took.

![The Agent monitoring tab](docs/images/monitoring.png)

**Database** shows everything the app stored, read-only.

![The Database tab](docs/images/database.png)

**How it works** is a map of every part, with a step-by-step story.

![The How it works tab](docs/images/how-it-works.png)

*The screenshots come from a real run on the public Enron email dataset.*

---

## Install and start

You need Python 3.12 or newer and git. The app opens in your web browser.

**Ubuntu**

```bash
sudo apt install -y git python3-venv bubblewrap
cd ~ && git clone https://github.com/eblake90/local_email_assistance.git \
  && cd local_email_assistance \
  && python3 -m venv .venv \
  && .venv/bin/pip install -r requirements.txt \
  && .venv/bin/python -m backend.model_setup \
  && .venv/bin/python packaging/app_linux.py
```

The first start checks the agent sandbox. On Ubuntu 23.10 and newer it asks once for your password to add a
small AppArmor rule that lets bubblewrap (and nothing else) create its sandbox.

Next time: `cd ~/local_email_assistance && .venv/bin/python packaging/app_linux.py`

**Windows** (a normal PowerShell window, not "Run as administrator")

```powershell
winget install -e --id Python.Python.3.12; winget install -e --id Git.Git
```

Close PowerShell, open a new one, then:

```powershell
& {
  cd $HOME\Documents
  git clone https://github.com/eblake90/local_email_assistance.git; if (-not $?) { return }
  cd local_email_assistance; if (-not $?) { return }
  py -3.12 -m venv .venv; if (-not $?) { return }
  .venv\Scripts\python -m pip install -r requirements.txt; if (-not $?) { return }
  .venv\Scripts\python -m backend.model_setup; if (-not $?) { return }
  .venv\Scripts\python app.py
}
```

Next time: `cd $HOME\Documents\local_email_assistance; .venv\Scripts\python app.py`

The `model_setup` step downloads two small local models once (about 100 MB). After a `git pull`, run the
`pip install` line again.

---

## Try it (Enron Demo Mode)

1. **Setup:** press **Continue with ChatGPT** (or paste an OpenAI API key), then **Test everything**.
2. **Setup:** press **Download the Enron emails** (about 420 MB, once). 90% become the past emails the AI learns
   from, 10% are held back to arrive as new mail.
3. **Emails:** press **Send 1**, **5**, **10** or **Stress test: 50**.
4. Open an email and decide: **Approve and send**, **Approve and save to drafts**, **Rewrite with a note** or
   **Reject**.

In demo mode nothing leaves your computer. Drafts, sent emails and calendar events go to a built-in demo mailbox and
demo calendar.

---

## Use your own Gmail (Live Mode, optional)

Sign in with Google on the Setup tab. The app offers a one-time import of your past emails (you approve the number
first), then new emails arrive within seconds under **Emails > Live Mode**. It works exactly like the demo.

**Demo and live never mix.** Each mode only learns from and remembers its own emails, and demo emails never reach
your real Gmail or calendar.

<details>
<summary>Setting up Google (one time, free)</summary>

1. In console.cloud.google.com, create a project and turn on the **Gmail API**, **Google Calendar API** and, for
   live mail, **Cloud Pub/Sub API** (Pub/Sub needs billing linked; one mailbox costs next to nothing).
2. **Google Auth Platform:** set an app name, Audience **External**, keep it in **Testing**, and add your Google
   account under **Test users**. In Testing, Google asks you to sign in again after 7 days.
3. **Clients > Create client > Desktop app**, download the JSON file, choose it on the Gmail card and press
   **Sign in with Google**.
4. For live mail: create a Pub/Sub topic (keep its default subscription), give
   `gmail-api-push@system.gserviceaccount.com` the **Pub/Sub Publisher** role on it, paste the topic and
   subscription names into the Gmail card and press **Start live mail**.

</details>

---

## How it keeps you safe

- **You approve everything.** Nothing is sent or added to your calendar without your click.
- **Personal details stay on your computer.** Names, addresses and numbers are swapped for markers like
  `<PERSON_1>` before the AI sees an email. The real names come back only in the draft you read.
- **The AI is boxed in.** It runs in a sandbox with no internet, no files and no keys. It can only ask the app for a
  short list of allowed things, and every request is checked and logged.
- **Your data stays local.** Everything is kept in two files in your user folder. **Full reset** on the Setup tab
  deletes it all.

The AI can still miss a personal detail or get something wrong. That is why a person approves every reply.

---

## For developers

| Path | What it is |
|---|---|
| `app.py`, `static/` | The local web server and the page (plain HTML, CSS, JavaScript) |
| `backend/graph.py` | The agent's steps (LangGraph): two AI steps, the rest plain code |
| `backend/broker.py` | The gatekeeper between the sandbox and everything else |
| `backend/sandbox.py`, `win_sandbox.py` | The Ubuntu (bubblewrap) and Windows (AppContainer) sandboxes |
| `backend/mcp_*.py` | The three MCP servers: Database, Gmail, Calendar |
| `backend/ingest.py`, `redaction.py`, `embedder.py` | Storing, filtering (Presidio) and embedding emails |
| `backend/memory.py` | What the app learns from your decisions |
| `system_map.html` | The How it works map |
| `tests/` | Tests that run the agent in its real sandbox with a stand-in AI |

- Tests: `python -m pytest tests` (no API key needed).
- One-file build: `pip install pyinstaller`, then `python packaging/build.py`.
- Data folder: `~/.local/share/email-assistant` (Ubuntu) or `%APPDATA%\email-assistant` (Windows).
