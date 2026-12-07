"""What the GitHub answers mean, and the report built from them. Pure: no I/O, no clock, no network.

Dates are compared as instants (timezone-aware), and shown in UTC so a report reads the same for everybody.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from vumlo_plugins import Report, clock

REPORT_KEY = "github-repo-check"
MAX_AUTHORS_SHOWN = 3
MAX_NAME = 40  # a git name can be anything; a table cell should not be a paragraph
STATUS_TEXT = {
    "ok": "checked",
    "not_found": "not found, or private",
    "empty": "empty repository",
    "blocked": "not available (blocked by GitHub)",
    "rate_limited": "incomplete: GitHub rate limit",
    "error": "incomplete: GitHub did not answer",
    "rejected": "incomplete: GitHub refused the configured token",
}
LICENSE_FILE = re.compile(r"(licen[sc]e|copying|unlicense)(\.[a-z]+)?", re.IGNORECASE)
CI_FILES = frozenset({".travis.yml", ".gitlab-ci.yml", "jenkinsfile", ".circleci", "azure-pipelines.yml"})
# Statuses a later run can fix (the others are the repository's own state).
RETRY = frozenset({"rate_limited", "error", "rejected"})


@dataclass(frozen=True)
class Commit:
    when: datetime | None
    who: str  # a GitHub login, else the name in git. Never an address.


@dataclass(frozen=True)
class CommitStats:
    sampled: int  # commits read (the newest page)
    total: int | None  # all commits when known
    first: datetime | None  # oldest of the sample
    last: datetime | None
    after_deadline: int  # commits of the sample dated after the deadline plus grace
    after_submission: int
    authors: tuple[tuple[str, int], ...]  # (who, commits) most active first
    author_count: int


@dataclass
class RepoCheck:
    ref: Any  # extract.RepoRef
    status: str = "ok"
    private: bool = False
    fork: bool = False
    archived: bool = False
    stats: CommitStats | None = None
    has_readme: bool | None = None
    has_license: bool | None = None
    has_ci: bool | None = None
    retry_at: int | None = None  # unix time before which asking again is useless (a rate limit's reset)


def parse_commits(items: Any) -> list[Commit]:
    """The commits of `GET /repos/{o}/{r}/commits`. An entry without a usable date or shape is kept dateless."""
    commits: list[Commit] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        inner = item.get("commit") if isinstance(item.get("commit"), dict) else {}
        committer = inner.get("committer") if isinstance(inner.get("committer"), dict) else {}
        author = inner.get("author") if isinstance(inner.get("author"), dict) else {}
        when = None
        for raw in (committer.get("date"), author.get("date")):  # when it entered this history, else when written
            if isinstance(raw, str):
                try:
                    when = clock.parse_time(raw)
                    break
                except ValueError:
                    continue
        login = (item.get("author") or {}).get("login") if isinstance(item.get("author"), dict) else None
        name = author.get("name")
        who = login if isinstance(login, str) and login else name if isinstance(name, str) and name.strip() else "unknown"
        commits.append(Commit(when, who.strip()))
    return commits


def analyze_commits(
    commits: list[Commit], *, total: int | None, due_at: datetime | None, submitted_at: datetime | None,
    grace: timedelta = timedelta(0),
) -> CommitStats:
    """Counts against the deadline (a commit exactly at `due_at + grace` is on time) and the submission time."""
    dated = [c.when for c in commits if c.when is not None]
    cutoff = due_at + grace if due_at else None
    people = Counter(c.who for c in commits)
    ranked = sorted(people.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    return CommitStats(
        sampled=len(commits), total=total if total is not None else len(commits),
        first=min(dated) if dated else None, last=max(dated) if dated else None,
        after_deadline=sum(1 for d in dated if cutoff and d > cutoff),
        after_submission=sum(1 for d in dated if submitted_at and d > submitted_at),
        authors=tuple(ranked), author_count=len(ranked),
    )


def hygiene(root: list[Any], license_known: bool) -> tuple[bool, bool, bool, bool]:
    """From the top of the tree: (README, license, a CI file other than GitHub Actions, a `.github` folder).
    `license_known` is GitHub's own recognition of the license, which also catches `docs/LICENSE`-style layouts."""
    names = [(i.get("name", ""), i.get("type")) for i in root if isinstance(i, dict) and isinstance(i.get("name"), str)]
    readme = any(n.lower().startswith("readme") and t != "dir" for n, t in names)
    licence = license_known or any(LICENSE_FILE.fullmatch(n) and t != "dir" for n, t in names)
    ci = any(n.lower() in CI_FILES for n, _ in names)
    return readme, licence, ci, any(n == ".github" and t == "dir" for n, t in names)


def has_workflows(listing: Any) -> bool:
    return isinstance(listing, list) and any(
        isinstance(i, dict) and str(i.get("name", "")).lower().endswith((".yml", ".yaml")) for i in listing)


def utc(moment: datetime | None) -> str:
    return "-" if moment is None else clock.iso(moment).replace("T", " ").removesuffix("Z")[:16] + " UTC"


def _yes(flag: bool | None) -> str:
    return "?" if flag is None else "yes" if flag else "no"


def deadline_note(check: RepoCheck, due_at: datetime | None) -> str:
    stats = check.stats
    if stats is None or stats.last is None:
        return "-"
    if due_at is None:
        return "no deadline"
    if stats.after_deadline:
        return f"{stats.after_deadline} commit(s) after the deadline"
    return "on time"


def authors_cell(stats: CommitStats | None) -> str:
    if stats is None or not stats.authors:
        return "-"
    shown = ", ".join(f"{who[:MAX_NAME]} ({n})" for who, n in stats.authors[:MAX_AUTHORS_SHOWN])
    more = stats.author_count - MAX_AUTHORS_SHOWN
    return shown + (f", +{more} more" if more > 0 else "")


def commits_cell(stats: CommitStats | None) -> str | int:
    if stats is None:
        return "-"
    total = stats.total if stats.total is not None else stats.sampled
    return total


def level_of(checks: list[RepoCheck]) -> str:
    """alert: no repository could be seen. warn: one is missing, empty, blocked, private (a teacher cannot open it)
    or has work after the deadline. info: something could not be checked, or hygiene is missing (README, license,
    CI). ok: otherwise."""
    if not checks:
        return "info"
    if all(c.status in ("not_found", "empty", "blocked") for c in checks):
        return "alert"
    if any(c.status in ("not_found", "empty", "blocked") or c.private for c in checks):
        return "warn"
    if any(c.stats and c.stats.after_deadline for c in checks):
        return "warn"
    if any(c.status in RETRY for c in checks) or any(
        c.status == "ok" and (c.has_readme is False or c.has_license is False or c.has_ci is False) for c in checks
    ):
        return "info"
    return "ok"


def summary_of(checks: list[RepoCheck], found: int, due_at: datetime | None) -> str:
    parts = []
    for c in checks:
        if c.status != "ok":
            parts.append(f"{c.ref.full}: {STATUS_TEXT[c.status]}")
            continue
        stats = c.stats
        bits = [f"{stats.total} commit(s)"]
        if stats.last:
            bits.append(f"last {stats.last.date().isoformat()}")
        if due_at and stats.after_deadline:
            bits.append(f"{stats.after_deadline} after the deadline")
        parts.append(f"{c.ref.full}: " + ", ".join(bits))
    head = f"{found} repositor{'y' if found == 1 else 'ies'} found"
    if len(checks) < found:
        head += f", {len(checks)} checked"
    return f"{head}. " + "; ".join(parts)


def build_report(
    checks: list[RepoCheck], *, found: int, due_at: datetime | None, submitted_at: datetime | None,
    grace: timedelta, authenticated: bool, plugin_id: str,
) -> Report:
    rows = []
    for c in checks:
        stats = c.stats
        rows.append([
            c.ref.full,
            STATUS_TEXT[c.status] + (" (private)" if c.private else "") + (" (fork)" if c.fork else "")
            + (" (archived)" if c.archived else ""),
            commits_cell(stats), authors_cell(stats), utc(stats.last) if stats else "-", deadline_note(c, due_at),
            _yes(c.has_readme), _yes(c.has_license), _yes(c.has_ci),
        ])
    facts: list[tuple[str, Any]] = [("Repositories found", found), ("Repositories checked", len(checks))]
    if due_at:
        facts.append(("Deadline", utc(due_at) + (f" (+{int(grace.total_seconds() // 60)} min grace)" if grace else "")))
    if submitted_at:
        facts.append(("Submitted", utc(submitted_at)))
    sampled = [c for c in checks if c.stats and c.stats.total and c.stats.sampled < c.stats.total]
    if sampled:
        facts.append(("Note", f"authors and dates read from the newest {sampled[0].stats.sampled} commits"))
    facts.append(("GitHub", "with a token" if authenticated else "without a token (low rate limit)"))
    late_after_submit = sum(c.stats.after_submission for c in checks if c.stats)
    if late_after_submit:
        facts.append(("Commits after submission", late_after_submit))
    machine = [{
        "repo": c.ref.full, "status": c.status, "private": c.private,
        "commits": c.stats.total if c.stats else None,
        "last_commit": clock.iso(c.stats.last) if c.stats and c.stats.last else None,
        "after_deadline": c.stats.after_deadline if c.stats else None,
        "readme": c.has_readme, "license": c.has_license, "ci": c.has_ci,
    } for c in checks]
    return Report.build(
        summary_of(checks, found, due_at), level=level_of(checks), title="GitHub repositories",
        columns=["Repository", "Status", "Commits", "Authors", "Last commit", "Deadline", "README", "License", "CI"],
        rows=rows, facts=facts, plugin_id=plugin_id, data={"repos": machine},
    )
