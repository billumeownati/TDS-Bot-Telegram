"""Claude API (Anthropic SDK) as the fallback LLM when AI Pipe fails.

The agent loop keeps its conversation in OpenAI chat format, because AI Pipe is primary. This module
converts that conversation to the Messages API on every call and returns replies in the same shape the
loop reads (.content, .tool_calls[].function.name/.arguments). Claude's own reply blocks (thinking,
tool_use, fallback) are kept on the message as `claude_content` and sent back unchanged on later calls,
so the history stays append-only.
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace as NS

import anthropic

log = logging.getLogger("agent")

MAX_IMAGE_B64 = 5_000_000  # the API's per-image limit is 5 MB


def _image_block(url: str) -> dict:
    if url.startswith("data:") and ";base64," in url:
        head, data = url.split(";base64,", 1)
        if len(data) > MAX_IMAGE_B64:
            return {"type": "text", "text": "(image too large to show; look at it with run_python instead)"}
        return {"type": "image", "source": {"type": "base64", "media_type": head[5:] or "image/png", "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _user_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content or "(empty)"}]
    out = []
    for part in content:
        if part.get("type") == "text":
            out.append({"type": "text", "text": part.get("text") or "(empty)"})
        elif part.get("type") == "image_url":
            out.append(_image_block(part["image_url"]["url"]))
    return out or [{"type": "text", "text": "(empty)"}]


def _assistant_blocks(m: dict) -> list[dict]:
    if m.get("claude_content"):
        return m["claude_content"]  # Claude's own turn: echo it exactly
    out = [{"type": "text", "text": m["content"]}] if m.get("content") else []
    for tc in m.get("tool_calls") or []:
        try:
            args = json.loads(tc["function"]["arguments"] or "{}")
        except json.JSONDecodeError:
            args = {}
        out.append({"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"], "input": args})
    return out or [{"type": "text", "text": "(no reply)"}]


def to_messages_api(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """OpenAI chat messages -> (system blocks, Messages API messages). Deterministic, so earlier turns
    convert identically on every call."""
    system, conv = [], []
    for m in messages:
        role = m["role"]
        if role == "system":
            system.append({"type": "text", "text": m["content"]})
            continue
        if role == "assistant":
            blocks, api_role = _assistant_blocks(m), "assistant"
        elif role == "tool":
            text = m.get("content") or "(empty)"
            blocks = [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": text,
                       **({"is_error": True} if text.startswith("ERROR") else {})}]
            api_role = "user"
        else:
            blocks, api_role = _user_blocks(m["content"]), "user"
        if conv and conv[-1]["role"] == api_role and api_role == "user":
            conv[-1]["content"].extend(blocks)  # tool results + following images in one user turn
        else:
            conv.append({"role": api_role, "content": list(blocks)})
    return system, conv


def to_tools(schemas: list[dict]) -> list[dict]:
    return [{"name": s["function"]["name"], "description": s["function"]["description"],
             "input_schema": s["function"]["parameters"]} for s in schemas]


class ClaudeChat:
    def __init__(self, api_key: str, model: str, effort: str, client: anthropic.AsyncAnthropic | None = None):
        self.model = model
        self.effort = effort
        self.client = client or anthropic.AsyncAnthropic(api_key=api_key, max_retries=3, timeout=300)

    async def complete(self, messages: list[dict], schemas: list[dict]):
        """Returns (message like OpenAI's, usage like OpenAI's)."""
        system, conv = to_messages_api(messages)
        resp = await self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=conv,
            tools=to_tools(schemas),
            output_config={"effort": self.effort},
            cache_control={"type": "ephemeral"},  # caches the growing conversation prefix between steps
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # if this model declines, the API retries on a suitable fallback model
        )
        content = resp.to_dict()["content"]
        text = "".join(b.text for b in resp.content if b.type == "text")
        calls = [NS(id=b.id, function=NS(name=b.name, arguments=json.dumps(b.input)))
                 for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason == "refusal":
            log.warning("claude refused: %s", getattr(resp.stop_details, "category", None))
            text, calls = text or "(the model declined this request)", []
            content = [b for b in content if b.get("type") == "text"] or [{"type": "text", "text": text}]
        elif resp.stop_reason == "max_tokens" and calls:
            # a cut-off tool call cannot run; drop it so no tool_use is left without a result
            calls = []
            content = [b for b in content if b.get("type") != "tool_use"] or [{"type": "text", "text": "(cut off)"}]
        u = resp.usage
        prompt = (u.input_tokens or 0) + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0)
        msg = NS(content=text, tool_calls=calls or None, claude_content=content)
        return msg, NS(prompt_tokens=prompt, completion_tokens=u.output_tokens or 0,
                       cache_read=u.cache_read_input_tokens or 0, model=resp.model)
