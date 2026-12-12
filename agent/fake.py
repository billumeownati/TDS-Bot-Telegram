"""An in-memory stand-in for Telegram, used by selftest and the tests."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .gateway import Msg
from .safety import SecretGuard


class FakeGateway:
    def __init__(self, workspace: Path, guard: SecretGuard,
                 judge: Callable[[str, str], str | None] | None = None):
        self.chats = {"bot": None, "group": None}
        self.msgs: dict[str, list[Msg]] = {"bot": [], "group": []}
        self.files: dict[tuple[str, int], tuple[str, bytes]] = {}
        self.workspace = workspace
        self.guard = guard
        self.judge = judge  # (chat, text) -> bot reply or None
        self.reports: list[str] = []
        self._id = 100

    def add(self, chat: str, text: str, sender: str = "tdsiitmbot", out: bool = False,
            file: tuple[str, bytes] | None = None, buttons=None) -> Msg:
        self._id += 1
        m = Msg(chat=chat, id=self._id, date=datetime.now(timezone.utc), sender=sender, out=out, text=text,
                attachment=f"document name={file[0]!r} size={len(file[1])}" if file else None,
                buttons=buttons or [])
        if file:
            self.files[(chat, m.id)] = file
        self.msgs[chat].append(m)
        return m

    async def history(self, chat: str, limit: int = 30) -> list[Msg]:
        return list(self.msgs[chat][-limit:])

    async def send(self, chat: str, text: str, reply_to: int | None = None) -> list[int]:
        self.guard.check_text(text)
        m = self.add(chat, text, sender="me", out=True)
        if self.judge:
            reply = self.judge(chat, text)
            if reply:
                self.add(chat, reply)
        return [m.id]

    async def send_file(self, chat: str, path: Path, caption: str = "") -> int:
        p = self.guard.check_file(path)
        return self.add(chat, f"[file {p.name}] {caption}", sender="me", out=True).id

    async def click(self, chat: str, message_id: int, text: str) -> str:
        await self.send(chat, f"[clicked {text}]")
        return "clicked"

    async def download(self, chat: str, message_id: int) -> Path:
        name, data = self.files[(chat, message_id)]
        p = self.workspace / "downloads" / name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(data)
        return p

    async def report(self, text: str) -> None:
        self.reports.append(text)

    async def wait_new(self, chat: str, after_id: int, timeout_s: int, seen: set) -> list[Msg]:
        await asyncio.sleep(0)
        return [m for m in self.msgs[chat] if m.id > after_id and not m.out]
