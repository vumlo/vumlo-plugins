"""The only code that talks to api.github.com. Every path is built from a validated `owner/name` (letters, digits,
`-`, `_`, `.`), so nothing a student writes can steer a request anywhere else. The token goes in one header and
nowhere else: not in a log line, a report or an error.

Rate limits are shared: the first `403/429` with an exhausted limit stores the reset time in `State`, and every call
(of any submission, of the recheck job) waits for it instead of asking GitHub again.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from urllib.parse import quote

import httpx
from vumlo_plugins import State, clock

from .analysis import RepoCheck, analyze_commits, has_workflows, hygiene, parse_commits
from .extract import RepoRef

BASE = "https://api.github.com"
USER_AGENT = "vumlo-github-repo-check"
RETRIES = 2
MAX_RESET_WAIT = 3700  # never trust a reset further away than an hour
_LAST_PAGE = re.compile(r'<[^>]*[?&]page=(\d+)[^>]*>\s*;\s*rel="last"')


class RateLimited(Exception):
    def __init__(self, reset: int):
        super().__init__("GitHub rate limit")
        self.reset = reset


class Rejected(Exception):
    """401: the configured token is wrong or expired."""


class Unavailable(Exception):
    """5xx or no answer, after the retries."""


def _limited(response: httpx.Response) -> bool:
    if response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in response.headers:
        return True
    return "rate limit" in response.text[:500].lower()


def _reset_of(response: httpx.Response) -> int:
    now = clock.timestamp()
    for header, offset in (("retry-after", now), ("x-ratelimit-reset", 0)):
        raw = response.headers.get(header, "")
        if raw.isdigit():
            return min(max(offset + int(raw), now + 1), now + MAX_RESET_WAIT)
    return now + 60


def total_from_link(link: str) -> int | None:
    """With `per_page=1` the number of the last page is the number of commits."""
    match = _LAST_PAGE.search(link or "")
    return int(match.group(1)) if match else None


class Session:
    def __init__(self, http: httpx.AsyncClient, state: State, sleep: Callable[[float], Awaitable[None]]):
        self._http, self._state, self._sleep = http, state, sleep

    async def get(self, path: str, params: dict[str, int] | None = None) -> httpx.Response:
        """The answer to a GET, whatever its status, except: `RateLimited` (nothing sent while the reset is ahead),
        `Rejected` (401) and `Unavailable` (5xx or no answer after the retries)."""
        attempt = 0
        while True:
            reset = self._state.get("github", "reset", 0)
            if reset > clock.timestamp():
                raise RateLimited(reset)
            try:
                response = await self._http.get(BASE + path, params=params)
            except httpx.HTTPError:
                response = None
            if response is not None:
                status = response.status_code
                if status == 429 or (status == 403 and _limited(response)):
                    reset = _reset_of(response)
                    self._state.set("github", "reset", reset)
                    raise RateLimited(reset)
                if status == 401:
                    raise Rejected
                if status < 500:
                    return response
            if attempt >= RETRIES:
                raise Unavailable
            await self._sleep(0.5 * 2**attempt)
            attempt += 1


class GitHub:
    def __init__(self, state: Callable[[], State], *, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self._state, self.transport, self._sleep = state, transport, sleep

    @asynccontextmanager
    async def session(self, token: str | None) -> AsyncIterator[Session]:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = f"Bearer {token.strip()}"
        # Redirects are followed because GitHub answers a renamed repository with one; httpx drops the token
        # when a redirect leaves the host.
        async with httpx.AsyncClient(headers=headers, timeout=10.0, transport=self.transport,
                                     follow_redirects=True, max_redirects=3) as http:
            yield Session(http, self._state(), self._sleep)


def _json(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        return None


async def inspect(
    session: Session, ref: RepoRef, *, due_at: datetime | None, submitted_at: datetime | None, grace: timedelta,
) -> RepoCheck:
    """Asks GitHub about one repository: its record, the newest 100 commits (and their count), the top of the tree
    (README, license, CI files) and the workflow folder. Three to five calls. Never raises: what could not be asked
    is the `status` of the result, and what was already learned stays in it."""
    check = RepoCheck(ref)
    base = f"/repos/{quote(ref.owner, safe='')}/{quote(ref.name, safe='')}"
    try:
        record = await session.get(base)
        if record.status_code in (404, 410):
            check.status = "not_found"
            return check
        if record.status_code in (403, 451):
            check.status = "blocked"
            return check
        info = _json(record)
        if record.status_code != 200 or not isinstance(info, dict):
            raise Unavailable
        check.private, check.fork, check.archived = (bool(info.get(k)) for k in ("private", "fork", "archived"))

        commits = await session.get(f"{base}/commits", {"per_page": 100})
        if commits.status_code == 409 or (commits.status_code == 200 and _json(commits) == []):
            check.status = "empty"
            return check
        if commits.status_code == 404:
            check.status = "not_found"
            return check
        items = _json(commits)
        if commits.status_code != 200 or not isinstance(items, list):
            raise Unavailable
        if 'rel="next"' not in commits.headers.get("link", ""):
            total = len(items)  # everything fits on the one page
        else:
            counted = await session.get(f"{base}/commits", {"per_page": 1})
            total = total_from_link(counted.headers.get("link", "")) if counted.status_code == 200 else None
        check.stats = analyze_commits(parse_commits(items), total=total, due_at=due_at, submitted_at=submitted_at,
                                      grace=grace)

        tree = await session.get(f"{base}/contents/")
        root = _json(tree) if tree.status_code == 200 else None
        if isinstance(root, list):
            check.has_readme, check.has_license, ci_files, workflows_dir = hygiene(root, bool(info.get("license")))
            check.has_ci = True if ci_files else (None if workflows_dir else False)  # None: not known yet
            if workflows_dir and not ci_files:
                listing = await session.get(f"{base}/contents/.github/workflows")
                check.has_ci = has_workflows(_json(listing)) if listing.status_code == 200 else False
    except RateLimited as limited:
        check.status, check.retry_at = "rate_limited", limited.reset
    except Rejected:
        check.status = "rejected"
    except Unavailable:
        check.status = "error"
    return check
