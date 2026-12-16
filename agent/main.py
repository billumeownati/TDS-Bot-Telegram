"""Long-running service: listens to the bot and the P2 group, runs the agent on new messages."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession

from .config import Config, load_config
from .ga6 import Ga6AuthError, Ga6Client
from .ga6_save import AutoSave
from .gateway import IST, Msg, TelethonGateway
from .llm import LLMRouter, aipipe_usage
from .runner import Runner
from .safety import SecretGuard

log = logging.getLogger("agent")


class Lane:
    """One assignment's run queue. Telegram and GA6 each get a lane, so they run side by side."""

    def __init__(self, name: str, runner: Runner, timeout_s: int, max_steps: int | None = None):
        self.name, self.runner, self.timeout_s, self.max_steps = name, runner, timeout_s, max_steps
        self.pending: list[Msg] = []
        self.wake = asyncio.Event()
        self.busy = False
        self.last_run_end = 0.0

    def push(self, msg: Msg) -> None:
        self.pending.append(msg)
        self.wake.set()
DEBOUNCE_S = 3
GA6_MAX_TRIGGERS = 4       # runs per open chart window
GA6_RETRIGGER_S = 240      # wait this long after a run before starting another for the same window
GA6_RUN_TIMEOUT_S = 2700
GA6_MAX_STEPS = 90


def setup_logging(cfg: Config) -> None:
    (cfg.data_dir / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = RotatingFileHandler(cfg.data_dir / "logs" / "agent.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    sh = logging.StreamHandler(sys.stdout)
    for h in (fh, sh):
        h.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[fh, sh])
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def make_client(cfg: Config) -> TelegramClient:
    return TelegramClient(str(cfg.session_path), cfg.api_id, cfg.api_hash, flood_sleep_threshold=120,
                          connection_retries=None, retry_delay=5, auto_reconnect=True)


async def resolve_group(client: TelegramClient, spec: str):
    target_id = int(spec) if spec.lstrip("-").isdigit() else None
    if spec.startswith("@"):
        return await client.get_entity(spec)
    async for d in client.iter_dialogs():
        if (target_id is not None and d.id == target_id) or (target_id is None and d.name == spec):
            return d.entity
    raise SystemExit(f"P2 group {spec!r} not found among your chats. Run: python -m agent.list_chats")


async def amain() -> None:
    cfg = load_config()
    setup_logging(cfg)
    if hasattr(os, "umask"):
        os.umask(0o002)  # sandbox user (same group) can read files we download

    client = make_client(cfg)
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Telegram is not logged in. Run: python -m agent.login")
    me = await client.get_me()
    bot = await client.get_entity(cfg.bot_username)
    chats = {"bot": bot}
    if cfg.group:
        chats["group"] = await resolve_group(client, cfg.group)
    labels = {utils.get_peer_id(e): name for name, e in chats.items()}

    guard = SecretGuard(cfg.secrets, cfg.workspace, cfg.private)
    guard.add_auth_key(client.session.auth_key.key if client.session.auth_key else None,
                       StringSession.save(client.session))
    gw = TelethonGateway(client, chats, guard, cfg.workspace)
    llm = LLMRouter(cfg, notify=gw.report)
    tg = Lane("telegram", Runner(cfg, gw, llm), cfg.run_timeout_s)
    ga6 = Lane("ga6", Runner(cfg, gw, llm), max(cfg.run_timeout_s, GA6_RUN_TIMEOUT_S), GA6_MAX_STEPS)
    runner = tg.runner
    last_alert = [0.0]

    async def alert(text: str) -> None:
        if time.time() - last_alert[0] > 1800:
            last_alert[0] = time.time()
            try:
                await gw.report("⚠️ TDS agent: " + text)
            except Exception:
                log.exception("alert failed")

    def should_trigger(chat: str, m, edited: bool) -> bool:
        from_bot = m.sender_id == bot.id
        if edited:
            return from_bot
        if chat == "bot":
            return True
        return cfg.group_trigger == "all" or from_bot or (cfg.group_trigger == "mentions" and bool(m.mentioned))

    async def handle(ev, edited: bool) -> None:
        chat = labels.get(ev.chat_id)
        if chat is None or ev.message.out or not should_trigger(chat, ev.message, edited):
            return
        await ev.message.get_sender()
        msg = gw._to_msg(chat, ev.message)
        log.info("trigger %s #%s%s: %s", chat, msg.id, " (edited)" if edited else "", msg.text[:120])
        tg.push(msg)

    @client.on(events.NewMessage(chats=list(chats.values()), incoming=True))
    async def on_new(ev):
        await handle(ev, False)

    @client.on(events.MessageEdited(chats=list(chats.values()), incoming=True))
    async def on_edit(ev):
        await handle(ev, True)

    async def worker(lane: Lane) -> None:
        while True:
            await lane.wake.wait()
            await asyncio.sleep(DEBOUNCE_S)
            lane.wake.clear()
            batch = [m for m in lane.pending if m.key not in lane.runner.seen]
            lane.pending.clear()
            if not batch:
                continue
            lane.busy = True
            try:
                await asyncio.wait_for(lane.runner.run(batch, lane.max_steps), lane.timeout_s)
            except asyncio.TimeoutError:
                log.error("%s run timed out", lane.name)
                await alert(f"a {lane.name} run hit the {lane.timeout_s}s time limit.")
            except Exception as e:
                log.exception("%s run failed", lane.name)
                await alert(f"a {lane.name} run failed: {type(e).__name__}: {str(e)[:300]}")
            finally:
                lane.busy = False
                lane.last_run_end = time.time()

    async def check_budget() -> str:
        text, exhausted = await aipipe_usage(cfg)
        if exhausted and llm.fallbacks:
            llm.mark_down(text, seconds=3700)  # until the next hourly check
        return text

    async def health() -> None:
        while True:
            await asyncio.sleep(3600)
            b = await check_budget()
            log.info("health: %s", b)
            if (b.startswith("PROBLEM") or "LOW" in b) and not llm.fallbacks:
                await alert(b + " No fallback is set (GOOGLE_API_KEY).")

    async def ga6_watch() -> None:
        """Check GA6 like the exam page does; start a run when a chart opens and is not yet full marks."""
        client = Ga6Client(cfg)
        saver = AutoSave(cfg, guard)
        window, n, last_trig, fails = None, 0, 0.0, 0
        while True:
            try:
                st = await client.status()
                fails = 0
            except Ga6AuthError as e:
                log.error("ga6: %s", e)
                await alert(f"{e} Paste a fresh GA6_QUIZSIGN into .env and restart.")
                await asyncio.sleep(600)
                continue
            except Exception as e:
                fails += 1
                log.warning("ga6 status failed (%d): %s", fails, e)
                if fails == 20:
                    await alert(f"GA6 status checks keep failing: {type(e).__name__}: {str(e)[:200]}")
                await asyncio.sleep(cfg.ga6_poll_s)
                continue
            if st.get("active"):
                deadline, score = st.get("deadline"), float(st.get("score") or 0)
                if deadline != window:
                    window, n = deadline, 0
                    log.info("ga6: chart OPEN, deadline %s, best score %s", deadline, score)
                    try:
                        await gw.report(f"🟠 GA6 chart is open (deadline {deadline}). Best score {score}. Working on it.")
                    except Exception:
                        log.exception("report failed")
                queued = bool(ga6.pending)
                quiet = time.time() - max(last_trig, ga6.last_run_end) > GA6_RETRIGGER_S
                retry_ok = not ga6.busy and quiet  # earlier run ended without full marks
                if score < 1 and n < GA6_MAX_TRIGGERS and not queued and (n == 0 or retry_ok):
                    n += 1
                    last_trig = time.time()
                    try:
                        dl = datetime.fromisoformat(str(deadline).replace("Z", "+00:00")).astimezone(IST)
                        dl_txt = f"{dl:%Y-%m-%d %H:%M:%S} IST ({(dl - datetime.now(IST)).total_seconds() / 60:.0f} min left)"
                    except Exception:
                        dl_txt = str(deadline)
                    hist = "; ".join(f"{h.get('type')} (mean accuracy {h.get('accuracy')}%)" for h in st.get("history") or [])
                    ga6.push(Msg(chat="ga6", id=int(time.time()), date=datetime.now(timezone.utc),
                                       sender="GA6 exam page", out=False,
                                       text=f"The GA6 chart question is OPEN. Deadline {dl_txt}. Best score so far: "
                                            f"{score}. Attempt {n} of {GA6_MAX_TRIGGERS}."
                                            + (f" Earlier charts: {hist}." if hist else "")))
                    log.info("ga6: starting run %d for window %s", n, window)
            elif window is not None:
                log.info("ga6: chart window %s closed", window)
                window = None
            # A chart submit alone is not the official score: press Check all and Save on the exam page.
            note = await saver.tick(float(st.get("score") or 0))
            if note:
                log.info("ga6: %s", note)
                try:
                    await gw.report(note)
                except Exception:
                    log.exception("report failed")
            await asyncio.sleep(cfg.ga6_poll_s)

    # Catch up: a recent unanswered bot message (e.g. we restarted mid-task).
    # Only messages newer than the last one a run handled (saved in data/state.json).
    recent = await gw.history("bot", 5)
    handled = runner.handled_bot_id()
    if handled < 0 and recent:  # first start with this version: treat everything so far as handled
        runner.seen.update(m.key for m in recent)
        runner._save_handled()
    elif recent and not recent[-1].out and recent[-1].id > handled \
            and recent[-1].date > datetime.now(timezone.utc) - timedelta(minutes=45):
        log.info("catching up on bot message #%s", recent[-1].id)
        tg.push(recent[-1])

    budget = await check_budget()
    fb = [f"{n} {llm.model_of(n)}" for n, _ in llm.fallbacks]
    budget += f"; fallback: {', then '.join(fb)}" if fb else "; NO fallback (set GOOGLE_API_KEY)"
    ga6_txt = "GA6 watch off"
    if cfg.ga6_enabled:
        try:
            c = Ga6Client(cfg)
            st = await c.status()
            await c.aclose()
            ga6_txt = f"GA6 watch on (chart open: {st.get('active')}, best score {st.get('score')})"
        except Exception as e:
            ga6_txt = f"GA6 PROBLEM: {type(e).__name__}: {str(e)[:150]}"
    if cfg.ga6_enabled and not cfg.github_enabled:
        ga6_txt += "; GitHub NOT set, cannot publish"
    who = me.username or me.first_name
    log.info("online as %s; watching %s; %s", who, ", ".join(f"{k}={utils.get_display_name(v)}" for k, v in chats.items()), budget)
    log.info("%s", ga6_txt)
    await gw.report(f"🟢 TDS agent online as {who}. Watching: {', '.join(chats)}. Model {cfg.llm_model}. {budget}. {ga6_txt}")

    asyncio.create_task(worker(tg))
    asyncio.create_task(worker(ga6))
    asyncio.create_task(health())
    if cfg.ga6_enabled:
        asyncio.create_task(ga6_watch())
    await client.run_until_disconnected()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
