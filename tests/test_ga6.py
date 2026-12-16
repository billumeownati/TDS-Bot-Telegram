"""Offline test of the GA6 chart flow: fake GA6 server + real headless Chromium + mocked GitHub.

    uv run python tests/test_ga6.py
"""
import asyncio
import base64
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlparse

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

EMAIL = "99f0000001@ds.study.iitm.ac.in"
SIGN = "v2.1799999999.FAKEsignatureAbc/def+ghi=="
VALUES = {f"D{i:02d}": 10000 + i * 1371 for i in range(1, 13)}
ASSIGNMENT = "NIGHT-7Q2X"
COMMITS: dict[str, dict[str, str]] = {}  # sha -> files (the mocked GitHub)

CHART = """<!doctype html><html><head><title>Your chart</title></head><body>
<h2>Revenue by day</h2><p>Assignment: <b id="aid">%s</b></p>
<svg id="c" width="800" height="300"></svg><div id="tip" style="position:absolute"></div>
<script id="d" type="application/octet-stream">%s</script>
<script>
  const vals = JSON.parse(atob(document.getElementById('d').textContent));
  const svg = document.getElementById('c'), max = Math.max(...Object.values(vals));
  Object.entries(vals).forEach(([k, v], i) => {
    const r = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    const h = 250 * v / max;
    r.setAttribute('x', 20 + i * 60); r.setAttribute('y', 280 - h); r.setAttribute('width', 40); r.setAttribute('height', h);
    r.addEventListener('mouseenter', () => document.getElementById('tip').textContent = k + ': $' + v.toLocaleString('en-US'));
    svg.appendChild(r);
  });
  // a page that leaks the signed link into its own HTML, like a real one might
  document.body.insertAdjacentHTML('beforeend', '<a id="self" href="' + location.href + '">reload</a>');
</script></body></html>"""


CHART_Q, REVIEW_Q = "q-night-chart-server", "q-funny-singing-review-server"
# The fake exam server: chart best score, what the page's Check finds for the review question, saves received.
EXAM = {"score": 0, "review": 0.5, "history": [], "saves": [], "history_status": 200}

# The parts of the real exam page that Check and Save go through.
EXAM_PAGE = """<!doctype html><html><head><title>GA6</title><style>.d-none{display:none}</style></head><body>
<button class="check-action d-none">Check all</button><button class="save-action d-none">Save</button>
<div id="notification"></div>
<form id="exam-form" onsubmit="return false">
  <input name="q-night-chart-server"><input type="hidden" name="q-funny-singing-review-server">
</form>
<button type="button" class="check-action">Check all</button><button type="button" class="save-action" disabled>Save</button>
<div id="submission-status"></div>
<script>
const user = JSON.parse(localStorage.getItem('user') || 'null');
const form = document.getElementById('exam-form'), out = document.getElementById('submission-status');
let scores = {};
async function grade() {
  const q = new URLSearchParams({email: user.email, quizSign: user.quizSign, questionId: 'q-night-chart-server'});
  const st = await (await fetch('/night-chart-status?' + q)).json();
  scores = {'q-night-chart-server': st.score, 'q-funny-singing-review-server': %s};
}
if (user) (async () => {
  const r = await fetch('/filter?quiz=tds-2026-09-ga6&history=1&email=' + encodeURIComponent(user.email),
                        {headers: {Authorization: 'Bearer ' + user.quizSign}});
  const latest = r.ok && (await r.json()).data[0];
  if (latest) {
    const b = document.createElement('button');
    b.className = 'load-answers'; b.dataset.index = '0'; b.textContent = 'Reload';
    b.onclick = () => { for (const [k, v] of Object.entries(latest.result.answers)) if (form.elements[k]) form.elements[k].value = v; };
    document.getElementById('notification').appendChild(b);
  }
  document.querySelectorAll('.save-action').forEach(x => x.disabled = false);
})();
document.querySelectorAll('.check-action').forEach(b => b.onclick = async () => {
  b.disabled = true; b.innerHTML = '<span class="spinner-border"></span>';
  await grade();
  b.disabled = false; b.textContent = 'Check all';
});
document.querySelectorAll('.save-action').forEach(b => b.onclick = async () => {
  out.innerHTML = '<span class="spinner-border"></span>';
  try {
    await grade();
    const total = Object.values(scores).reduce((a, v) => a + v, 0);
    const r = await fetch('./submit', {method: 'POST', body: JSON.stringify({answers: Object.fromEntries(new FormData(form)),
      scores, total, max: 2, quiz: 'tds-2026-09-ga6', email: user.email, quizSign: user.quizSign})});
    const saved = await r.json();
    out.textContent = 'Saved: ' + saved.total + ' / ' + saved.max;
  } catch (e) { out.textContent = 'Save failed: ' + e; }
});
</script></body></html>"""


class GA6(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(data)

    def _authed(self, q):
        return q.get("email") == EMAIL and q.get("quizSign") == SIGN

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/tds-2026-09-ga6":
            return self._send(200, EXAM_PAGE % EXAM["review"], "text/html")
        if u.path == "/filter":
            if self.headers.get("Authorization") != f"Bearer {SIGN}" or q.get("email") != EMAIL:
                return self._send(403, {"error": "bad sign"})
            return self._send(EXAM["history_status"], {"data": EXAM["history"]})
        if not self._authed(q):
            return self._send(403, {"error": "bad sign"})
        if u.path == "/night-chart-status":
            return self._send(200, {"active": True, "deadline": "2026-12-13T03:30:00.000Z", "score": EXAM["score"],
                                    "history": []})
        if u.path == "/questionData":
            blob = base64.b64encode(json.dumps(VALUES).encode()).decode()
            return self._send(200, CHART % (ASSIGNMENT, blob), "text/html")
        self._send(404, {"error": "no"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self._authed(body):
            return self._send(403, {"error": "bad sign"})
        if self.path == "/submit":
            EXAM["saves"].append(body)
            EXAM["history"].insert(0, {"total": body["total"], "max": body["max"], "time": len(EXAM["saves"]),
                                       "scores": body["scores"], "result": {"answers": body["answers"]}})
            return self._send(200, {"total": body["total"], "max": body["max"], "time": 1, "scores": body["scores"]})
        sha = body["url"].split("/blob/")[1].split("/")[0]
        files = COMMITS.get(sha, {})
        if "README.md" not in files or "extract.txt" not in files:
            return self._send(400, {"error": "README.md and extract.txt must be in the same commit"})
        rep = json.loads(files["report.json"])
        ok = sum(rep["values"].get(k) == v for k, v in VALUES.items()) if rep["assignment"] == ASSIGNMENT else 0
        self._send(200, {"correct": ok, "total": len(VALUES), "score": round(ok / len(VALUES), 3)})


srv = ThreadingHTTPServer(("127.0.0.1", 0), GA6)
threading.Thread(target=srv.serve_forever, daemon=True).start()

tmp = Path(tempfile.mkdtemp())
os.environ.update(DATA_DIR=str(tmp / "data"), WORKSPACE_DIR=str(tmp / "ws"), LLM_API_KEY="sk-test-SECRET-123456",
                  TG_API_ID="1", TG_API_HASH="hash-SECRET-abcdef", REPORT_TO_SAVED_MESSAGES="true",
                  SANDBOX_USER="", SANDBOX_PYTHON="", GA6_BASE=f"http://127.0.0.1:{srv.server_port}",
                  GA6_EMAIL=EMAIL, GA6_QUIZSIGN=SIGN, GITHUB_TOKEN="github_pat_TESTTOKEN0123456789abcdef",
                  GITHUB_REPO="student/tds-night-chart", GITHUB_BRANCH="main")

import agent.tools as tools_mod  # noqa: E402
from agent.config import load_config  # noqa: E402
from agent.fake import FakeGateway  # noqa: E402
from agent.ga6 import PERMALINK  # noqa: E402
from agent.github import GitHubPublisher, check_report  # noqa: E402
from agent.runner import Runner  # noqa: E402
from agent.safety import SecretGuard  # noqa: E402


def mock_github() -> httpx.MockTransport:
    state = {"head": "0" * 40, "trees": {}}
    COMMITS[state["head"]] = {}

    def handle(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"].startswith("Bearer github_pat_")
        path = req.url.path.split("/repos/student/tds-night-chart", 1)[1]
        body = json.loads(req.content) if req.content else {}
        if req.method == "GET" and path == "":
            return httpx.Response(200, json={"private": False, "default_branch": "main"})
        if req.method == "GET" and path == "/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": state["head"]}})
        if req.method == "GET" and path.startswith("/git/commits/"):
            return httpx.Response(200, json={"tree": {"sha": "t-" + path.rsplit("/", 1)[1]}})
        if req.method == "POST" and path == "/git/trees":
            base = COMMITS.get(body["base_tree"][2:], {})
            files = {**base, **{e["path"]: e["content"] for e in body["tree"]}}
            tid = f"tree{len(state['trees'])}"
            state["trees"][tid] = files
            return httpx.Response(201, json={"sha": tid})
        if req.method == "POST" and path == "/git/commits":
            sha = f"{len(COMMITS):040x}"
            COMMITS[sha] = state["trees"][body["tree"]]
            return httpx.Response(201, json={"sha": sha})
        if req.method == "PATCH" and path == "/git/refs/heads/main":
            state["head"] = body["sha"]
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": f"unmocked {req.method} {path}"})

    return httpx.MockTransport(handle)


class TestPublisher(GitHubPublisher):
    def __init__(self, token, repo, branch="main"):
        super().__init__(token, repo, branch, http=httpx.AsyncClient(transport=mock_github(), headers={
            "Authorization": f"Bearer {token}"}))

    async def verify_public(self, sha, path, expected, tries=1):
        return COMMITS[sha][path] == expected


tools_mod.GitHubPublisher = TestPublisher


def call(name, **args):
    return NS(id=f"c{name}{len(json.dumps(args))}", function=NS(name=name, arguments=json.dumps(args)))


class ScriptedLLM:
    def __init__(self, steps):
        self.steps = list(steps)
        self.chat = NS(completions=NS(create=self.create))
        self.tool_names = None
        self.all_text = []

    async def create(self, **kw):
        self.tool_names = {t["function"]["name"] for t in kw["tools"]}
        self.system = kw["messages"][0]["content"]
        last = next((m["content"] for m in reversed(kw["messages"]) if m.get("role") == "tool"), "")
        self.all_text.append(json.dumps(kw["messages"][1:], default=str))
        return NS(usage=None, choices=[NS(message=NS(content="", tool_calls=self.steps.pop(0)(last)))])


def unit_checks():
    g = SecretGuard([SIGN], Path(tempfile.gettempdir()), [EMAIL])
    url = f"https://x/questionData?email={EMAIL.replace('@', '%40')}&quizSign=" + SIGN.replace("/", "%2F").replace("+", "%2B").replace("=", "%3D")
    assert EMAIL.split("@")[0] not in g.scrub(url) and "FAKEsignature" not in g.scrub(url), g.scrub(url)
    for bad in ("see https://exam/questionData?x=1", "student 23f9999999@ds.study.iitm.ac.in", "ghp_" + "a" * 30):
        try:
            g.check_public(bad)
            raise AssertionError(f"not blocked: {bad}")
        except PermissionError:
            pass
    g.check_public("Values read from the chart page's embedded data. Contact: noreply@github.com")
    for bad in ('{"assignment":"X","values":{"D01":"12"}}', '{"assignment":"","values":{"D01":1}}', '[1]',
                '{"assignment":"X","values":{"D01":1.5}}', '{"assignment":"X","values":{"D01":1},"extra":1}'):
        try:
            check_report(bad)
            raise AssertionError(f"accepted: {bad}")
        except ValueError:
            pass
    assert PERMALINK.match("https://github.com/a/b/blob/" + "f" * 40 + "/report.json")
    assert not PERMALINK.match("https://github.com/a/b/blob/main/report.json")
    print("ok  scrub, publish blocks, report.json and permalink checks")


async def test_chart_flow():
    cfg = load_config()
    assert cfg.ga6_enabled and cfg.github_enabled
    gw = FakeGateway(cfg.workspace, SecretGuard(cfg.secrets, cfg.workspace, cfg.private))
    ev = gw.add("bot", "x")  # placeholder; replaced by a ga6 event below
    gw.msgs["bot"].clear()
    ev.chat, ev.sender, ev.text = "ga6", "GA6 exam page", "The GA6 chart question is OPEN."
    got = {}
    extract = "Open the chart page from GA6 in headless Chromium, then in the page run:\n" \
              "JSON.parse(atob(document.getElementById('d').textContent))\n"
    llm = ScriptedLLM([
        lambda _: [call("ga6_chart_status")],
        lambda out: (got.setdefault("status", out), [call("ga6_open_chart")])[1],
        lambda out: (got.setdefault("open", out),
                     [call("chart_page", action="eval", js="return {id: document.getElementById('aid').textContent, "
                           "vals: JSON.parse(atob(document.getElementById('d').textContent)), href: location.href}")])[1],
        lambda out: (got.setdefault("eval", json.loads(out)), [call("chart_page", action="hover", selector="rect:nth-of-type(3)")])[1],
        lambda _: [call("chart_page", action="text", selector="#tip")],
        lambda out: (got.setdefault("tip", out), [
            call("write_file", path="ga6/out/report.json",
                 content=json.dumps({"assignment": got["eval"]["id"], "values": got["eval"]["vals"]})),
            call("write_file", path="ga6/out/extract.txt", content=extract + "URL: " + got["eval"]["href"]),
            call("write_file", path="ga6/out/README.md", content="GA6 night chart report.\n")])[1],
        lambda _: [call("github_publish", files=["ga6/out/report.json", "ga6/out/extract.txt", "ga6/out/README.md"])],
        lambda out: (got.setdefault("blocked", out), [call("write_file", path="ga6/out/extract.txt", content=extract)])[1],
        lambda _: [call("github_publish", files=["ga6/out/report.json", "ga6/out/extract.txt", "ga6/out/README.md"],
                        message="Night chart report")],
        lambda out: (got.setdefault("pub", json.loads(out)),
                     [call("ga6_submit_chart", url=json.loads(out)["permalinks"]["report.json"])])[1],
        lambda out: (got.setdefault("submit", json.loads(out)), [call("finish", summary="12/12")])[1],
    ])
    summary = await Runner(cfg, gw, llm).run([ev], max_steps=20)
    assert "GA6 watcher" in llm.system

    assert {"ga6_open_chart", "chart_page", "github_publish", "ga6_submit_chart"} <= llm.tool_names
    assert '"active": true' in got["status"], got["status"]
    assert "screenshot.png" in got["open"] and "NIGHT-7Q2X" in got["open"], got["open"][:500]
    assert got["eval"]["vals"] == VALUES and got["eval"]["id"] == ASSIGNMENT
    assert "<redacted>" in got["eval"]["href"], "signed link must be hidden from the LLM"
    assert got["tip"].strip() == f"D03: ${VALUES['D03']:,}", got["tip"]
    assert got["blocked"].startswith("ERROR: PermissionError"), got["blocked"]
    assert got["submit"]["correct"] == 12 and got["submit"]["total"] == 12, got["submit"]
    assert summary == "12/12"
    everything = "\n".join(llm.all_text)
    assert EMAIL not in everything and SIGN not in everything and "FAKEsignature" not in everything
    for p in (cfg.workspace / "ga6").rglob("*"):
        if p.is_file() and p.suffix != ".png":
            t = p.read_text(encoding="utf-8", errors="ignore")
            assert "FAKEsignature" not in t and EMAIL not in t, f"secret written to {p}"
    assert gw.reports and "ga6: submitted" in gw.reports[0] and gw.reports[0].startswith("📊 GA6 chart run")
    assert "Model: AI Pipe" in gw.reports[0] and "12/12" in gw.reports[0], gw.reports[0]
    print("ok  GA6 chart: open in Chromium, read data + tooltip, blocked leak, publish, submit 12/12")


async def test_telegram_run_has_no_ga6():
    """Regression: GA6 instructions in every run made the LLM skip Telegram tasks ("not GA6")."""
    cfg = load_config()
    gw = FakeGateway(cfg.workspace, SecretGuard(cfg.secrets, cfg.workspace, cfg.private))
    trig = gw.add("bot", "Agent test (0 marks). Write this exact line to a file... Send /test_agent HASH")
    llm = ScriptedLLM([lambda _: [call("finish", summary="x")]])
    await Runner(cfg, gw, llm).run([trig])
    assert not {"ga6_chart_status", "ga6_open_chart", "chart_page", "ga6_submit_chart"} & llm.tool_names, llm.tool_names
    assert "github_publish" in llm.tool_names
    assert "GA6" not in llm.system and "0 marks" in llm.system
    print("ok  Telegram runs get no GA6 tools or instructions")


async def test_check_and_save():
    """The official score is the latest page Save, so it must add the chart mark and never lose another one."""
    from agent.ga6_save import AutoSave, SaveRefused, check_and_save

    cfg = load_config()
    guard = SecretGuard(cfg.secrets, cfg.workspace, cfg.private)
    earlier = {"total": 0.5, "max": 2, "time": 0, "scores": {REVIEW_Q: 0.5},
               "result": {"answers": {REVIEW_Q: "receipt-1", CHART_Q: ""}}}

    def reset(**kw):
        EXAM.update({"score": 1, "review": 0.5, "history": [earlier], "saves": [], "history_status": 200, **kw})

    async def refused(why: str):
        try:
            await check_and_save(cfg, guard)
            raise AssertionError("saved anyway")
        except SaveRefused as e:
            assert why in str(e), e
        assert not EXAM["saves"], EXAM["saves"]

    reset()
    plan = await check_and_save(cfg, guard, dry_run=True)
    assert plan == {"dry_run": True, "chart": 1, "total": 1.5, "max": 2} and not EXAM["saves"], plan
    done = await check_and_save(cfg, guard)
    assert done == {"chart": 1, "total": 1.5, "max": 2}, done
    assert EXAM["saves"][0]["answers"][REVIEW_Q] == "receipt-1", "latest save's answers must be reloaded"

    reset(review=0)
    await refused(REVIEW_Q)  # would lower another question's mark
    reset(history=[{**earlier, "result": {"answers": {"q-gone": "kept"}}}])
    await refused("q-gone")  # would empty a saved answer
    reset(history_status=500)
    await refused("save history")  # cannot compare, so do not save

    reset()
    state = cfg.data_dir / "ga6-saved.json"
    state.unlink(missing_ok=True)
    auto = AutoSave(cfg, guard)
    assert await auto.tick(0) is None and not EXAM["saves"]
    note = await auto.tick(1)
    assert "Check and Save done" in note and len(EXAM["saves"]) == 1, note
    assert await auto.tick(1) is None and await AutoSave(cfg, guard).tick(1) is None and len(EXAM["saves"]) == 1

    state.unlink()
    assert await AutoSave(cfg, guard).tick(1) is None and len(EXAM["saves"]) == 1, "already in the latest save"

    state.unlink()
    reset(history_status=500)
    warn = await AutoSave(cfg, guard).tick(1)
    assert warn.startswith("⚠️") and "press Check all and Save" in warn and not EXAM["saves"], warn
    assert EMAIL not in warn and "FAKEsignature" not in warn
    EXAM.update(score=0, history=[], history_status=200)
    print("ok  GA6 Check and Save: adds the chart mark, keeps other marks, refuses when unsure, saves once")


async def main():
    unit_checks()
    await test_telegram_run_has_no_ga6()
    await test_chart_flow()
    await test_check_and_save()
    print("ALL GA6 TESTS PASSED")


asyncio.run(main())
srv.shutdown()
