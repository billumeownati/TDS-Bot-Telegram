"""Publish files to one public GitHub repo in a single commit, and return commit permalinks.

Runs in the agent process with a fine-grained token limited to that repo (Contents: read and write),
so code the LLM writes never sees the token.
"""
from __future__ import annotations

import asyncio
import base64
import json

import httpx

API = "https://api.github.com"


class GitHubError(RuntimeError):
    pass


def check_report(text: str) -> str:
    """Validate a GA6 chart report.json; returns a short description."""
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"report.json is not valid JSON: {e}")
    if not isinstance(obj, dict) or set(obj) - {"assignment", "values"} or "assignment" not in obj or "values" not in obj:
        raise ValueError('report.json must be exactly {"assignment": "...", "values": {...}}')
    if not isinstance(obj["assignment"], str) or not obj["assignment"].strip():
        raise ValueError("assignment must be the non-empty ID string shown on the chart")
    vals = obj["values"]
    if not isinstance(vals, dict) or not vals:
        raise ValueError("values must be a non-empty object of date code -> integer")
    bad = [k for k, v in vals.items() if not isinstance(v, int) or isinstance(v, bool)]
    if bad:
        raise ValueError(f"values must be whole-dollar integers (not strings/floats); bad keys: {bad[:10]}")
    return f"report.json ok: assignment {obj['assignment']!r}, {len(vals)} values"


class GitHubPublisher:
    def __init__(self, token: str, repo: str, branch: str = "main", http: httpx.AsyncClient | None = None):
        self.repo = repo
        self.branch = branch
        self.http = http or httpx.AsyncClient(timeout=60, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "tds-agent"})

    async def _req(self, method: str, path: str, **kw) -> httpx.Response:
        r = await self.http.request(method, f"{API}/repos/{self.repo}{path}", **kw)
        if r.status_code in (401, 403):
            raise GitHubError(f"GitHub refused the token (HTTP {r.status_code}): {r.text[:200]}")
        return r

    async def publish(self, files: dict[str, str], message: str) -> dict:
        """files: {path in repo: text}. Returns {commit, permalinks: {path: url}}."""
        info = await self._req("GET", "")
        if info.status_code == 404:
            raise GitHubError(f"Repo {self.repo} not found, or the token cannot see it.")
        info.raise_for_status()
        if info.json().get("private"):
            raise GitHubError(f"Repo {self.repo} is private; graders need it public.")

        ref = await self._req("GET", f"/git/ref/heads/{self.branch}")
        if ref.status_code in (404, 409):  # empty repo: the Git Data API needs one commit first
            first = next(iter(files))
            r = await self._req("PUT", f"/contents/{first}", json={
                "message": message, "branch": self.branch,
                "content": base64.b64encode(files[first].encode()).decode()})
            if r.status_code >= 300:
                raise GitHubError(f"Could not create the first commit: HTTP {r.status_code} {r.text[:300]}")
            ref = await self._req("GET", f"/git/ref/heads/{self.branch}")
        ref.raise_for_status()
        parent = ref.json()["object"]["sha"]
        base_tree = (await self._req("GET", f"/git/commits/{parent}")).json()["tree"]["sha"]

        tree = await self._req("POST", "/git/trees", json={"base_tree": base_tree, "tree": [
            {"path": p, "mode": "100644", "type": "blob", "content": c} for p, c in files.items()]})
        if tree.status_code >= 300:
            raise GitHubError(f"Could not create tree: HTTP {tree.status_code} {tree.text[:300]}")
        commit = await self._req("POST", "/git/commits", json={
            "message": message, "tree": tree.json()["sha"], "parents": [parent]})
        if commit.status_code >= 300:
            raise GitHubError(f"Could not create commit: HTTP {commit.status_code} {commit.text[:300]}")
        sha = commit.json()["sha"]
        upd = await self._req("PATCH", f"/git/refs/heads/{self.branch}", json={"sha": sha})
        if upd.status_code >= 300:
            raise GitHubError(f"Could not move {self.branch} to the new commit: HTTP {upd.status_code} {upd.text[:300]}")
        return {"commit": sha, "permalinks": {p: f"https://github.com/{self.repo}/blob/{sha}/{p}" for p in files}}

    async def verify_public(self, sha: str, path: str, expected: str, tries: int = 6) -> bool:
        """Fetch the file anonymously at that commit, as a grader would."""
        url = f"https://raw.githubusercontent.com/{self.repo}/{sha}/{path}"
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as anon:
            for i in range(tries):
                r = await anon.get(url)
                if r.status_code == 200 and r.text.strip() == expected.strip():
                    return True
                await asyncio.sleep(2 + 2 * i)
        return False

    async def aclose(self) -> None:
        await self.http.aclose()
