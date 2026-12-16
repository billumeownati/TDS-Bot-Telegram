"""Press "Check all" and "Save" on the GA6 exam page, so the chart mark is part of the official score.

A chart submit records the best score for the chart only; the exam's official score is the latest Save of the
whole page. So this drives the real page in headless Chromium: sign in with .env's quizSign, reload the latest
save, Check all, Save. Before the Save request leaves the browser it is compared with that latest save, and
dropped if it would lower a mark or empty an answer.

    python -m agent.ga6_save --dry-run     # everything except sending the Save
    python -m agent.ga6_save
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from urllib.parse import urlparse

import httpx

from .config import Config
from .ga6 import CHART_QID, Ga6Client
from .safety import SecretGuard

log = logging.getLogger("ga6_save")


class SaveRefused(RuntimeError):
    pass


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


async def latest_save(cfg: Config) -> dict | None:
    """The save that currently counts, read the way the page reads its 'Recent saves' list."""
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "tds-agent"}) as http:
        r = await http.get(f"{cfg.ga6_base}/filter",
                           params={"quiz": cfg.ga6_quiz, "email": cfg.ga6_email, "history": 1, "limit": 3, "positives": 1},
                           headers={"Authorization": f"Bearer {cfg.ga6_quiz_sign}"})
    data = None
    if r.status_code == 200:
        try:
            data = r.json().get("data")
        except (ValueError, AttributeError):
            pass
    if not isinstance(data, list):
        raise SaveRefused(f"could not read your save history (HTTP {r.status_code}), so nothing was saved")
    return data[0] if data else None


def losses(previous: dict | None, outgoing: dict) -> list[str]:
    """What the outgoing Save would take away from the save that counts now."""
    if not previous:
        return []
    scores, answers = outgoing.get("scores") or {}, outgoing.get("answers") or {}
    out = [f"{q} would drop from {s} to {_num(scores.get(q))}"
           for q, s in (previous.get("scores") or {}).items() if _num(scores.get(q)) < _num(s) - 1e-9]
    out += [f"{q} answer would be emptied"
            for q, a in ((previous.get("result") or {}).get("answers") or {}).items()
            if str(a or "").strip() and not str(answers.get(q) or "").strip()]
    return out


async def check_and_save(cfg: Config, guard: SecretGuard, dry_run: bool = False) -> dict:
    from playwright.async_api import async_playwright

    client = Ga6Client(cfg)
    try:
        best = _num((await client.status()).get("score"))
    finally:
        await client.aclose()
    previous = await latest_save(cfg)
    base = urlparse(cfg.ga6_base)
    got: dict = {}

    async def on_save(route):
        try:
            body = route.request.post_data_json
            chart = _num((body.get("scores") or {}).get(CHART_QID))
            problems = losses(previous, body)
            if chart < best - 1e-9:
                problems.append(f"the page shows {chart} for the chart but your best score is {best}")
            got.update(problems=problems, plan={"chart": chart, "total": body.get("total"), "max": body.get("max")})
            if problems or dry_run:
                return await route.abort()
            resp = await route.fetch()
            got["status"] = resp.status
            got["receipt"] = await resp.json()
            await route.fulfill(response=resp)
        except Exception as e:
            got["error"] = f"{type(e).__name__}: {e}"
            await route.abort()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
        try:
            context = await browser.new_context(viewport={"width": 1400, "height": 900}, service_workers="block")
            page = await context.new_page()
            user = json.dumps({"email": cfg.ga6_email, "quizSign": cfg.ga6_quiz_sign})
            await page.add_init_script(f"if (location.origin === {json.dumps(f'{base.scheme}://{base.netloc}')}) "
                                       f"localStorage.setItem('user', {json.dumps(user)});")
            await page.route(lambda u: urlparse(u).path == "/submit", on_save)
            await page.goto(f"{cfg.ga6_base}/{cfg.ga6_quiz}", wait_until="domcontentloaded", timeout=60000)
            check = page.locator("button.check-action:visible").last
            save = page.locator("button.save-action:visible").last
            await save.wait_for(timeout=60000)
            try:
                await page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass
            await page.wait_for_timeout(2000)  # hidden answers are filled from the server after the page loads
            if not await save.is_enabled():
                raise SaveRefused("the Save button is disabled (exam closed, or the sign-in was not accepted)")
            if previous:
                try:
                    await page.locator('.load-answers[data-index="0"]').click(timeout=20000)
                except Exception:
                    raise SaveRefused("could not reload your latest save on the page, so nothing was saved") from None
            await check.click()
            await page.wait_for_function("() => ![...document.querySelectorAll('button.check-action')]"
                                         ".some(b => b.querySelector('.spinner-border'))", timeout=120000)
            await save.click()
            await page.wait_for_function("() => { const s = document.getElementById('submission-status'); "
                                         "return s && s.innerText.trim() && !s.querySelector('.spinner-border'); }",
                                         timeout=120000)
            message = (await page.inner_text("#submission-status")).strip()
        finally:
            await browser.close()

    if got.get("problems"):
        raise SaveRefused("not saved: " + "; ".join(got["problems"]))
    if got.get("error") or "plan" not in got:
        raise SaveRefused(guard.scrub(got.get("error") or f"the page did not send a Save: {message[:200]}"))
    if dry_run:
        return {"dry_run": True, **got["plan"]}
    receipt = got.get("receipt") or {}
    if got.get("status") != 200 or receipt.get("error") or "total" not in receipt:
        raise SaveRefused(f"the server did not confirm the Save (HTTP {got.get('status')}): "
                          f"{str(receipt.get('error') or '')[:200]}")
    chart = _num((receipt.get("scores") or {}).get(CHART_QID))
    if chart < best - 1e-9:
        raise SaveRefused(f"the server saved {chart} for the chart, not your best score {best}")
    return {"chart": chart, "total": receipt.get("total"), "max": receipt.get("max")}


class AutoSave:
    """Called by the GA6 watcher with the chart's best score: saves once each time that score goes up."""

    RETRY_S = 300
    MAX_TRIES = 5
    TIMEOUT_S = 420

    def __init__(self, cfg: Config, guard: SecretGuard):
        self.cfg, self.guard = cfg, guard
        self.state = cfg.data_dir / "ga6-saved.json"
        self._score, self._tries, self._next = 0.0, 0, 0.0

    def _saved(self) -> float:
        try:
            return _num(json.loads(self.state.read_text(encoding="utf-8")).get("chart"))
        except (OSError, ValueError, AttributeError):
            return 0.0

    def _record(self, score: float) -> None:
        self.state.write_text(json.dumps({"chart": score}), encoding="utf-8")

    async def _save(self, score: float) -> dict | None:
        previous = await latest_save(self.cfg)
        if previous and _num((previous.get("scores") or {}).get(CHART_QID)) >= score - 1e-9:
            return None  # saved by hand, or by an earlier run
        return await check_and_save(self.cfg, self.guard)

    async def tick(self, score: float) -> str | None:
        """Returns a note for the student, or None when there is nothing to say."""
        if score <= self._saved() + 1e-9:
            return None
        if score != self._score:
            self._score, self._tries, self._next = score, 0, 0.0
        if self._tries >= self.MAX_TRIES or time.time() < self._next:
            return None
        self._tries += 1
        self._next = time.time() + self.RETRY_S
        try:
            done = await asyncio.wait_for(self._save(score), self.TIMEOUT_S)
        except Exception as e:
            why = self.guard.scrub(f"{type(e).__name__}: {e}")[:300]
            log.warning("ga6 Check and Save failed (%d/%d): %s", self._tries, self.MAX_TRIES, why)
            if self._tries in (1, self.MAX_TRIES):
                return (f"⚠️ GA6 chart score {score} is NOT in your saved score yet. Open the GA6 page and press "
                        f"Check all and Save before the deadline. Reason: {why}")
            return None
        self._record(score)
        if done is None:
            return None
        return f"💾 GA6 Check and Save done: chart {done['chart']}, saved total {done['total']} / {done['max']}."


async def _main(dry_run: bool) -> None:
    from .config import load_config
    cfg = load_config(require_llm=False, require_tg=False)
    if not cfg.ga6_enabled:
        raise SystemExit("Set GA6_EMAIL and GA6_QUIZSIGN in .env first (see README).")
    guard = SecretGuard(cfg.secrets, cfg.workspace, cfg.private)
    try:
        res = await check_and_save(cfg, guard, dry_run=dry_run)
    except Exception as e:
        raise SystemExit(guard.scrub(f"[FAIL] {type(e).__name__}: {e}"))
    what = "would save (nothing was sent)" if dry_run else "saved"
    print(f"[ok] {what}: chart {res['chart']}, total {res['total']} / {res['max']}")


if __name__ == "__main__":
    asyncio.run(_main("--dry-run" in sys.argv[1:]))
