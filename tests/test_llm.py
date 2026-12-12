"""Offline tests: Google AI Studio / Claude fallbacks when AI Pipe fails, and GA6/Telegram separation.

    uv run python tests/test_llm.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

import anthropic
import httpx
import httpx2
import openai

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
tmp = Path(tempfile.mkdtemp())
os.environ.update(DATA_DIR=str(tmp / "data"), WORKSPACE_DIR=str(tmp / "ws"), LLM_API_KEY="sk-test-SECRET-123456",
                  TG_API_ID="1", TG_API_HASH="hash-SECRET-abcdef", REPORT_TO_SAVED_MESSAGES="true",
                  SANDBOX_USER="", SANDBOX_PYTHON="", ANTHROPIC_API_KEY="sk-ant-test-SECRET-7890",
                  GA6_EMAIL="99f0000001@ds.study.iitm.ac.in", GA6_QUIZSIGN="v2.1799999999.FAKEsig/abc+def==")

from agent.claude_fallback import ClaudeChat, to_messages_api  # noqa: E402
from agent.config import load_config  # noqa: E402
from agent.fake import FakeGateway  # noqa: E402
from agent.google_fallback import DUMMY_SIGNATURE, GoogleChat  # noqa: E402
from agent.llm import LLMRouter  # noqa: E402
from agent.runner import Runner  # noqa: E402
from agent.safety import SecretGuard  # noqa: E402
from agent.tools import schemas_for  # noqa: E402


def call(name, **args):
    return NS(id=f"call_{name}", function=NS(name=name, arguments=json.dumps(args)))


class FailingPrimary:
    """AI Pipe that has run out of budget."""

    def __init__(self):
        self.calls = 0
        self.chat = NS(completions=NS(create=self.create))

    async def create(self, **kw):
        self.calls += 1
        raise openai.RateLimitError("budget exceeded", response=httpx.Response(
            429, request=httpx.Request("POST", "https://aipipe.org/openai/v1/chat/completions")), body=None)


class ScriptedPrimary:
    def __init__(self, steps):
        self.steps = list(steps)
        self.chat = NS(completions=NS(create=self.create))

    async def create(self, **kw):
        return NS(usage=None, choices=[NS(message=NS(content="", tool_calls=self.steps.pop(0)))])


def claude_server(replies):
    """Mock Messages API: returns the scripted replies in order and records the requests."""
    seen = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        body = json.loads(req.content)
        seen.append({"body": body, "headers": dict(req.headers)})
        content, stop = replies.pop(0)
        return httpx2.Response(200, json={
            "id": f"msg_{len(seen)}", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 50, "output_tokens": 10, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0}})

    client = anthropic.AsyncAnthropic(api_key="sk-ant-test", max_retries=0,
                                      http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)))
    return client, seen


def test_conversion():
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_a", "type": "function", "function": {"name": "run_python", "arguments": '{"code": "1"}'}},
            {"id": "call_b", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "x"}'}}]},
        {"role": "tool", "tool_call_id": "call_a", "content": "exit=0"},
        {"role": "tool", "tool_call_id": "call_b", "content": "ERROR: missing"},
        {"role": "user", "content": [{"type": "text", "text": "Images:"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}]},
        {"role": "assistant", "content": "x", "claude_content": [{"type": "thinking", "thinking": "", "signature": "s"},
                                                                 {"type": "text", "text": "x"}]},
    ]
    system, conv = to_messages_api(msgs)
    assert system == [{"type": "text", "text": "SYS"}]
    assert [m["role"] for m in conv] == ["user", "assistant", "user", "assistant"], conv
    results = conv[2]["content"]
    assert [b["type"] for b in results] == ["tool_result", "tool_result", "text", "image"], results
    assert results[1].get("is_error") is True and "is_error" not in results[0]
    assert conv[3]["content"][0]["type"] == "thinking"  # Claude's own turn echoed unchanged
    assert to_messages_api(msgs) == (system, conv)  # deterministic -> append-only history
    print("ok  OpenAI -> Messages API conversion (parallel results merged, images, echoed turns)")


async def test_fallback_run():
    cfg = load_config()
    assert cfg.claude_enabled and cfg.claude_model == "claude-opus-5-5"
    client, seen = claude_server([
        ([{"type": "thinking", "thinking": "", "signature": "sig1"},
          {"type": "tool_use", "id": "toolu_1", "name": "run_python", "input": {"code": "print(6*7)"}}], "tool_use"),
        ([{"type": "tool_use", "id": "toolu_2", "name": "send_message", "input": {"chat": "bot", "text": "42"}}],
         "tool_use"),
        ([{"type": "tool_use", "id": "toolu_3", "name": "finish", "input": {"summary": "answered 42"}}], "tool_use"),
    ])
    notes = []

    async def notify(t):
        notes.append(t)

    primary = FailingPrimary()
    router = LLMRouter(cfg, primary=primary, claude=ClaudeChat("k", cfg.claude_model, cfg.claude_effort, client),
                       notify=notify)
    gw = FakeGateway(cfg.workspace, SecretGuard(cfg.secrets, cfg.workspace))
    trig = gw.add("bot", "What is 6*7? Reply with the number.")
    summary = await Runner(cfg, gw, router).run([trig])

    assert summary == "answered 42", summary
    assert [m.text for m in gw.msgs["bot"] if m.out] == ["42"]
    assert primary.calls == 1, "after a hard failure AI Pipe is skipped for the cooldown"
    assert not router.primary_ok() and len(notes) == 1 and "Claude API" in notes[0], notes
    first, second = seen[0]["body"], seen[1]["body"]
    assert first["model"] == "claude-opus-5-5" and first["output_config"] == {"effort": "high"}
    assert first["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in seen[0]["headers"]["anthropic-beta"]
    assert first["cache_control"] == {"type": "ephemeral"} and "thinking" not in first
    assert {t["name"] for t in first["tools"]} >= {"run_python", "send_message", "finish"}
    assert second["messages"][: len(first["messages"])] == first["messages"], "history must be append-only"
    echoed = second["messages"][len(first["messages"])]
    assert echoed["role"] == "assistant" and echoed["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig1"}
    res = second["messages"][-1]["content"][0]
    assert res["type"] == "tool_result" and res["tool_use_id"] == "toolu_1" and "42" in res["content"]
    log = json.loads((cfg.data_dir / "logs" / "runs.jsonl").read_text().splitlines()[-1])
    assert log["llm"] == "claude"
    print("ok  AI Pipe 429 -> Claude fallback; thinking echoed; history append-only; user notified once")

    # next run: AI Pipe still cooling down, Claude straight away, no second notice
    client2, seen2 = claude_server([([{"type": "tool_use", "id": "toolu_9", "name": "finish",
                                       "input": {"summary": "nothing to do"}}], "tool_use")])
    router.claude = ClaudeChat("k", cfg.claude_model, cfg.claude_effort, client2)
    await Runner(cfg, gw, router).run([gw.add("bot", "FYI: notice")])
    assert primary.calls == 1 and len(seen2) == 1 and len(notes) == 1
    # cooldown over and AI Pipe healthy again -> back to it, with a notice
    router.down_until = 0
    router.primary = ScriptedPrimary([[call("finish", summary="ok")]])
    await Runner(cfg, gw, router).run([gw.add("bot", "FYI 2")])
    assert len(notes) == 2 and "AI Pipe works again" in notes[1], notes
    print("ok  cooldown skips AI Pipe; recovery switches back and says so")


async def test_no_fallback_configured():
    cfg = load_config()
    router = LLMRouter(cfg, primary=FailingPrimary(), claude=None)
    router.claude = None
    gw = FakeGateway(cfg.workspace, SecretGuard(cfg.secrets, cfg.workspace))
    try:
        await Runner(cfg, gw, router).run([gw.add("bot", "x")])
        raise AssertionError("should raise without a fallback")
    except openai.RateLimitError:
        pass
    print("ok  without ANTHROPIC_API_KEY the AI Pipe error surfaces (and is alerted by the service)")


def test_separation():
    cfg = load_config()
    tg = {s["function"]["name"] for s in schemas_for(cfg, ga6=False)}
    ga = {s["function"]["name"] for s in schemas_for(cfg, ga6=True)}
    assert "send_message" in tg and "ga6_open_chart" not in tg
    assert "ga6_open_chart" in ga and not ga & {"send_message", "get_messages", "click_button", "wait_for_messages"}
    print("ok  GA6 runs have no Telegram tools; Telegram runs have no GA6 tools")


def gemini_server(replies):
    """Mock Gemini OpenAI-compatible endpoint. A reply is (tool_calls, signature) or ("400", message)."""
    seen = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        r = replies.pop(0)
        if r[0] == "400":
            return httpx.Response(400, json={"error": {"code": 400, "message": r[1], "status": "INVALID_ARGUMENT"}})
        if r[0] == "429":
            return httpx.Response(429, json=[{"error": {"code": 429, "message": r[1], "status": "RESOURCE_EXHAUSTED",
                                                        "details": r[2]}}])
        calls, sig = r
        tcs = []
        for i, (name, args) in enumerate(calls):
            tc = {"id": f"function-call-{len(seen)}-{i}", "type": "function",
                  "function": {"name": name, "arguments": json.dumps(args)}}
            if i == 0 and sig:
                tc["extra_content"] = {"google": {"thought_signature": sig}}
            tcs.append(tc)
        return httpx.Response(200, json={
            "id": f"g{len(seen)}", "object": "chat.completion", "created": 1, "model": "gemini-3.8-flash",
            "choices": [{"index": 0, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None, "tool_calls": tcs}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 8, "total_tokens": 48}})

    client = openai.AsyncOpenAI(api_key="g-test", base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                                max_retries=0, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    return client, seen


class PrimaryThenFail:
    """AI Pipe that answers the first steps, then runs out of budget mid-run."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.chat = NS(completions=NS(create=self.create))
        self.sent = []

    async def create(self, **kw):
        self.sent.append(kw["messages"])
        if self.steps:
            return NS(usage=None, choices=[NS(message=NS(content="", tool_calls=self.steps.pop(0)))])
        raise openai.RateLimitError("budget exceeded", response=httpx.Response(
            429, request=httpx.Request("POST", "https://aipipe.org/openai/v1/chat/completions")), body=None)


async def test_google_fallback_mid_run():
    cfg = load_config()
    gclient, seen = gemini_server([
        ([("send_message", {"chat": "bot", "text": "42"})], "sigG1"),
        ([("finish", {"summary": "answered 42 via gemini"})], "sigG2"),
    ])
    notes = []

    async def notify(t):
        notes.append(t)

    primary = PrimaryThenFail([[call("run_python", code="print(6*7)")]])
    router = LLMRouter(cfg, primary=primary, google=GoogleChat("g", "gemini-3.8-flash", "", gclient, rpm=6000), notify=notify)
    router.claude = None
    gw = FakeGateway(cfg.workspace, SecretGuard(cfg.secrets, cfg.workspace))
    summary = await Runner(cfg, gw, router).run([gw.add("bot", "What is 6*7? Reply with the number.")])

    assert summary == "answered 42 via gemini", summary
    assert [m.text for m in gw.msgs["bot"] if m.out] == ["42"]
    first, second = seen
    asst = [m for m in first["messages"] if m["role"] == "assistant"]
    assert asst[0]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": DUMMY_SIGNATURE}}, asst
    echoed = [m for m in second["messages"] if m["role"] == "assistant"][-1]
    assert echoed["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sigG1"}}, echoed
    fetch = next(t for t in first["tools"] if t["function"]["name"] == "fetch_url")
    assert fetch["function"]["parameters"]["properties"]["headers"]["type"] == "string"
    assert first["model"] == "gemini-3.8-flash" and first["reasoning_effort"] == "low"
    assert len(notes) == 1 and "Google AI Studio" in notes[0] and "gemini-3.8-flash" in notes[0], notes
    assert all("extra_content" not in json.dumps(m) for m in primary.sent[0]), "AI Pipe must not get Gemini fields"
    log = json.loads((cfg.data_dir / "logs" / "runs.jsonl").read_text().splitlines()[-1])
    assert log["llm"] == "google"
    assert log["models"] == ["AI Pipe gpt-5.4-mini", "Google AI Studio gemini-3.8-flash"], log["models"]
    report = gw.reports[-1]
    assert report.startswith("🤖 Telegram task run") and \
        "Model: AI Pipe gpt-5.4-mini → Google AI Studio gemini-3.8-flash" in report, report
    print("ok  AI Pipe 429 mid-run -> Google AI Studio; dummy + real thought signatures; schema fixed")


async def test_google_signature_refused_then_flattened():
    gclient, seen = gemini_server([
        ("400", "Function call is missing a thought_signature in functionCall parts."),
        ([("finish", {"summary": "ok"})], "s"),
    ])
    g = GoogleChat("g", "gemini-3.8-flash", "", gclient, rpm=6000)
    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "task"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "run_python", "arguments": '{"code":"1"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "exit=0\n1"}]
    m, _ = await g.complete(msgs, schemas_for(load_config()))
    assert m.tool_calls[0].function.name == "finish"
    retry = seen[1]["messages"]
    assert not any(x.get("tool_calls") or x["role"] == "tool" for x in retry), retry
    assert "[called run_python" in json.dumps(retry) and "exit=0" in json.dumps(retry)
    print("ok  Gemini refusing the tool history -> retried once with it flattened to text")


async def test_google_rate_limit_waits():
    import agent.google_fallback as gf
    slept = []
    real_sleep = gf.asyncio.sleep

    async def fake_sleep(s):
        slept.append(s)
        await real_sleep(0)

    gf.asyncio.sleep = fake_sleep
    try:
        per_minute = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
            {"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "21s"}]
        gclient, seen = gemini_server([("429", "Quota exceeded", per_minute), ("429", "Quota exceeded", []),
                                       ([("finish", {"summary": "ok"})], "s")])
        g = GoogleChat("g", "gemini-3.8-flash", "", gclient, rpm=6000)
        m, _ = await g.complete([{"role": "user", "content": "x"}], [])
        assert m.tool_calls[0].function.name == "finish" and len(seen) == 3
        waits = [x for x in slept if x >= 1]  # ignore the tiny pacing waits at rpm=6000
        assert waits == [22, 31], slept  # Google's retryDelay (+1s), then the default for retry 2

        per_day = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
            {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]
        gclient, seen = gemini_server([("429", "Quota exceeded", per_day)])
        try:
            await GoogleChat("g", "m", "", gclient, rpm=6000).complete([{"role": "user", "content": "x"}], [])
            raise AssertionError("daily quota must not be retried")
        except openai.RateLimitError:
            assert len(seen) == 1
        slept.clear()
        gclient, _ = gemini_server([([("finish", {"summary": "a"})], "s"), ([("finish", {"summary": "b"})], "s")])
        paced = GoogleChat("g", "m", "", gclient, rpm=12)
        await paced.complete([{"role": "user", "content": "x"}], [])
        await paced.complete([{"role": "user", "content": "x"}], [])
        assert slept and 4 < slept[-1] <= 5, slept  # 60/12 = 5s between calls
    finally:
        gf.asyncio.sleep = real_sleep
    print("ok  Gemini 429: waits retryDelay and retries; daily quota fails over; calls paced by GOOGLE_RPM")


async def test_google_model_rotation():
    per_day = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
        {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]
    msg = "Quota exceeded ... limit: 20, model: m1 ... per day ... Please retry in 2h30m10.5s."
    gclient, seen = gemini_server([("429", msg, per_day), ([("finish", {"summary": "a"})], "s"),
                                   ([("finish", {"summary": "b"})], "s"),
                                   ("429", "Please retry in 5m0s. per day", per_day)])
    g = GoogleChat("g", "m1, m2", "", gclient, rpm=6000)
    await g.complete([{"role": "user", "content": "x"}], [])
    assert [b["model"] for b in seen] == ["m1", "m2"] and g.model == "m2"
    assert 2.4 * 3600 < g.exhausted["m1"] - __import__("time").time() <= 2.51 * 3600, g.exhausted
    await g.complete([{"role": "user", "content": "x"}], [])
    assert seen[-1]["model"] == "m2", "an exhausted model is skipped until its reset"
    try:
        await g.complete([{"role": "user", "content": "x"}], [])
        raise AssertionError("all models used up must raise")
    except openai.RateLimitError:
        pass
    try:
        await g.complete([{"role": "user", "content": "x"}], [])
        raise AssertionError("still used up")
    except openai.RateLimitError as e:
        assert "all Gemini models" in str(e) and len(seen) == 4, (str(e), len(seen))
    print("ok  Gemini daily quota: next model answers; used-up models skipped until reset; then fail over")


async def test_force_fallback_file():
    import os as _os
    cfg = load_config()
    gclient, seen = gemini_server([([("finish", {"summary": "via gemini"})], "s")])
    notes = []

    async def notify(t):
        notes.append(t)

    primary = ScriptedPrimary([[call("finish", summary="via aipipe")]])
    router = LLMRouter(cfg, primary=primary, google=GoogleChat("g", "m", "", gclient, rpm=6000), notify=notify)
    router.claude = None
    gw = FakeGateway(cfg.workspace, SecretGuard(cfg.secrets, cfg.workspace))
    flag = cfg.data_dir / "force-fallback"
    flag.touch()
    try:
        assert await Runner(cfg, gw, router).run([gw.add("bot", "a")]) == "via gemini"
        assert len(seen) == 1 and "fallback test" in notes[0], notes
        old = flag.stat().st_mtime - 3600
        _os.utime(flag, (old, old))  # over 30 minutes old: ignored
        assert await Runner(cfg, gw, router).run([gw.add("bot", "b")]) == "via aipipe"
        assert "AI Pipe works again" in notes[-1]
    finally:
        flag.unlink(missing_ok=True)
    print("ok  data/force-fallback skips AI Pipe; ignored after 30 minutes")


async def test_google_then_claude():
    cfg = load_config()
    gclient, _ = gemini_server([])  # never reached: raise 429 instead

    class Busy(GoogleChat):
        async def complete(self, messages, schemas):
            raise openai.RateLimitError("quota", response=httpx.Response(429, request=httpx.Request(
                "POST", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")), body=None)

    client, seen = claude_server([([{"type": "tool_use", "id": "toolu_1", "name": "finish",
                                     "input": {"summary": "claude did it"}}], "tool_use")])
    notes = []

    async def notify(t):
        notes.append(t)

    router = LLMRouter(cfg, primary=FailingPrimary(), google=Busy("g", "m", "", gclient),
                       claude=ClaudeChat("k", cfg.claude_model, cfg.claude_effort, client), notify=notify)
    gw = FakeGateway(cfg.workspace, SecretGuard(cfg.secrets, cfg.workspace))
    assert await Runner(cfg, gw, router).run([gw.add("bot", "x")]) == "claude did it"
    assert len(seen) == 1 and "Google AI Studio" in notes[0] and "Claude API" in notes[1], notes
    print("ok  Google out of quota too -> Claude (when its key is set)")


async def main():
    test_conversion()
    test_separation()
    await test_fallback_run()
    await test_no_fallback_configured()
    await test_google_fallback_mid_run()
    await test_google_signature_refused_then_flattened()
    await test_google_rate_limit_waits()
    await test_google_model_rotation()
    await test_force_fallback_file()
    await test_google_then_claude()
    print("ALL LLM TESTS PASSED")


asyncio.run(main())
