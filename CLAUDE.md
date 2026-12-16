# CLAUDE.md

Guidance for Claude Code (and humans) working on this repo.

## What this is
An always-on agent for the IITM "Tools in Data Science" course, Project 2. It does two **separate**
assignments while the student sleeps:
- **Telegram tasks:** reads tasks from @tdsiitmbot (DM) and the student's P2 group, solves them with tools,
  replies from the student's own Telegram account, reads the bot's verdict and retries.
- **GA6 chart question:** watches the GA6 exam page, and when the chart opens it reads the chart in a headless
  browser, publishes `report.json` / `README.md` / `extract.txt` to a public GitHub repo and submits the permalink.

It runs on a small Linux VM as a systemd service (`tds-agent`). Every user runs it with **their own** keys in
their own `.env`; nothing personal belongs in this repo.

## Layout
| Path | What |
|---|---|
| `agent/main.py` | Service: Telegram listener, two lanes (queues), GA6 watcher, health checks, restart catch-up |
| `agent/runner.py` | Agent loop; the two system prompts `SYSTEM` (Telegram) and `GA6_SYSTEM` |
| `agent/tools.py` | Tools the LLM can call; `schemas_for()` decides which tools each assignment gets |
| `agent/llm.py` | Provider routing: AI Pipe, then Google AI Studio, then Claude (only if keyed) |
| `agent/google_fallback.py`, `agent/claude_fallback.py` | Fallback adapters (Gemini via OpenAI-compatible API; Claude Messages API) |
| `agent/gateway.py`, `agent/fake.py` | Telegram access (only "bot" and "group"); in-memory fake for tests |
| `agent/safety.py` | `SecretGuard`: blocks secrets in messages/files; stricter `check_public` for GitHub |
| `agent/ga6.py`, `agent/github.py` | GA6 client + headless chart browser; one-commit GitHub publisher |
| `agent/ga6_save.py` | Check all + Save on the exam page (the official score); plain code, not an LLM tool |
| `agent/config.py` | Settings from `.env` (secrets never go into `os.environ`) |
| `agent/selftest.py` | Real-LLM check against a simulated bot (`--google` / `--claude` force a fallback) |
| `deploy/` | `setup.sh` (VM install), `tds-agent.service`, `upload.ps1` / `upload.sh` |
| `tests/` | Offline tests: scripted LLM, fake Telegram, fake GA6 server, mocked GitHub and Gemini |

## Rules that matter
- **GA6 and Telegram stay separate.** Separate prompts, tool lists, notes files (`notes.md` / `notes-ga6.md`)
  and lanes. Putting GA6 instructions into Telegram runs once made the model skip Telegram tasks as "not GA6".
  Never let a change for one leak into the other's prompt or tools.
- **A GA6 Save must never lose marks.** Only the latest Save counts, so `ga6_save.py` compares the outgoing
  request with the previous save and drops it if a mark or answer would go. Keep that guard.
- **Never open a second Telegram connection with the service's login while it runs.** Telegram then delivers
  new messages to the other connection and the service goes deaf. To test, send `/test_agent` from a phone.
- **The agent must not change recorded answers.** `send_message` refuses `/answer <task> ...` when that task
  already has a recorded answer (some tasks allow only a few changes). Keep that guard.
- **Restarts must not replay old messages.** `data/state.json` stores the newest handled bot message; the
  startup catch-up only runs for newer ones.
- **Secrets:** never commit `.env`, `data/`, `workspace/`, `*.session`. Tokens (LLM keys, GA6 `quizSign`, GitHub)
  stay in the agent process: tool code runs as a separate user with secret env vars stripped, and tool output is
  scrubbed (`SecretGuard.scrub`). Anything published to GitHub must pass `check_public` (no emails, sign-in links,
  tokens).
- **LF line endings** everywhere (`.gitattributes` enforces it). CRLF breaks `deploy/setup.sh` on the VM. When
  editing files with scripts on Windows, write with `newline="\n"`.
- **Fallback LLMs:** AI Pipe is primary. Google free-tier keys allow ~20 requests/day per model, so
  `GOOGLE_MODEL` is a list the adapter rotates through; per-minute 429s are waited out. Gemini 3 thought
  signatures (`tool_calls[i].extra_content`) must be preserved; `_assistant_dict` in `runner.py` keeps them.

## Commands
```bash
# offline tests (no keys needed; test_ga6 needs `uv run playwright install chromium` once)
PYTHONIOENCODING=utf-8 uv run python tests/test_loop.py
PYTHONIOENCODING=utf-8 uv run python tests/test_ga6.py
PYTHONIOENCODING=utf-8 uv run python tests/test_llm.py

# on the VM
cd /opt/tds-agent
sudo -u tdsagent .venv/bin/python -m agent.selftest            # real LLM, simulated bot
sudo -u tdsagent PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright .venv/bin/python -m agent.ga6   # GA6 preflight
journalctl -u tds-agent -f
```
Deploy a change: run `deploy/upload.ps1` (Windows) or `deploy/upload.sh` (macOS/Linux), which re-runs
`setup.sh` (keeps `.env`, the session and state), then `sudo systemctl restart tds-agent`.

## When changing behaviour
Add or update an offline test in `tests/` first. Agent-loop tests use a `ScriptedLLM` that returns fixed tool
calls, so they check the plumbing, not model judgement; for model behaviour, extend `agent/selftest.py` with a
scenario and run it on the VM.
