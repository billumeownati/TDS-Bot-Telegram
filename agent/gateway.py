"""Telegram access for the agent. Only two chats are reachable: "bot" and "group"."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .safety import SecretGuard

IST = timezone(timedelta(hours=5, minutes=30))
TG_LIMIT = 4000


@dataclass
class Msg:
    chat: str
    id: int
    date: datetime
    sender: str
    out: bool
    text: str
    attachment: str | None = None
    buttons: list[list[str]] = field(default_factory=list)
    reply_to: int | None = None
    edit_date: datetime | None = None

    @property
    def key(self) -> tuple:
        return (self.chat, self.id, self.edit_date)

    def render(self) -> str:
        who = "ME (you)" if self.out else self.sender
        ts = self.date.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        head = f"[{self.chat} #{self.id} {ts}{' edited' if self.edit_date else ''}] {who}"
        if self.reply_to:
            head += f" (reply to #{self.reply_to})"
        lines = [head + ":", self.text or "(no text)"]
        if self.attachment:
            lines.append(f"  attachment: {self.attachment}  -> download_attachment(chat='{self.chat}', message_id={self.id})")
        if self.buttons:
            lines.append("  buttons: " + " | ".join("[" + "] [".join(r) + "]" for r in self.buttons))
        return "\n".join(lines)


def split_text(text: str) -> list[str]:
    parts = []
    while len(text) > TG_LIMIT:
        cut = text.rfind("\n", 0, TG_LIMIT)
        cut = cut if cut > TG_LIMIT // 2 else TG_LIMIT
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts


class TelethonGateway:
    def __init__(self, client, chats: dict, guard: SecretGuard, workspace: Path):
        self.client = client
        self.chats = chats  # {"bot": entity, "group": entity}
        self.guard = guard
        self.workspace = workspace

    def _entity(self, chat: str):
        if chat not in self.chats:
            raise ValueError(f"Unknown chat {chat!r}. Use one of: {', '.join(self.chats)}")
        return self.chats[chat]

    def _to_msg(self, chat: str, m) -> Msg:
        sender = m.sender
        name = getattr(sender, "username", None) or getattr(sender, "title", None) or \
            " ".join(filter(None, [getattr(sender, "first_name", None), getattr(sender, "last_name", None)])) or str(m.sender_id)
        att = None
        if m.media is not None:
            f = m.file
            if f is not None:
                att = f"{type(m.media).__name__.replace('MessageMedia', '').lower()} name={f.name!r} mime={f.mime_type} size={f.size}"
            else:
                att = type(m.media).__name__
        buttons = [[b.text for b in row] for row in (m.buttons or [])]
        return Msg(chat=chat, id=m.id, date=m.date, sender=name, out=bool(m.out), text=m.message or "",
                   attachment=att, buttons=buttons, reply_to=m.reply_to_msg_id, edit_date=m.edit_date)

    async def history(self, chat: str, limit: int = 30) -> list[Msg]:
        msgs = await self.client.get_messages(self._entity(chat), limit=limit)
        return [self._to_msg(chat, m) for m in reversed(msgs)]

    async def send(self, chat: str, text: str, reply_to: int | None = None) -> list[int]:
        self.guard.check_text(text)
        ids = []
        for i, part in enumerate(split_text(text)):
            m = await self.client.send_message(self._entity(chat), part, reply_to=reply_to if i == 0 else None,
                                               parse_mode=None, link_preview=False)
            ids.append(m.id)
        return ids

    async def send_file(self, chat: str, path: Path, caption: str = "") -> int:
        p = self.guard.check_file(path)
        self.guard.check_text(caption)
        m = await self.client.send_file(self._entity(chat), str(p), caption=caption or None, parse_mode=None,
                                        force_document=True)
        return m.id

    async def click(self, chat: str, message_id: int, text: str) -> str:
        m = await self.client.get_messages(self._entity(chat), ids=message_id)
        if m is None or not m.buttons:
            raise ValueError(f"Message #{message_id} has no buttons")
        res = await m.click(text=text)
        if res is None:
            return "clicked (no popup answer)"
        return f"clicked; bot answered: {getattr(res, 'message', None) or res}"

    async def download(self, chat: str, message_id: int) -> Path:
        m = await self.client.get_messages(self._entity(chat), ids=message_id)
        if m is None or m.media is None:
            raise ValueError(f"Message #{message_id} has no attachment")
        dest = self.workspace / "downloads"
        dest.mkdir(exist_ok=True)
        path = await self.client.download_media(m, file=str(dest) + "/")
        return Path(path)

    async def report(self, text: str) -> None:
        """Note to your own Saved Messages (no notification)."""
        if self.guard.leak_in(text):
            text = "(run report withheld: it contained a secret)"
        for part in split_text(text):
            await self.client.send_message("me", part, parse_mode=None, link_preview=False)

    async def wait_new(self, chat: str, after_id: int, timeout_s: int, seen: set) -> list[Msg]:
        """Poll until a message newer than after_id (or an unseen edit) arrives."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout_s
        while True:
            fresh = [m for m in await self.history(chat, 15)
                     if not m.out and (m.id > after_id or (m.edit_date and m.key not in seen))]
            if fresh or loop.time() >= end:
                return fresh
            await asyncio.sleep(2)
