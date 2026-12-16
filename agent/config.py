"""Settings, read from .env without putting secrets into os.environ
(so code the agent runs cannot see them)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    bot_username: str
    group: str
    group_trigger: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    max_steps: int
    run_timeout_s: int
    cmd_timeout_s: int
    report_to_saved: bool
    data_dir: Path
    workspace: Path
    sandbox_user: str
    sandbox_python: str
    ga6_base: str = ""
    ga6_email: str = ""
    ga6_quiz_sign: str = ""
    ga6_poll_s: int = 30
    ga6_quiz: str = "tds-2026-09-ga6"
    github_token: str = ""
    github_repo: str = ""
    github_branch: str = "main"
    google_api_key: str = ""
    google_model: str = "gemini-3.8-flash,gemini-3-flash-preview,gemini-3.6-flash,gemini-3.5-flash-lite,gemini-flash-lite-latest"
    google_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    google_rpm: int = 10
    google_reasoning: str = "low"
    anthropic_api_key: str = ""
    claude_model: str = "claude-opus-5-5"
    claude_effort: str = "high"

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_api_key)

    @property
    def claude_enabled(self) -> bool:
        return bool(self.anthropic_api_key)

    @property
    def ga6_enabled(self) -> bool:
        return bool(self.ga6_base and self.ga6_email and self.ga6_quiz_sign)

    @property
    def github_enabled(self) -> bool:
        return bool(self.github_token and self.github_repo)

    @property
    def session_path(self) -> Path:
        return self.data_dir / "tg"  # Telethon appends .session

    @property
    def secrets(self) -> list[str]:
        return [self.api_hash, self.llm_api_key, self.ga6_quiz_sign, self.github_token, self.anthropic_api_key,
                self.google_api_key]

    @property
    def private(self) -> list[str]:
        """Not secret keys, but never to be published on GitHub (the task forbids it)."""
        return [self.ga6_email]


def load_config(require_llm: bool = True, require_tg: bool = True) -> Config:
    known = ("TG_", "LLM_", "MAX_STEPS", "RUN_TIMEOUT_S", "CMD_TIMEOUT_S", "REPORT_TO_SAVED_MESSAGES",
             "DATA_DIR", "WORKSPACE_DIR", "SANDBOX_", "GA6_", "GITHUB_", "ANTHROPIC_API_KEY", "CLAUDE_", "GOOGLE_", "GEMINI_")
    env = {**dotenv_values(ROOT / ".env"), **{k: v for k, v in os.environ.items() if k.startswith(known)}}

    def get(name: str, default: str = "") -> str:
        return (env.get(name) or default).strip()

    def need(name: str) -> str:
        v = get(name)
        if not v:
            raise SystemExit(f"Missing {name} in .env (see .env.example)")
        return v

    data_dir = Path(get("DATA_DIR") or ROOT / "data")
    workspace = Path(get("WORKSPACE_DIR") or ROOT / "workspace")
    data_dir.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)

    return Config(
        api_id=int(need("TG_API_ID")) if require_tg else int(get("TG_API_ID", "0") or 0),
        api_hash=need("TG_API_HASH") if require_tg else get("TG_API_HASH"),
        bot_username=get("TG_BOT_USERNAME", "tdsiitmbot").lstrip("@"),
        group=get("TG_GROUP"),
        group_trigger=get("TG_GROUP_TRIGGER", "mentions").lower(),
        llm_base_url=get("LLM_BASE_URL", "https://aipipe.org/openai/v1"),
        llm_api_key=need("LLM_API_KEY") if require_llm else get("LLM_API_KEY"),
        llm_model=get("LLM_MODEL", "gpt-5.4-mini"),
        max_steps=int(get("MAX_STEPS", "40")),
        run_timeout_s=int(get("RUN_TIMEOUT_S", "1200")),
        cmd_timeout_s=int(get("CMD_TIMEOUT_S", "180")),
        report_to_saved=get("REPORT_TO_SAVED_MESSAGES", "true").lower() in ("1", "true", "yes"),
        data_dir=data_dir,
        workspace=workspace,
        sandbox_user=get("SANDBOX_USER"),
        sandbox_python=get("SANDBOX_PYTHON"),
        ga6_base=get("GA6_BASE", "https://exam.sanand.workers.dev").rstrip("/"),
        ga6_email=get("GA6_EMAIL"),
        ga6_quiz_sign=get("GA6_QUIZSIGN"),
        ga6_poll_s=max(15, int(get("GA6_POLL_S", "30"))),
        ga6_quiz=get("GA6_QUIZ", "tds-2026-09-ga6"),
        github_token=get("GITHUB_TOKEN"),
        github_repo=get("GITHUB_REPO").removeprefix("https://github.com/").strip("/"),
        github_branch=get("GITHUB_BRANCH", "main"),
        google_api_key=get("GOOGLE_API_KEY") or get("GEMINI_API_KEY"),
        google_model=get("GOOGLE_MODEL", "gemini-3.8-flash,gemini-3-flash-preview,gemini-3.6-flash,gemini-3.5-flash-lite,gemini-flash-lite-latest"),
        google_base_url=get("GOOGLE_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"),
        google_rpm=int(get("GOOGLE_RPM", "10")),
        google_reasoning=get("GOOGLE_REASONING", "low"),
        anthropic_api_key=get("ANTHROPIC_API_KEY"),
        claude_model=get("CLAUDE_MODEL", "claude-opus-5-5"),
        claude_effort=get("CLAUDE_EFFORT", "high"),
    )
