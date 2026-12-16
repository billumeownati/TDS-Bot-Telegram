# TDS Bot Telegram

An always-on AI agent for **IITM Tools in Data Science, Project 2**. It works while you sleep, using **your own**
accounts and keys:

- **Telegram tasks:** it listens to your DM with @tdsiitmbot and to your P2 group, from your own Telegram account.
  When a task arrives it works it out with tools: Python, shell, HTTP, files, images, attachments, inline buttons
  and a headless browser. Then it sends the answer, reads the bot's verdict and retries if the answer is wrong.
- **GA6 "chart without a CSV":** it watches the GA6 page. When your chart opens, it reads the exact values in a
  headless browser, publishes `report.json`, `README.md` and `extract.txt` to your public GitHub repo, and submits
  the commit permalink.
- **LLM:** AI Pipe first. If AI Pipe fails or runs out of budget, Google AI Studio (Gemini) takes over, with an
  optional Claude API fallback after that.
- **Reports:** after each run it writes a short note to your Telegram **Saved Messages**, which don't notify you.
  The note says which assignment the run was for, which model answered, and what was sent.
- **Always on:** it runs on a cheap or free Linux VM as a systemd service, so it keeps working when your laptop is
  closed, and it restarts itself after a crash.

> Use your own accounts only. Never share your `.env`, the `data/` folder (it holds your Telegram session), your
> GA6 `quizSign` or any token. This repo contains no keys; you add yours on your own VM.

## Contents
- [How it works](#how-it-works)
- [What you need](#what-you-need)
- [Setup](#setup)
- [GA6 chart task (optional)](#ga6-chart-task-optional)
- [Fallback LLM: Google AI Studio (recommended)](#fallback-llm-google-ai-studio-recommended)
- [All settings](#all-settings)
- [Day to day](#day-to-day)
- [Safety](#safety)
- [Development](#development)

## How it works
| Path | What |
|---|---|
| `agent/main.py` | Service: Telegram listener, one queue per assignment, GA6 watcher, health checks |
| `agent/runner.py` | Agent loop, plus the two system prompts (Telegram and GA6, kept separate) |
| `agent/tools.py` | Tools the LLM can call; GA6 runs get no Telegram tools and Telegram runs get no GA6 tools |
| `agent/llm.py`, `agent/google_fallback.py`, `agent/claude_fallback.py` | AI Pipe → Google AI Studio → Claude (only if you set a key) |
| `agent/gateway.py` | Telegram access, limited to the bot and your P2 group |
| `agent/safety.py` | Blocks your keys, session, `.env` or outside files from being sent; blocks GA6 links, tokens or emails from being published |
| `agent/ga6.py`, `agent/github.py` | GA6 status and submit client, headless chart browser; one-commit GitHub publishing |
| `agent/ga6_save.py` | Presses Check all and Save on the exam page after the chart score goes up |
| `agent/login.py`, `agent/list_chats.py` | One-time Telegram login; find your group's id |
| `agent/selftest.py` | End-to-end check against a simulated bot, using your real LLM key |
| `deploy/` | VM installer, systemd unit, upload scripts (Windows and macOS/Linux) |
| `tests/` | Offline tests; no keys needed |

## What you need
1. **Telegram API id and hash:** go to https://my.telegram.org → *API development tools* → create an app.
2. **AI Pipe token:** sign in at https://aipipe.org/login with your IITM Google account. Check your budget at
   https://aipipe.org/usage.
3. **A Linux VM that stays on**, with SSH access. For example: Oracle Cloud *Always Free* (Ubuntu 24.04,
   E2.1.Micro or Ampere A1) or GCP `e2-micro`. 1 GB of RAM is enough, because the installer adds swap.
4. *Optional but recommended:* a **Google AI Studio key** for the fallback (https://aistudio.google.com/apikey).
5. *For GA6:* a **public GitHub repo** for the report, plus a **fine-grained token** for that repo
   (see [GA6 chart task](#ga6-chart-task-optional)).

## Setup
### 1. Get the code
```bash
git clone https://github.com/billumeownati/TDS-Bot-Telegram.git
cd TDS-Bot-Telegram
```

### 2. Copy it to your VM and install
From the project folder on your laptop:

Windows (PowerShell):
```powershell
.\deploy\upload.ps1 -Ip YOUR_VM_IP -Key "$env:USERPROFILE\.ssh\your_vm_key"
```
macOS / Linux:
```bash
./deploy/upload.sh YOUR_VM_IP ~/.ssh/your_vm_key
```
The script packs the folder (never `.env`, the session or the venv), copies it to the VM and runs `deploy/setup.sh`
there. The installer:
- creates the service user `tdsagent` and a separate sandbox user `tdsrunner` for code the LLM writes;
- installs Python packages and headless Chromium;
- adds 2 GB of swap on 1 GB machines;
- registers the `tds-agent` systemd service.

It works on Ubuntu/Debian (SSH user `ubuntu`) and Oracle Linux (pass `-User opc` to the PowerShell script, or
`opc` as the third argument to `upload.sh`).

### 3. Configure on the VM
```bash
ssh -i ~/.ssh/your_vm_key ubuntu@YOUR_VM_IP
sudo nano /opt/tds-agent/.env          # fill TG_API_ID, TG_API_HASH, LLM_API_KEY (and GOOGLE_API_KEY)
cd /opt/tds-agent
sudo -u tdsagent .venv/bin/python -m agent.login        # YOU type your phone number, login code and 2FA here
sudo -u tdsagent .venv/bin/python -m agent.list_chats   # copy your P2 group's id
sudo nano /opt/tds-agent/.env          # set TG_GROUP=-100...
sudo -u tdsagent .venv/bin/python -m agent.selftest     # should print "Overall: ALL PASS"
sudo systemctl start tds-agent
journalctl -u tds-agent -f             # watch it; Ctrl+C stops watching, not the agent
```
In your Telegram **Saved Messages** you should see `🟢 TDS agent online as …`.

### 4. Test it for real
From your phone, send `/notifications on` and then `/test_agent` to @tdsiitmbot. Within a few seconds the agent
should answer the bot by itself, and a `🤖 Telegram task run` note appears in Saved Messages.

Send tests from your phone. Don't use a second script logged in with the same Telegram session: Telegram then
delivers new messages to that script, and the service misses them.

## GA6 chart task (optional)
The chart question opens at an unknown time for a short window. The agent checks GA6 every 30 seconds, just like
the exam page does.

1. **GitHub repo:** create an empty **public** repo just for the report, for example `tds-night-chart`.
2. **GitHub token:** go to GitHub → Settings → Developer settings → *Fine-grained tokens* → Generate.
   - Under *Only select repositories*, pick that one repo.
   - Under *Repository permissions*, set *Contents* to **Read and write**.
   - Set an expiry after the GA6 deadline.
3. **Your GA6 sign-in token:** sign in to the GA6 exam page in your own browser. Press F12 → *Console*, and run:
   ```js
   copy(JSON.parse(localStorage.user).quizSign)
   ```
   This copies your `quizSign`. Treat it like a password.
4. On the VM, open `.env` and fill in `GA6_EMAIL` (your exam email), `GA6_QUIZSIGN`, `GITHUB_REPO` (`you/tds-night-chart`)
   and `GITHUB_TOKEN`.
5. Check everything, then restart:
   ```bash
   cd /opt/tds-agent && sudo -u tdsagent PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright .venv/bin/python -m agent.ga6
   sudo systemctl restart tds-agent
   ```
   The check should print `ALL OK`, and the 🟢 note in Saved Messages should then say `GA6 watch on`.

When a chart opens, you get a 🟠 note. After the run, a `📊 GA6 chart run` note shows the model, `correct/total`
and the permalink. If GA6 rejects your token, a ⚠️ note asks you for a new `quizSign`.

**Check and Save.** Submitting the chart is not enough: your official score is the latest *Save* of the whole exam
page. So whenever your chart score goes up, the agent opens the page in headless Chromium, reloads your latest save,
presses **Check all** and **Save**, and sends a 💾 note with the saved total. It drops the Save if it would lower
any mark or empty any saved answer, and a ⚠️ note then asks you to save by hand. To try it without saving anything:
```bash
cd /opt/tds-agent && sudo -u tdsagent PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright .venv/bin/python -m agent.ga6_save --dry-run
```
Leave out `--dry-run` to save now. Set `GA6_QUIZ` if your exam page is not `tds-2026-09-ga6`.

The exam endpoints (`/night-chart-status`, `/questionData`, `/night-chart-submit`) and the question id are the
ones used in the Sep 2026 term. If the course changes them, update `agent/ga6.py`.

## Fallback LLM: Google AI Studio (recommended)
If AI Pipe fails (expired token, budget used up, rate limit, outage), the run continues with Gemini through
Google's OpenAI-compatible endpoint. AI Pipe is then skipped for 30 minutes, and you get a ⚠️ note when the agent
switches and a ✅ note when it's back.

1. Create a key at https://aistudio.google.com/apikey and set `GOOGLE_API_KEY` in `.env`.
2. Test it: `sudo -u tdsagent .venv/bin/python -m agent.selftest --google` forces the fallback. Then restart the
   service. The 🟢 note should say `fallback: google …`.

Free-tier keys allow only about **20 requests a day per model**, plus a few per minute. To make that go further:
- `GOOGLE_MODEL` is a **list**. When one model's daily quota is used up, it's skipped until it resets and the next
  model answers.
- Calls are spaced by `GOOGLE_RPM`, and after a 429 the agent waits as long as Google asks.
- `GOOGLE_REASONING=low` keeps replies fast.

A self-test uses about 20 requests, so run it sparingly. Enabling billing on your AI Studio project lifts these
limits.

To test the fallback on the live service: run `sudo touch /opt/tds-agent/data/force-fallback`, send `/test_agent`,
then run `sudo rm /opt/tds-agent/data/force-fallback`. The file is ignored once it's 30 minutes old.

If you also set `ANTHROPIC_API_KEY`, the Claude API becomes a second fallback after Google.

## All settings
All settings live in `/opt/tds-agent/.env` on the VM. `.env.example` lists them with comments.

| Setting | Needed | What |
|---|---|---|
| `TG_API_ID`, `TG_API_HASH` | yes | From https://my.telegram.org |
| `TG_BOT_USERNAME` | no | Task bot, default `tdsiitmbot` |
| `TG_GROUP` | recommended | Your P2 group: numeric id (`-100…`), `@username` or exact title |
| `TG_GROUP_TRIGGER` | no | Which group messages start a run: `bot`, `mentions` (default) or `all` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | yes | Primary LLM; default AI Pipe, `gpt-5.4-mini` |
| `GOOGLE_API_KEY`, `GOOGLE_MODEL`, `GOOGLE_RPM`, `GOOGLE_REASONING` | recommended | Google AI Studio fallback |
| `ANTHROPIC_API_KEY`, `CLAUDE_MODEL`, `CLAUDE_EFFORT` | no | Optional second fallback |
| `GA6_EMAIL`, `GA6_QUIZSIGN`, `GA6_BASE`, `GA6_QUIZ`, `GA6_POLL_S` | for GA6 | GA6 sign-in, exam page and polling |
| `GITHUB_REPO`, `GITHUB_TOKEN`, `GITHUB_BRANCH` | for GA6 | Where the chart report is published |
| `MAX_STEPS`, `RUN_TIMEOUT_S`, `CMD_TIMEOUT_S` | no | Limits per run |
| `REPORT_TO_SAVED_MESSAGES` | no | Run notes to Saved Messages (default `true`) |
| `DATA_DIR`, `WORKSPACE_DIR`, `SANDBOX_USER`, `SANDBOX_PYTHON` | no | Filled in by `setup.sh` |

## Day to day
- **Status and logs:** `systemctl status tds-agent`, `journalctl -u tds-agent -n 200`, and full run transcripts
  in `/opt/tds-agent/data/logs/runs.jsonl`.
- **Update the code:** pull the repo, run the upload script again (it keeps `.env`, the session and state), then
  run `sudo systemctl restart tds-agent`.
- **Change the model:** set `LLM_MODEL` in `.env` and restart. For example, `gpt-5.4-nano` saves money and
  `gpt-5.5` is better for harder tasks.
- **Expired AI Pipe token:** AI Pipe tokens can expire. When a ⚠️ note says so, put a new token in `.env` and
  restart.

## Safety
- You log in to Telegram once, in your own terminal. The agent never sees your password or login codes.
- The session file stays in `/opt/tds-agent/data` (mode 700).
- Code the LLM writes runs as a separate user that can't read the session or `.env`, and secret env vars are
  removed from its environment.
- Every outgoing message and file is checked for your keys and session, and only workspace files can be sent.
- The GA6 and GitHub tokens never reach code the LLM writes, and they're shown as `<redacted>` in everything the
  LLM reads. Every file is checked for emails, sign-in links and tokens before it's published to GitHub.
- The agent won't change an answer the bot has already recorded, and it doesn't press buttons or send commands
  that no task asked for.

## Development
```bash
uv sync
uv run playwright install chromium            # once, for tests/test_ga6.py
PYTHONIOENCODING=utf-8 uv run python tests/test_loop.py
PYTHONIOENCODING=utf-8 uv run python tests/test_ga6.py
PYTHONIOENCODING=utf-8 uv run python tests/test_llm.py
```
The tests are offline. They use a scripted LLM, a fake Telegram, a fake GA6 server, and mocked GitHub and Gemini
endpoints. See `CLAUDE.md` for the design rules: the two assignments stay separate, no second Telegram
connection, secrets handling, and LF line endings.

## License
MIT. See [LICENSE](LICENSE).
