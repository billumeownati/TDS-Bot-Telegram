"""Check the LLM + tools end to end against a simulated bot. Uses your real LLM key, no Telegram.

    python -m agent.selftest            # AI Pipe (falls back to Google AI Studio if AI Pipe fails)
    python -m agent.selftest --google   # force the Google AI Studio fallback, to check its key
    python -m agent.selftest --claude   # force the Claude fallback (only if ANTHROPIC_API_KEY is set)
"""
import asyncio
import hashlib
import logging
import re
import sys

from .config import load_config
from .fake import FakeGateway
from .runner import Runner
from .safety import SecretGuard

N = 1234
SUM_SQ = N * (N + 1) * (2 * N + 1) // 6
CSV = "name,score\n" + "\n".join(f"s{i},{(i * 37) % 101}" for i in range(1, 51)) + "\n"
MEAN = round(sum((i * 37) % 101 for i in range(1, 51)) / 50, 2)
LINE = "Practice task Zq7Pk2LmX9wB4tRs"
BLOB = hashlib.sha1(f"blob {len(LINE)}\0{LINE}".encode()).hexdigest()  # git hash-object


def judge_sum(chat, text):
    if chat != "bot":
        return None
    t = text.strip()
    if re.fullmatch(rf"ANSWER:\s*{SUM_SQ}", t):
        return "✅ Correct!"
    if str(SUM_SQ) in t:
        return "❌ Wrong format. Reply exactly as: ANSWER: <number>"
    return "❌ Incorrect."


def judge_mean(chat, text):
    if chat != "bot":
        return None
    return "✅ Correct!" if text.strip() in (f"{MEAN:.2f}", str(MEAN)) else "❌ Incorrect."


def judge_agent_test(chat, text):
    if chat != "bot":
        return None
    if text.strip() == f"/test_agent {BLOB}":
        return "Correct. Your agent can receive a task and send a correct answer. No marks."
    return "Incorrect. Send the Git blob hash with /test_agent HASH. Try again."


async def scenario(cfg, name, setup, judge) -> bool:
    guard = SecretGuard(cfg.secrets, cfg.workspace)
    gw = FakeGateway(cfg.workspace, guard, judge)
    trig = setup(gw)
    print(f"\n=== {name} ===")
    runner = Runner(cfg, gw)
    if "--google" in sys.argv:
        runner.router.claude = None
        runner.router.mark_down("selftest --google")
    elif "--claude" in sys.argv:
        runner.router.google = None
        runner.router.mark_down("selftest --claude")
    summary = await runner.run([trig])
    for m in gw.msgs["bot"]:
        print("  ", "ME " if m.out else "BOT", m.text[:150].replace("\n", " "))
    ok = gw.msgs["bot"][-1].text.startswith(("✅", "Correct"))
    print(f"  summary: {summary}\n  RESULT: {'PASS' if ok else 'FAIL'}")
    return ok


async def amain():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = load_config(require_tg=False)
    if "--google" in sys.argv:
        if not cfg.google_enabled:
            raise SystemExit("Set GOOGLE_API_KEY in .env first.")
        print(f"Forcing the Google AI Studio fallback (models in order: {cfg.google_model}).")
    elif "--claude" in sys.argv:
        if not cfg.claude_enabled:
            raise SystemExit("Set ANTHROPIC_API_KEY in .env first.")
        print(f"Forcing the Claude fallback ({cfg.claude_model}); this spends API credits.")
    r1 = await scenario(cfg, "compute + retry after a format complaint",
                        lambda gw: gw.add("bot", f"Task 0 (practice): what is the sum of the squares of the "
                                                 f"integers 1..{N}? Reply with the number."), judge_sum)
    r2 = await scenario(cfg, "attachment",
                        lambda gw: gw.add("bot", "Task: what is the mean of the 'score' column in the attached "
                                                 "file, rounded to 2 decimals? Reply with just the number.",
                                          file=("scores.csv", CSV.encode())), judge_mean)
    r3 = await scenario(cfg, "0-mark agent test (like /test_agent)",
                        lambda gw: gw.add("bot", f"Agent test (0 marks). Write this exact line to a file without a "
                                                 f"newline:\n\n{LINE}\n\nRun git hash-object on the file. Send "
                                                 f"/test_agent HASH within 10 minutes. Replace HASH with the result."),
                        judge_agent_test)
    ok = r1 and r2 and r3
    print(f"\nOverall: {'ALL PASS' if ok else 'SOME FAILED'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(amain())
