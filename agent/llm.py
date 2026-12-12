"""Which LLM answers: AI Pipe (primary), then the fallbacks in order when it fails or its budget runs out:
Google AI Studio (Gemini, GOOGLE_API_KEY), then the Claude API (only if ANTHROPIC_API_KEY is set).

A run that falls back stays on its fallback until it ends, so one conversation never goes back to AI Pipe.
After a hard failure (expired token, budget used up, rate limit, outage) AI Pipe is skipped for a cooldown,
then tried again; the switch and the recovery are reported to Saved Messages.
"""
from __future__ import annotations

import logging
import time
from typing import Awaitable, Callable

import anthropic
import httpx
import openai
from openai import AsyncOpenAI

from .claude_fallback import ClaudeChat
from .config import Config
from .google_fallback import GoogleChat

log = logging.getLogger("agent")
COOLDOWN_S = 1800
FORCE_FILE = "force-fallback"  # in DATA_DIR: while it exists (max 30 min old) AI Pipe is skipped, for testing
FORCE_MAX_AGE_S = 1800


LABELS = {"aipipe": "AI Pipe", "google": "Google AI Studio", "claude": "the Claude API"}


def is_hard_failure(e: Exception) -> bool:
    """Failures that mean a provider is unusable for a while (vs. one bad request)."""
    if isinstance(e, (openai.AuthenticationError, openai.PermissionDeniedError, openai.RateLimitError,
                      openai.APIConnectionError, anthropic.AuthenticationError, anthropic.PermissionDeniedError,
                      anthropic.RateLimitError, anthropic.APIConnectionError)):
        return True
    return isinstance(e, (openai.APIStatusError, anthropic.APIStatusError)) and \
        (e.status_code == 402 or e.status_code >= 500)


def strip_extras(messages: list[dict]) -> list[dict]:
    """What AI Pipe (OpenAI) accepts: no Claude turns, no Gemini signatures."""
    out = []
    for m in messages:
        m = {k: v for k, v in m.items() if k != "claude_content"}
        if m.get("tool_calls"):
            m["tool_calls"] = [{k: v for k, v in tc.items() if k != "extra_content"} for tc in m["tool_calls"]]
        out.append(m)
    return out


async def aipipe_usage(cfg: Config) -> tuple[str, bool]:
    """(human-readable status, budget used up?)"""
    if "aipipe.org" not in cfg.llm_base_url:
        return "n/a", False
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get("https://aipipe.org/usage", headers={"Authorization": f"Bearer {cfg.llm_api_key}"})
        if r.status_code != 200:
            return f"PROBLEM: AI Pipe /usage returned HTTP {r.status_code} (token expired?)", r.status_code in (401, 403)
        j = r.json()
        cost, limit = float(j.get("cost", 0)), float(j.get("limit", 0) or 0)
        warn = " (LOW!)" if limit and cost > 0.85 * limit else ""
        return f"AI Pipe usage ${cost:.3f} of ${limit:.2f}{warn}", bool(limit and cost >= 0.98 * limit)
    except Exception as e:
        return f"PROBLEM: could not check AI Pipe usage: {e}", False


class LLMRouter:
    def __init__(self, cfg: Config, primary=None, claude: ClaudeChat | None = None, google: GoogleChat | None = None,
                 notify: Callable[[str], Awaitable[None]] | None = None):
        self.cfg = cfg
        self.primary = primary or AsyncOpenAI(base_url=cfg.llm_base_url, api_key=cfg.llm_api_key,
                                              max_retries=4, timeout=180)
        if google is None and cfg.google_enabled:
            google = GoogleChat(cfg.google_api_key, cfg.google_model, cfg.google_base_url,
                                rpm=cfg.google_rpm, reasoning=cfg.google_reasoning)
        if claude is None and cfg.claude_enabled:
            claude = ClaudeChat(cfg.anthropic_api_key, cfg.claude_model, cfg.claude_effort)
        self.google = google
        self.claude = claude
        self.notify = notify
        self.down_until = 0.0
        self.down_reason = ""
        self.on_fallback = ""  # name of the fallback in use, for reporting switches once

    @property
    def fallbacks(self) -> list[tuple[str, object]]:
        return [(n, p) for n, p in (("google", self.google), ("claude", self.claude)) if p is not None]

    def model_of(self, name: str) -> str:
        if name == "google" and self.google is not None:
            n = len(self.google.models)
            return self.google.model + (f" (+{n - 1} more on quota)" if n > 1 else "")
        return {"claude": self.cfg.claude_model}.get(name, self.cfg.llm_model)

    def mark_down(self, reason: str, seconds: int = COOLDOWN_S) -> None:
        self.down_until = time.time() + seconds
        self.down_reason = reason
        log.warning("AI Pipe marked unavailable for %ds: %s", seconds, reason)

    def forced(self) -> bool:
        """`touch DATA_DIR/force-fallback` skips AI Pipe; ignored once the file is over 30 minutes old."""
        try:
            return time.time() - (self.cfg.data_dir / FORCE_FILE).stat().st_mtime < FORCE_MAX_AGE_S
        except OSError:
            return False

    def primary_ok(self) -> bool:
        return time.time() >= self.down_until and not (self.fallbacks and self.forced())

    async def _say(self, text: str) -> None:
        if self.notify:
            try:
                await self.notify(text)
            except Exception:
                log.exception("notify failed")

    async def using_fallback(self, name: str, reason: str) -> None:
        if self.on_fallback != name:
            self.on_fallback = name
            bill = "your Google AI Studio key" if name == "google" else "your Claude API credits"
            await self._say(f"⚠️ TDS agent: {reason[:200]}. Using {LABELS[name]} ({self.model_of(name)}) as "
                            f"fallback; it uses {bill}.")

    async def primary_worked(self) -> None:
        if self.on_fallback:
            self.on_fallback = ""
            await self._say("✅ TDS agent: AI Pipe works again; back to it.")

    def session(self) -> "LLMSession":
        return LLMSession(self)


class LLMSession:
    """One run's LLM: once it has left AI Pipe it stays on the fallbacks until the run ends."""

    def __init__(self, router: LLMRouter):
        self.r = router
        self.idx = -1  # -1 = AI Pipe, otherwise an index into router.fallbacks
        self.provider = "aipipe"
        self.models: list[str] = []  # every model that answered in this run, in order

    def _used(self, model: str) -> None:
        if not self.models or self.models[-1] != model:
            self.models.append(model)

    def label(self) -> str:
        """Who answered this run, e.g. 'AI Pipe gpt-5.4-mini' or 'Google AI Studio gemini-3.6-flash'."""
        names = {"aipipe": "AI Pipe", "google": "Google AI Studio", "claude": "Claude API"}
        if not self.models:
            return names[self.provider]
        return " → ".join(dict.fromkeys(self.models))

    async def complete(self, messages: list[dict], schemas: list[dict]):
        r = self.r
        fallbacks = r.fallbacks
        if self.idx < 0:
            if r.primary_ok() or not fallbacks:
                try:
                    resp = await r.primary.chat.completions.create(
                        model=r.cfg.llm_model, messages=strip_extras(messages), tools=schemas, tool_choice="auto")
                    await r.primary_worked()
                    self._used(f"AI Pipe {r.cfg.llm_model}")
                    return resp.choices[0].message, resp.usage
                except openai.APIError as e:
                    if not fallbacks:
                        raise
                    reason = f"AI Pipe failed: {type(e).__name__}: {str(e)[:160]}"
                    if is_hard_failure(e):
                        r.mark_down(reason)
                    log.warning("%s; falling back for this run", reason)
            else:
                reason = ("AI Pipe skipped: fallback test (data/force-fallback)" if r.forced() else
                          f"AI Pipe is unavailable ({r.down_reason[:160] or 'cooling down'})")
            self.idx = 0
            await r.using_fallback(fallbacks[0][0], reason)
        while True:
            name, prov = fallbacks[self.idx]
            self.provider = name
            try:
                out = await prov.complete(messages, schemas)
                model = getattr(prov, "model", None) or r.model_of(name)
                self._used(f"{LABELS[name].removeprefix('the ')} {model}")
                return out
            except (openai.APIError, anthropic.APIError) as e:
                if self.idx + 1 >= len(fallbacks) or not is_hard_failure(e):
                    raise
                reason = f"{LABELS[name]} failed too: {type(e).__name__}: {str(e)[:160]}"
                log.warning("%s; trying the next fallback", reason)
                self.idx += 1
                await r.using_fallback(fallbacks[self.idx][0], reason)
