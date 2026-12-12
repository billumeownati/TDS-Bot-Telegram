"""Print your chats with their ids, to find the P2 group for TG_GROUP."""
import asyncio

from .config import load_config
from .main import make_client


async def amain():
    cfg = load_config(require_llm=False)
    client = make_client(cfg)
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Run python -m agent.login first")
    async for d in client.iter_dialogs(limit=200):
        kind = "group" if d.is_group else "channel" if d.is_channel else "user/bot"
        print(f"{d.id:>16}  {kind:9}  {d.name}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(amain())
