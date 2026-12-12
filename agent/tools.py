"""Tools the LLM can call."""
from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import re
import shutil
import sys
import time
from pathlib import Path

import httpx

from .config import Config
from .ga6 import ChartBrowser, Ga6Client
from .github import GitHubPublisher, check_report

MAX_OUT = 7000
ANSWER_CMD = re.compile(r"^\s*/answer\s+(\S+)", re.I)
NEGATIVE = re.compile(r"incorrect|wrong|invalid|not (?:valid|accepted|recorded)|try again|error", re.I)
SECRET_ENV_PREFIXES = ("TG_", "LLM_", "OPENAI", "AIPIPE", "ANTHROPIC", "GA6_", "GITHUB", "GH_", "GOOGLE", "GEMINI")


def clip(s: str, n: int = MAX_OUT) -> str:
    if len(s) <= n:
        return s
    return s[: n // 2] + f"\n...[{len(s) - n} chars cut]...\n" + s[-n // 2:]


def _fn(name, desc, props, required=()):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": list(required)}}}


CHAT = {"type": "string", "enum": ["bot", "group"], "description": "bot = DM with the task bot; group = your P2 group"}

SCHEMAS = [
    _fn("run_python", "Run a Python script in the workspace and return stdout/stderr. Packages: pandas, numpy, "
        "requests, httpx, bs4, lxml, openpyxl, scipy, matplotlib, pillow, duckdb, opencv (cv2), playwright (headless "
        "Chromium, for any public web page). Install more with run_shell "
        "('python -m pip install X'). Print what you need to see.",
        {"code": {"type": "string"}, "timeout_s": {"type": "integer"}}, ["code"]),
    _fn("run_shell", "Run a bash command in the workspace directory (Linux). Returns exit code and output.",
        {"command": {"type": "string"}, "timeout_s": {"type": "integer"}}, ["command"]),
    _fn("fetch_url", "HTTP request; returns status, headers and the body (text, clipped).",
        {"url": {"type": "string"}, "method": {"type": "string"}, "headers": {"type": "object"},
         "body": {"type": "string"}}, ["url"]),
    _fn("read_file", "Read a text file from the workspace.", {"path": {"type": "string"}}, ["path"]),
    _fn("write_file", "Write a text file into the workspace.",
        {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _fn("view_image", "Look at an image file from the workspace.", {"path": {"type": "string"}}, ["path"]),
    _fn("get_messages", "Read recent messages of a chat (oldest first).",
        {"chat": CHAT, "limit": {"type": "integer"}}, ["chat"]),
    _fn("send_message", "Send a plain-text message from the user's Telegram account.",
        {"chat": CHAT, "text": {"type": "string"},
         "reply_to": {"type": "integer", "description": "message id to reply to (optional)"}}, ["chat", "text"]),
    _fn("send_file", "Send a workspace file as a document.",
        {"chat": CHAT, "path": {"type": "string"}, "caption": {"type": "string"}}, ["chat", "path"]),
    _fn("click_button", "Press an inline button on a message.",
        {"chat": CHAT, "message_id": {"type": "integer"}, "text": {"type": "string"}},
        ["chat", "message_id", "text"]),
    _fn("download_attachment", "Download a message's file/photo into the workspace; returns its path.",
        {"chat": CHAT, "message_id": {"type": "integer"}}, ["chat", "message_id"]),
    _fn("wait_for_messages", "Wait for new incoming messages in a chat (e.g. the bot's verdict after you "
        "answer). Returns them, or nothing after the timeout.",
        {"chat": CHAT, "timeout_s": {"type": "integer", "description": "default 60, max 300"}}, ["chat"]),
    _fn("save_note", "Save a note that future runs will see (e.g. task rules, what was already answered).",
        {"text": {"type": "string"}}, ["text"]),
    _fn("finish", "End this run. Call when the task is done, or when nothing needs doing.",
        {"summary": {"type": "string", "description": "one or two lines: what you did and the outcome"}},
        ["summary"]),
]


GA6_SCHEMAS = [
    _fn("ga6_chart_status", "GA6 'chart without a CSV' question: is a chart open now, its deadline, your best score.", {}),
    _fn("ga6_open_chart", "Open YOUR chart (signed in) in a headless browser. Saves page.html, probe.json (chart library "
        "data found in the page), screenshot.png and every data/XHR response into a workspace folder for run_python, "
        "and returns a summary. The page stays open for chart_page.", {}),
    _fn("chart_page", "Act on the open chart page. action: eval (run JavaScript in the page, return JSON; e.g. read "
        "chart objects, SVG attributes, tooltip text), hover / click (x,y page pixels or a CSS selector), screenshot "
        "(optionally of a selector; you will see it), text (innerText of selector or body).",
        {"action": {"type": "string", "enum": ["eval", "hover", "click", "screenshot", "text"]},
         "js": {"type": "string", "description": "for eval: an expression body with return, or an (async) arrow function"},
         "x": {"type": "number"}, "y": {"type": "number"}, "selector": {"type": "string"}}, ["action"]),
    _fn("ga6_submit_chart", "Submit the GitHub permalink to report.json for grading. Returns exact values correct/total "
        "and your best mark. You may resubmit while the chart is open; the best score counts.",
        {"url": {"type": "string", "description": "https://github.com/OWNER/REPO/blob/<commit sha>/report.json"}}, ["url"]),
]

GITHUB_SCHEMAS = [
    _fn("github_publish", "Commit workspace files to the student's public GitHub repo in ONE commit and return "
        "permalinks at that commit. Every file is checked: no tokens, sign-in links or student emails. A file "
        "named report.json must be {\"assignment\": str, \"values\": {code: int}}.",
        {"files": {"type": "array", "items": {"type": "string"}, "description": "workspace paths"},
         "dest_dir": {"type": "string", "description": "folder in the repo (default: repo root)"},
         "message": {"type": "string"}}, ["files"]),
]


TELEGRAM_TOOLS = {"get_messages", "send_message", "send_file", "click_button", "download_attachment",
                  "wait_for_messages"}


def schemas_for(cfg: Config, ga6: bool = False) -> list[dict]:
    """GA6 and Telegram are separate assignments: GA6 runs get no Telegram tools, Telegram runs no GA6 tools."""
    github = GITHUB_SCHEMAS if cfg.github_enabled else []
    if ga6:
        return [s for s in SCHEMAS if s["function"]["name"] not in TELEGRAM_TOOLS] + GA6_SCHEMAS + github
    return SCHEMAS + github


class ToolBox:
    def __init__(self, cfg: Config, gateway, seen: set, ga6: bool = False):
        self.cfg = cfg
        self.gw = gateway
        self.seen = seen
        self.ws = cfg.workspace.resolve()
        self.pending_images: list[tuple[str, str]] = []  # (path, data-url)
        self.sent: list[str] = []
        self.finished: str | None = None
        self._n = 0
        self.guard = getattr(gateway, "guard", None)
        self.schemas = schemas_for(cfg, ga6)
        self._names = {x["function"]["name"] for x in self.schemas}
        self.ga6 = Ga6Client(cfg) if ga6 and cfg.ga6_enabled else None
        self.notes_file = cfg.data_dir / ("notes-ga6.md" if ga6 else "notes.md")
        self.github = GitHubPublisher(cfg.github_token, cfg.github_repo, cfg.github_branch) if cfg.github_enabled else None
        self.browser: ChartBrowser | None = None

    async def aclose(self) -> None:
        for res in (self.browser, self.ga6, self.github):
            if res is not None:
                try:
                    await res.aclose()
                except Exception:
                    pass

    # ---------- helpers ----------
    def _path(self, p: str) -> Path:
        path = (self.ws / p).resolve() if not Path(p).is_absolute() else Path(p).resolve()
        if not path.is_relative_to(self.ws):
            raise PermissionError(f"Path must be inside the workspace {self.ws}")
        return path

    def _env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(SECRET_ENV_PREFIXES)}
        env.update(PYTHONIOENCODING="utf-8", MPLBACKEND="Agg")
        if self.cfg.sandbox_python:
            env["PATH"] = str(Path(self.cfg.sandbox_python).parent) + os.pathsep + env.get("PATH", "")
        return env

    def _argv(self, command: str) -> list[str]:
        if self.cfg.sandbox_user:
            venv_bin = str(Path(self.cfg.sandbox_python).parent) if self.cfg.sandbox_python else ""
            path = ":".join(filter(None, [venv_bin, "/usr/local/bin:/usr/bin:/bin"]))
            return ["sudo", "-n", "-u", self.cfg.sandbox_user, "--", "env", "-i", f"PATH={path}",
                    f"HOME=/home/{self.cfg.sandbox_user}", "LANG=C.UTF-8", "MPLBACKEND=Agg",
                    "PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright",
                    "PYTHONIOENCODING=utf-8", "bash", "-c", 'umask 002; eval "$1"', "_", command]
        bash = shutil.which("bash")
        if bash:
            return [bash, "-c", command]
        return ["cmd", "/c", command]

    async def _exec(self, command: str, timeout_s: int | None) -> str:
        timeout = min(int(timeout_s or self.cfg.cmd_timeout_s), 900)
        proc = await asyncio.create_subprocess_exec(
            *self._argv(command), cwd=str(self.ws), env=None if self.cfg.sandbox_user else self._env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return f"TIMEOUT after {timeout}s"
        return f"exit={proc.returncode}\n" + clip(out.decode("utf-8", "replace"))

    # ---------- tools ----------
    async def run_python(self, code: str, timeout_s: int | None = None) -> str:
        self._n += 1
        script = self.ws / "scripts" / f"run_{int(time.time())}_{self._n}.py"
        script.parent.mkdir(exist_ok=True)
        script.write_text(code, encoding="utf-8")
        py = "python" if (self.cfg.sandbox_user or self.cfg.sandbox_python) else f'"{sys.executable}"'
        return await self._exec(f'{py} "{script.relative_to(self.ws).as_posix()}"', timeout_s)

    async def run_shell(self, command: str, timeout_s: int | None = None) -> str:
        return await self._exec(command, timeout_s)

    async def fetch_url(self, url: str, method: str = "GET", headers: dict | None = None, body: str | None = None) -> str:
        async with httpx.AsyncClient(follow_redirects=True, timeout=60) as c:
            r = await c.request(method.upper(), url, headers=headers, content=body)
        hdrs = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "content-length", "location")}
        return f"status={r.status_code} headers={hdrs}\n" + clip(r.text)

    async def read_file(self, path: str) -> str:
        return clip(self._path(path).read_text(encoding="utf-8", errors="replace"))

    async def write_file(self, path: str, content: str) -> str:
        p = self._path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} chars to {p.relative_to(self.ws)}"

    async def view_image(self, path: str) -> str:
        p = self._path(path)
        mime = mimetypes.guess_type(p.name)[0] or "image/png"
        data = base64.b64encode(p.read_bytes()).decode()
        self.pending_images.append((p.name, f"data:{mime};base64,{data}"))
        return f"image {p.name} attached below"

    async def get_messages(self, chat: str, limit: int = 20) -> str:
        msgs = await self.gw.history(chat, max(1, min(int(limit), 100)))
        self.seen.update(m.key for m in msgs)
        return "\n\n".join(m.render() for m in msgs) or "(no messages)"

    async def _check_not_reanswer(self, chat: str, text: str) -> None:
        """Refuse to change an answer the bot already recorded (some tasks allow few changes)."""
        m = ANSWER_CMD.match(text)
        if not m:
            return
        task = m.group(1).lower()
        msgs = await self.gw.history(chat, 60)
        last_mine = max((i for i, x in enumerate(msgs) if x.out and (ANSWER_CMD.match(x.text or "") or [None, ""])[1].lower() == task),
                        default=None)
        if last_mine is None:
            return
        reply = next((x.text for x in msgs[last_mine + 1:] if not x.out), "")
        if reply and NEGATIVE.search(reply) and not re.search(r"\b(recorded|accepted|correct)\b", reply, re.I):
            return  # the bot rejected it: fixing it is fine
        raise PermissionError(f"Blocked: you already answered '{task}' (\"{msgs[last_mine].text[:80]}\") and the bot "
                              "recorded it. Changing a recorded answer is not allowed. Call finish if nothing else is asked.")

    async def send_message(self, chat: str, text: str, reply_to: int | None = None) -> str:
        await self._check_not_reanswer(chat, text)
        ids = await self.gw.send(chat, text, reply_to)
        self.sent.append(f"{chat}: {text[:200]}")
        return f"sent to {chat}, message id(s) {ids}"

    async def send_file(self, chat: str, path: str, caption: str = "") -> str:
        mid = await self.gw.send_file(chat, self._path(path), caption)
        self.sent.append(f"{chat}: [file {path}] {caption[:100]}")
        return f"sent file to {chat}, message id {mid}"

    async def click_button(self, chat: str, message_id: int, text: str) -> str:
        res = await self.gw.click(chat, int(message_id), text)
        self.sent.append(f"{chat}: [clicked '{text}' on #{message_id}]")
        return res

    async def download_attachment(self, chat: str, message_id: int) -> str:
        p = await self.gw.download(chat, int(message_id))
        return f"saved to {Path(p).resolve().relative_to(self.ws).as_posix()}"

    async def wait_for_messages(self, chat: str, timeout_s: int = 60) -> str:
        # Anything newer than the last message the model has seen counts as new.
        after = max((k[1] for k in self.seen if k[0] == chat), default=0)
        if not after:
            after = max((m.id for m in await self.gw.history(chat, 5)), default=0)
        fresh = await self.gw.wait_new(chat, after, max(5, min(int(timeout_s), 300)), self.seen)
        fresh = [m for m in fresh if m.key not in self.seen]
        self.seen.update(m.key for m in fresh)
        return "\n\n".join(m.render() for m in fresh) or "(nothing new yet)"

    async def save_note(self, text: str) -> str:
        with open(self.notes_file, "a", encoding="utf-8") as f:
            f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {text.strip()}\n")
        return "noted"

    # ---------- GA6 + GitHub ----------
    async def ga6_chart_status(self) -> str:
        st = await self.ga6.status()
        return json.dumps(st, indent=1)

    async def ga6_open_chart(self) -> str:
        if self.browser is None:
            self.browser = ChartBrowser(self.ws, self.guard)
        out = await self.browser.open(self.ga6.chart_url())
        shot = self.browser.dir / "screenshot.png"
        if shot.exists():
            await self.view_image(shot.relative_to(self.ws).as_posix())
        return out

    async def chart_page(self, action: str, js: str | None = None, x: float | None = None, y: float | None = None,
                         selector: str | None = None) -> str:
        if self.browser is None:
            return "ERROR: no chart open; call ga6_open_chart first"
        text, shot = await self.browser.act(action, js, x, y, selector)
        if shot:
            await self.view_image(shot)
        return text

    async def ga6_submit_chart(self, url: str) -> str:
        res = await self.ga6.submit(url)
        self.sent.append(f"ga6: submitted {url} -> {res.get('correct')}/{res.get('total')} score {res.get('score')}"
                         + (f" error {res['error']}" if res.get("error") else ""))
        return json.dumps(res)

    async def github_publish(self, files: list[str], dest_dir: str = "", message: str = "") -> str:
        if not files:
            raise ValueError("files is empty")
        out, notes = {}, []
        for f in files:
            p = self._path(f)
            if p.stat().st_size > 1_000_000:
                raise ValueError(f"{f} is over 1 MB")
            text = p.read_text(encoding="utf-8")
            repo_path = "/".join(x for x in (dest_dir.strip("/"), p.name) if x)
            self.guard.check_public(text, what=repo_path)
            self.guard.check_public(repo_path, what="the file path")
            if p.name == "report.json":
                notes.append(check_report(text))
            out[repo_path] = text
        msg = message or "Update " + ", ".join(out)
        self.guard.check_public(msg, what="the commit message")
        res = await self.github.publish(out, msg)
        sha = res["commit"]
        rep = next((k for k in out if k.endswith("report.json")), None)
        if rep:
            ok = await self.github.verify_public(sha, rep, out[rep])
            notes.append("verified publicly readable at this commit" if ok else
                         "WARNING: could not read report.json anonymously yet; check the repo is public")
        self.sent.append(f"github: commit {sha[:10]} {', '.join(out)}")
        return json.dumps({**res, "notes": notes}, indent=1)

    async def finish(self, summary: str) -> str:
        self.finished = summary
        return "ok"

    async def call(self, name: str, args_json: str) -> str:
        fn = getattr(self, name, None) if name in self._names else None
        if fn is None:
            return f"ERROR: unknown tool {name}"
        try:
            args = json.loads(args_json or "{}")
        except json.JSONDecodeError as e:
            return f"ERROR: arguments are not valid JSON: {e}"
        try:
            out = await fn(**args)
        except Exception as e:  # report to the model so it can adapt
            out = f"ERROR: {type(e).__name__}: {e}"
        return self.guard.scrub(out) if self.guard else out
