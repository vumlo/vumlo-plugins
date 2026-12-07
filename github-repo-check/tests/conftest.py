"""Fixtures of this plugin's tests: the frozen clock and FakeCore of the repo's `tests/conftest.py` (which only covers
`tests/`), and `FakeGitHub`, an offline api.github.com served through an httpx MockTransport."""

from __future__ import annotations

import re

import httpx
import pytest

from vumlo_plugins import clock
from vumlo_plugins.testing import FakeCore


@pytest.fixture(autouse=True)
def frozen_clock():
    clock.freeze("2026-03-02T12:00:00Z")
    yield clock
    clock.unfreeze()


@pytest.fixture
def fake() -> FakeCore:
    return FakeCore()


class FakeGitHub:
    """Repositories by `owner/name` (case-insensitive). `commits` is a list of `(iso date, login)`, newest first;
    a login of None means a commit whose author has no GitHub account (the git name is used)."""

    def __init__(self):
        self.repos: dict[str, dict] = {}
        self.renamed: dict[str, str] = {}
        self.calls: list[tuple[str, dict[str, str], bool]] = []  # path, query, sent a token
        self.limited_until: int | None = None
        self.failures: list[dict] = []
        self.transport = httpx.MockTransport(self.handle)

    def add(self, full: str, *, commits=None, private=False, fork=False, archived=False, license_meta=True,
            root=("README.md", "LICENSE"), workflows=("ci.yml",), empty=False, names=None) -> dict:
        repo = {"full": full, "commits": list(commits if commits is not None else [("2026-02-20T10:00:00Z", "alice")]),
                "private": private, "fork": fork, "archived": archived, "license": license_meta,
                "root": list(root), "workflows": list(workflows) if workflows else None, "empty": empty,
                "names": names or {}}
        self.repos[full.lower()] = repo
        return repo

    def fail(self, contains: str, status: int, *, times: int = 1, headers: dict[str, str] | None = None,
             body: dict | None = None):
        self.failures.append({"contains": contains, "status": status, "times": times, "headers": headers or {},
                              "body": body or {"message": "injected"}})

    def rate_limit(self, reset: int):
        self.limited_until = reset

    # -- the API -------------------------------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = dict(request.url.params)
        self.calls.append((path, query, "authorization" in request.headers))
        assert request.url.host == "api.github.com", request.url
        if self.limited_until is not None:
            return httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(self.limited_until)},
                                  json={"message": "API rate limit exceeded"})
        for failure in self.failures:
            if failure["times"] > 0 and failure["contains"] in path:
                failure["times"] -= 1
                return httpx.Response(failure["status"], headers=failure["headers"], json=failure["body"])
        match = re.fullmatch(r"/repos/([^/]+)/([^/]+)(/.*)?", path)
        if not match:
            return httpx.Response(404, json={"message": "Not Found"})
        full, rest = f"{match.group(1)}/{match.group(2)}".lower(), match.group(3) or ""
        if full in self.renamed:  # GitHub redirects every path under the old name, query included
            target = f"https://api.github.com/repos/{self.renamed[full]}{rest}"
            return httpx.Response(301, headers={"location": target + (f"?{request.url.query.decode()}" if query else "")})
        repo = self.repos.get(full)
        if repo is None or (repo["private"] and "authorization" not in request.headers):
            return httpx.Response(404, json={"message": "Not Found"})
        if rest == "":
            return httpx.Response(200, json={
                "full_name": repo["full"], "private": repo["private"], "fork": repo["fork"],
                "archived": repo["archived"], "license": {"spdx_id": "MIT"} if repo["license"] else None})
        if rest == "/commits":
            return self.commits(repo, query)
        if rest == "/contents/":
            items = [{"name": n, "type": "file"} for n in repo["root"]]
            if repo["workflows"] is not None:
                items.append({"name": ".github", "type": "dir"})
            return httpx.Response(200, json=items)
        if rest == "/contents/.github/workflows" and repo["workflows"] is not None:
            return httpx.Response(200, json=[{"name": n, "type": "file"} for n in repo["workflows"]])
        return httpx.Response(404, json={"message": "Not Found"})

    @staticmethod
    def item(repo: dict, when: str, login: str | None) -> dict:
        name = repo["names"].get(login, login or "Someone Without Account")
        return {"sha": "a" * 40, "author": {"login": login} if login else None,
                "commit": {"author": {"name": name, "email": "secret@example.org", "date": when},
                           "committer": {"name": name, "email": "secret@example.org", "date": when}}}

    def commits(self, repo: dict, query: dict[str, str]) -> httpx.Response:
        if repo["empty"]:
            return httpx.Response(409, json={"message": "Git Repository is empty."})
        per_page, page = int(query.get("per_page", 30)), int(query.get("page", 1))
        everything = repo["commits"]
        window = everything[(page - 1) * per_page: page * per_page]
        headers = {}
        if page * per_page < len(everything):
            last = -(-len(everything) // per_page)
            base = "https://api.github.com/repositories/1/commits"
            headers["link"] = f'<{base}?per_page={per_page}&page={page + 1}>; rel="next", <{base}?per_page={per_page}&page={last}>; rel="last"'
        return httpx.Response(200, headers=headers, json=[self.item(repo, w, who) for w, who in window])


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()
