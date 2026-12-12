"""Stops the agent from sending secrets (API keys, the Telegram session) out."""
from __future__ import annotations

import base64
import re
from pathlib import Path
from urllib.parse import quote, quote_plus

BLOCKED_NAMES = (".env", ".session", ".session-journal")
# Never publish these on GitHub, whatever value they carry (the GA6 task forbids sign-in links,
# tokens and student emails).
PUBLIC_BLOCK = [
    (re.compile(r"quizSign|questionData\?|id_token=", re.I), "a GA6 sign-in link or token"),
    (re.compile(r"[\w.+-]+@(ds\.)?study\.iitm\.ac\.in", re.I), "a student email"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"), "a GitHub token"),
    (re.compile(r"v2\.\d{9,}\.[A-Za-z0-9+/%=]{20,}"), "a GA6 quizSign"),
]


def variants(value: str) -> set[str]:
    """A value as it may appear in text, URLs or query strings."""
    return {v for v in (value, quote(value, safe=""), quote_plus(value), quote(value)) if v}


class SecretGuard:
    def __init__(self, secrets: list[str], workspace: Path, private: list[str] | None = None):
        self.secrets = {v for s in secrets if s and len(s) >= 8 for v in variants(s)}
        self.private = {v for s in (private or []) if s and len(s) >= 5 for v in variants(s)}
        self.workspace = workspace.resolve()

    def add_auth_key(self, key: bytes | None, string_session: str | None = None) -> None:
        if key:
            self.secrets |= {key.hex(), key[:32].hex(), base64.b64encode(key).decode(),
                             base64.urlsafe_b64encode(key).decode(), base64.b64encode(key[:48]).decode()[:40]}
        if string_session:
            self.secrets.add(string_session)

    def leak_in(self, text: str) -> bool:
        low = text.lower()
        return any(s.lower() in low for s in self.secrets)

    def check_text(self, text: str) -> None:
        if self.leak_in(text):
            raise PermissionError("Blocked: the text contains a secret (API key or Telegram session). Not sent.")

    def check_file(self, path: Path) -> Path:
        p = path.resolve()
        if not p.is_relative_to(self.workspace):
            raise PermissionError(f"Blocked: only files inside the workspace ({self.workspace}) can be sent.")
        if p.name.endswith(BLOCKED_NAMES) or p.name == ".env":
            raise PermissionError("Blocked: that file type is never sent.")
        if not p.is_file():
            raise FileNotFoundError(str(p))
        data = p.read_bytes()
        if self.leak_in(data.decode("utf-8", "ignore")):
            raise PermissionError("Blocked: the file contains a secret. Not sent.")
        return p

    def scrub(self, text: str) -> str:
        """Hide secrets and private values from what the LLM reads (tool output)."""
        for s in sorted(self.secrets | self.private, key=len, reverse=True):
            if s in text:
                text = text.replace(s, "<redacted>")
        return text

    def check_public(self, text: str, what: str = "content") -> None:
        """Stricter check for anything published on the public internet (GitHub)."""
        low = text.lower()
        if any(s.lower() in low for s in self.secrets | self.private):
            raise PermissionError(f"Blocked: {what} contains a secret, your GA6 token or your email. Not published.")
        for rx, name in PUBLIC_BLOCK:
            if rx.search(text):
                raise PermissionError(f"Blocked: {what} contains {name}. Remove it and try again. Not published.")
