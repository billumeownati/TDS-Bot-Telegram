"""GA6 exam access (status, chart, submit) and a headless browser for the chart page.

The GA6 site signs you in with Google once and then identifies you by your email plus a `quizSign`
token. The agent keeps both in .env and calls the same endpoints the exam page calls:

    GET  /night-chart-status?email&quizSign&questionId   -> {active, deadline, score, history}
    GET  /questionData?email&quizSign&questionId          -> your chart page
    POST /night-chart-submit {email, quizSign, url}       -> {correct, total, score} or {error}

Check your setup on the VM:   python -m agent.ga6
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from .config import Config
from .safety import SecretGuard

CHART_QID = "q-night-chart-server"
PERMALINK = re.compile(r"^https://github\.com/[^/\s]+/[^/\s]+/blob/[0-9a-f]{40}/(?:[^\s?#]+/)?report\.json$")


class Ga6AuthError(RuntimeError):
    pass


class Ga6Client:
    def __init__(self, cfg: Config, http: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.http = http or httpx.AsyncClient(timeout=30, follow_redirects=True,
                                              headers={"User-Agent": "tds-agent"})

    def _params(self) -> dict:
        return {"email": self.cfg.ga6_email, "quizSign": self.cfg.ga6_quiz_sign, "questionId": CHART_QID}

    def chart_url(self) -> str:
        return f"{self.cfg.ga6_base}/questionData?{urlencode(self._params())}"

    async def status(self) -> dict:
        r = await self.http.get(f"{self.cfg.ga6_base}/night-chart-status", params=self._params(),
                                headers={"Cache-Control": "no-store"})
        if r.status_code in (401, 403):
            raise Ga6AuthError(f"GA6 refused the sign-in token (HTTP {r.status_code}). Get a new quizSign.")
        r.raise_for_status()
        return r.json()

    async def submit(self, url: str) -> dict:
        url = url.strip()
        if not PERMALINK.match(url):
            raise ValueError("Not a commit permalink. Use https://github.com/OWNER/REPO/blob/<40-char commit sha>/report.json")
        r = await self.http.post(f"{self.cfg.ga6_base}/night-chart-submit",
                                 json={"email": self.cfg.ga6_email, "quizSign": self.cfg.ga6_quiz_sign, "url": url})
        try:
            body = r.json()
        except ValueError:
            body = {"error": r.text[:500]}
        body["http_status"] = r.status_code
        return body

    async def aclose(self) -> None:
        await self.http.aclose()


# Runs in the page after it loads: finds the chart and any data the chart library holds.
PROBE_JS = r"""
() => {
  const out = {title: document.title, url_path: location.pathname, libraries: [], charts: []};
  const safe = (v, n = 20000) => { try { const s = JSON.stringify(v); return s && s.length > n ? s.slice(0, n) + '...' : s; } catch (e) { return String(e); } };
  if (window.Chart) {
    out.libraries.push('Chart.js');
    const inst = window.Chart.instances ? Object.values(window.Chart.instances) : [];
    for (const c of inst) out.charts.push({lib: 'Chart.js', type: c.config?.type, labels: safe(c.data?.labels),
      datasets: safe((c.data?.datasets || []).map(d => ({label: d.label, data: d.data})))});
  }
  if (window.echarts) {
    out.libraries.push('ECharts');
    for (const el of document.querySelectorAll('div')) {
      const c = window.echarts.getInstanceByDom && window.echarts.getInstanceByDom(el);
      if (c) { const o = c.getOption(); out.charts.push({lib: 'ECharts', xAxis: safe(o.xAxis), series: safe(o.series)}); }
    }
  }
  if (window.Highcharts) {
    out.libraries.push('Highcharts');
    for (const c of (window.Highcharts.charts || []).filter(Boolean))
      out.charts.push({lib: 'Highcharts', series: safe(c.series.map(s => ({name: s.name, data: s.options.data})))});
  }
  if (window.Plotly) out.libraries.push('Plotly');
  for (const el of document.querySelectorAll('.js-plotly-plot')) out.charts.push({lib: 'Plotly', data: safe(el.data)});
  if (window.vegaEmbed || window.vega) out.libraries.push('Vega');
  if (window.d3) out.libraries.push('d3');
  const bound = [...document.querySelectorAll('svg *')].filter(e => e.__data__ !== undefined).slice(0, 400);
  if (bound.length) out.d3_bound_data = safe(bound.map(e => ({tag: e.tagName, cls: e.getAttribute('class'), d: e.__data__})));
  out.counts = {canvas: document.querySelectorAll('canvas').length, svg: document.querySelectorAll('svg').length,
                svg_shapes: document.querySelectorAll('svg rect, svg circle, svg path').length,
                scripts: document.scripts.length, iframes: document.querySelectorAll('iframe').length};
  out.data_attributes = safe([...document.querySelectorAll('*')].filter(e => [...e.attributes].some(a => a.name.startsWith('data-')))
    .slice(0, 200).map(e => Object.fromEntries([...e.attributes].filter(a => a.name.startsWith('data-') || a.name === 'aria-label').map(a => [a.name, a.value]))));
  out.globals = Object.keys(window).filter(k => !/^(webkit|on|chrome|__)/.test(k)).slice(-60);
  out.text = document.body ? document.body.innerText.slice(0, 4000) : '';
  return out;
}
"""


class ChartBrowser:
    """One headless Chromium page, kept open for the length of a run."""

    def __init__(self, workspace: Path, guard: SecretGuard):
        self.ws = workspace
        self.guard = guard
        self._pw = self._browser = self.page = None
        self.dir: Path | None = None
        self.saved: list[str] = []

    async def _start(self):
        from playwright.async_api import async_playwright  # imported late: only needed for GA6
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
        ctx = await self._browser.new_context(viewport={"width": 1400, "height": 900}, device_scale_factor=1)
        self.page = await ctx.new_page()
        self.page.on("response", lambda r: asyncio.ensure_future(self._save_response(r)))

    def _write(self, name: str, data: bytes | str) -> str:
        p = self.dir / name
        if isinstance(data, str):
            p.write_text(self.guard.scrub(data), encoding="utf-8")
        else:
            p.write_bytes(data)
        rel = p.relative_to(self.ws).as_posix()
        self.saved.append(rel)
        return rel

    async def _save_response(self, r) -> None:
        try:
            ctype = (r.headers.get("content-type") or "").lower()
            kind = r.request.resource_type
            if kind not in ("xhr", "fetch", "document", "script") or len(self.saved) > 80:
                return
            if kind == "script" and any(h in r.url for h in ("cdn.", "googleapis", "jsdelivr", "unpkg", "cdnjs")):
                return  # library code, not data
            body = await r.body()
            if len(body) > 3_000_000:
                return
            ext = "json" if "json" in ctype else "csv" if "csv" in ctype else "js" if "javascript" in ctype else "html" if "html" in ctype else "txt"
            stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", r.url.split("?")[0].rsplit("/", 1)[-1] or "index")[:60]
            self._write(f"net_{len(self.saved):02d}_{kind}_{stem}.{ext}", body.decode("utf-8", "replace"))
        except Exception:
            pass

    async def open(self, url: str) -> str:
        if self.page is None:
            await self._start()
        self.dir = self.ws / "ga6" / time.strftime("chart_%Y%m%d_%H%M%S")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.saved = []
        resp = await self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            await self.page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        await self.page.wait_for_timeout(1500)
        probe = await self.page.evaluate(PROBE_JS)
        self._write("page.html", await self.page.content())
        self._write("probe.json", json.dumps(probe, indent=1))
        shot = self._write("screenshot.png", await self.page.screenshot(full_page=True))
        summary = {"http_status": resp.status if resp else None, "title": probe.get("title"),
                   "libraries": probe.get("libraries"), "counts": probe.get("counts"),
                   "charts_found": len(probe.get("charts", [])), "saved_dir": self.dir.relative_to(self.ws).as_posix(),
                   "files": self.saved, "screenshot": shot}
        return self.guard.scrub(json.dumps(summary, indent=1) + "\n\nVisible text:\n" + (probe.get("text") or "")[:3000])

    async def act(self, action: str, js: str | None = None, x: float | None = None, y: float | None = None,
                  selector: str | None = None) -> tuple[str, str | None]:
        """Returns (text result, screenshot path or None)."""
        if self.page is None:
            raise RuntimeError("No chart open. Call ga6_open_chart first.")
        p = self.page
        if action == "eval":
            if not js:
                raise ValueError("eval needs js")
            body = js.strip()
            fn = body if re.match(r"^(async\s*)?(\([^)]*\)|\w+)\s*=>|^(async\s+)?function\b", body) else f"async () => {{ {body} }}"
            res = await p.evaluate(fn)
            return self.guard.scrub(json.dumps(res, default=str)), None
        if action in ("hover", "click"):
            if selector:
                await (p.hover(selector) if action == "hover" else p.click(selector))
            else:
                if x is None or y is None:
                    raise ValueError(f"{action} needs x and y (page pixels) or a selector")
                await p.mouse.move(float(x), float(y))
                if action == "click":
                    await p.mouse.click(float(x), float(y))
            await p.wait_for_timeout(350)
            return f"{action} done", None
        if action == "screenshot":
            n = len([s for s in self.saved if "shot_" in s])
            data = await (p.locator(selector).first.screenshot() if selector else p.screenshot(full_page=False))
            path = self._write(f"shot_{n:02d}.png", data)
            return f"saved {path}", path
        if action == "text":
            return self.guard.scrub((await p.inner_text(selector or "body"))[:20000]), None
        raise ValueError("action must be one of: eval, hover, click, screenshot, text")

    async def aclose(self) -> None:
        try:
            if self._browser:
                await self._browser.close()
            if self._pw:
                await self._pw.stop()
        finally:
            self._pw = self._browser = self.page = None


async def _check() -> None:
    """python -m agent.ga6 : preflight for the chart task (GA6 token, Chromium, GitHub repo + token)."""
    from .config import load_config
    from .github import GitHubPublisher
    cfg = load_config(require_llm=False, require_tg=False)
    ok = True
    if not cfg.ga6_enabled:
        raise SystemExit("Set GA6_EMAIL and GA6_QUIZSIGN in .env first (see README).")
    c = Ga6Client(cfg)
    try:
        s = await c.status()
        print(f"[ok] GA6 token works. Chart open now: {s.get('active')}. Best score: {s.get('score')}.")
        for h in s.get("history") or []:
            print("     past chart:", {k: h.get(k) for k in ("type", "students", "perfect", "accuracy")})
    except Exception as e:
        ok = False
        print(f"[FAIL] GA6: {type(e).__name__}: {e}")
    finally:
        await c.aclose()

    try:
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            b = await pw.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
            page = await b.new_page()
            await page.set_content("<p id=x>hi</p>")
            assert await page.inner_text("#x") == "hi"
            await b.close()
        print("[ok] headless Chromium starts")
    except Exception as e:
        ok = False
        print(f"[FAIL] Chromium: {type(e).__name__}: {str(e)[:300]}")

    if not cfg.github_enabled:
        ok = False
        print("[FAIL] GitHub: set GITHUB_TOKEN and GITHUB_REPO in .env")
    else:
        gh = GitHubPublisher(cfg.github_token, cfg.github_repo, cfg.github_branch)
        try:
            r = await gh._req("GET", "")
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}: repo not found or token cannot see it")
            j = r.json()
            if j.get("private"):
                raise RuntimeError("repo is private; make it public")
            if not (j.get("permissions") or {}).get("push"):
                raise RuntimeError("token cannot push; give it Contents: Read and write on this repo")
            print(f"[ok] GitHub repo {cfg.github_repo} is public and the token can push (branch {cfg.github_branch})")
        except Exception as e:
            ok = False
            print(f"[FAIL] GitHub: {e}")
        finally:
            await gh.aclose()
    print("ALL OK" if ok else "SOME CHECKS FAILED")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(_check())
