"""Google AI Studio (Gemini) as a fallback LLM, through its OpenAI-compatible endpoint.

Differences from AI Pipe that this module handles:
- Gemini 3+ attaches a thought signature to tool calls (tool_calls[i].extra_content.google.thought_signature)
  and rejects the next request with HTTP 400 if it is not sent back. The runner keeps `extra_content` on
  the assistant message; here, tool calls that never had one (made by AI Pipe before a mid-run switch) get
  Google's documented dummy value. If Gemini still refuses the history, the request is retried once with the
  tool history flattened to plain text.
- Gemini rejects object parameters without listed properties, so those are sent as JSON strings.
- The free tier allows only a few requests per minute: calls are spaced out (GOOGLE_RPM), and a 429 is retried
  after the delay Google asks for.
- The free tier also allows only ~20 requests per day per model. GOOGLE_MODEL may list several models; when
  one's daily quota is used up it is skipped until Google's reset time and the next one answers. When all
  are used up the error goes to the router, so the next fallback (if any) can take over.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time

import httpx
import openai
from openai import AsyncOpenAI

log = logging.getLogger("agent")
DUMMY_SIGNATURE = "skip_thought_signature_validator"
MAX_429_RETRIES = 5


def retry_delay(e: openai.APIStatusError, attempt: int) -> float:
    """Seconds to wait after a 429: Google's retryDelay or Retry-After, else a growing default."""
    text = e.response.text if e.response is not None else ""
    m = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', text)
    if m:
        return float(m.group(1))
    ra = e.response.headers.get("retry-after") if e.response is not None else None
    if ra and ra.replace(".", "", 1).isdigit():
        return float(ra)
    return 15.0 * (attempt + 1)


def reset_after(e: openai.APIStatusError) -> float:
    """Seconds until a used-up daily quota resets ("Please retry in 21h19m43.8s"), default a day."""
    m = re.search(r"retry in (?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", e.response.text if e.response is not None else "")
    if m and any(m.groups()):
        h, mi, s = (float(x or 0) for x in m.groups())
        return h * 3600 + mi * 60 + s
    return 86400.0


def daily_quota(e: openai.APIStatusError) -> bool:
    text = (e.response.text if e.response is not None else "").lower()
    return "perday" in text or "per day" in text or "requests_per_day" in text


def gemini_schemas(schemas: list[dict]) -> list[dict]:
    out = copy.deepcopy(schemas)
    for s in out:
        for name, prop in (s["function"].get("parameters", {}).get("properties") or {}).items():
            if prop.get("type") == "object" and not prop.get("properties"):
                prop.clear()
                prop.update(type="string", description=f"{name} as a JSON object string")
    return out


def prepare(messages: list[dict]) -> list[dict]:
    """OpenAI-style history -> what Gemini accepts (signatures on the first tool call of each step)."""
    out = []
    for m in messages:
        m = {k: v for k, v in m.items() if k != "claude_content"}
        if m.get("role") == "assistant" and m.get("tool_calls"):
            calls = [dict(tc) for tc in m["tool_calls"]]
            google = ((calls[0].get("extra_content") or {}).get("google") or {})
            if not google.get("thought_signature"):
                calls[0]["extra_content"] = {"google": {"thought_signature": DUMMY_SIGNATURE}}
            m["tool_calls"] = calls
        out.append(m)
    return out


def flatten(messages: list[dict]) -> list[dict]:
    """Last resort: tool calls and results as plain text, so no signatures are needed."""
    out = []
    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            calls = "\n".join(f"[called {tc['function']['name']}({tc['function']['arguments']})]" for tc in m["tool_calls"])
            out.append({"role": "assistant", "content": ((m.get("content") or "") + "\n" + calls).strip()})
        elif role == "tool":
            text = f"[result of {m.get('tool_call_id')}]\n{m.get('content')}"
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], str):
                out[-1]["content"] += "\n\n" + text
            else:
                out.append({"role": "user", "content": text})
        else:
            out.append({k: v for k, v in m.items() if k in ("role", "content")})
    return out


class GoogleChat:
    name = "google"

    def __init__(self, api_key: str, model: str, base_url: str, client: AsyncOpenAI | None = None,
                 rpm: int = 10, reasoning: str = "low"):
        self.models = [m.strip() for m in model.split(",") if m.strip()]
        self.model = self.models[0]  # the one that answered last, for reports
        self.exhausted: dict[str, float] = {}  # model -> time its daily quota resets
        self.rpm = max(1, rpm)
        self.reasoning = reasoning
        # Our own 429 handling below; the SDK still retries connection errors and 5xx.
        self.client = client or AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=2, timeout=180)
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def _create(self, messages: list[dict], tools: list[dict]):
        """Try the models in order, skipping those whose daily quota is used up."""
        last = None
        for model in self.models:
            if self.exhausted.get(model, 0) > time.time():
                continue
            try:
                resp = await self._create_one(model, messages, tools)
                self.model = model
                return resp
            except openai.RateLimitError as e:
                if not daily_quota(e):
                    raise
                last = e
                wait = reset_after(e)
                self.exhausted[model] = time.time() + wait
                log.warning("Gemini %s: daily quota used up (resets in %.1fh); trying the next model", model, wait / 3600)
        if last is not None:
            raise last
        soonest = min(self.exhausted.values()) - time.time()
        raise openai.RateLimitError(
            f"all Gemini models have used their daily quota (next reset in {soonest / 3600:.1f}h)",
            response=httpx.Response(429, request=httpx.Request("POST", "https://generativelanguage.googleapis.com/")),
            body=None)

    async def _create_one(self, model: str, messages: list[dict], tools: list[dict]):
        extra = {"reasoning_effort": self.reasoning} if self.reasoning else {}
        for attempt in range(MAX_429_RETRIES + 1):
            async with self._lock:  # shared by both lanes: one request every 60/rpm seconds
                wait = self._last + 60 / self.rpm - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last = time.monotonic()
            try:
                return await self.client.chat.completions.create(
                    model=model, messages=messages, tools=tools, tool_choice="auto", **extra)
            except openai.RateLimitError as e:
                if daily_quota(e) or attempt == MAX_429_RETRIES:
                    raise
                delay = min(retry_delay(e, attempt) + 1, 65)
                log.warning("Gemini %s rate limit (429); waiting %.0fs, retry %d of %d", model, delay, attempt + 1,
                            MAX_429_RETRIES)
                await asyncio.sleep(delay)

    async def complete(self, messages: list[dict], schemas: list[dict]):
        tools = gemini_schemas(schemas)
        try:
            resp = await self._create(prepare(messages), tools)
        except openai.BadRequestError as e:
            if "signature" not in str(e).lower():
                raise
            log.warning("Gemini refused the tool history (%s); retrying with it flattened", str(e)[:200])
            resp = await self._create(flatten(messages), tools)
        m = resp.choices[0].message
        for tc in m.tool_calls or []:  # Gemini sends JSON-string args for the converted object params
            if tc.function.name == "fetch_url" and tc.function.arguments:
                try:
                    a = json.loads(tc.function.arguments)
                    if isinstance(a.get("headers"), str):
                        a["headers"] = json.loads(a["headers"] or "{}")
                        tc.function.arguments = json.dumps(a)
                except ValueError:
                    pass
        return m, resp.usage
