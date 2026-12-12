"""One-time interactive Telegram login. YOU type the phone number, code and 2FA password here;
they go straight to Telegram and are not stored. Only the session file is kept (data/tg.session)."""
import asyncio
import os

from .config import load_config
from .main import make_client


async def amain():
    cfg = load_config(require_llm=False)
    client = make_client(cfg)
    await client.start()  # prompts in this terminal
    me = await client.get_me()
    print(f"Logged in as {me.first_name} (@{me.username}). Session saved to {cfg.session_path}.session")
    await client.disconnect()
    try:
        os.chmod(f"{cfg.session_path}.session", 0o600)
    except OSError:
        pass


if __name__ == "__main__":
    asyncio.run(amain())
