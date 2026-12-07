"""github-repo-check: when a work is submitted, find the GitHub repositories named in it and write a report on them
(do they exist and are they public, how many commits, who made them, was the last one before the deadline, README,
license, CI). `uvicorn github-repo-check.app:app`.

A submission without a repository gets no report. What GitHub could not answer (rate limit, outage, a rejected token)
is written as such and asked again by the `recheck` job, a few times, until it is complete.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from vumlo_plugins import CoreError, Forbidden, Invalid, NotFound, Plugin, clock, setting

from .analysis import REPORT_KEY, RETRY, build_report
from .extract import extract_repos
from .github import GitHub, inspect

RETRY_DELAY = 600  # seconds before an incomplete report is asked for again
MAX_ATTEMPTS = 6  # the first run and five rechecks
RECHECK_BATCH = 20  # submissions per run of the job, to spend the GitHub allowance slowly
DONE_MEMORY = 30 * 24 * 3600

plugin = Plugin(
    "github-repo-check", "1.0.0",
    scopes=["submissions:read", "assignments:read", "reports:write", "settings:read"],
    settings={
        "github_token": setting(
            "string", secret=True,
            description="Optional GitHub token (no scopes needed for public repositories). Without one GitHub allows "
                        "only 60 requests an hour for the whole server; with one, 5000."),
        "max_repos": setting("number", default=5, minimum=1, maximum=10, scope="course",
                             description="Repositories checked per submission; the rest are counted but not checked."),
        "grace_minutes": setting("number", default=0, minimum=0, maximum=10080, scope="course",
                                 description="Commits up to this many minutes after the deadline still count as on time."),
    },
)
github = GitHub(lambda: plugin.state)


def _when(text: Any) -> datetime | None:
    try:
        return clock.parse_time(text) if isinstance(text, str) else None
    except ValueError:
        return None


async def check_submission(submission_id: str) -> tuple[str, int]:
    """Reads the submission, asks GitHub, writes the report. Returns (`no_repos` | `done` | `incomplete`, the unix
    time before which asking again is useless)."""
    sub = await plugin.client.submission(submission_id)
    found = extract_repos(sub.get("content"))
    if not found:
        return "no_repos", 0
    config = await plugin.config.get(sub["course_id"])
    limit, grace = int(config["max_repos"]), timedelta(minutes=float(config["grace_minutes"]))
    token = config.get("github_token") or None
    try:
        due_at = _when((await plugin.client.assignment(sub["assignment_id"])).get("due_at"))
    except NotFound:
        due_at = None
    submitted_at = _when(sub.get("submitted_at"))
    checks = []
    async with github.session(token) as session:
        for ref in found[:limit]:
            checks.append(await inspect(session, ref, due_at=due_at, submitted_at=submitted_at, grace=grace))
    report = build_report(checks, found=len(found), due_at=due_at, submitted_at=submitted_at, grace=grace,
                          authenticated=token is not None, plugin_id=plugin.id)
    await plugin.client.reports.put("submission", sub["id"], REPORT_KEY, report)
    incomplete = [c for c in checks if c.status in RETRY]
    plugin.log.info("checked", submission=sub["id"], repos=len(found), checked=len(checks),
                    incomplete=len(incomplete), statuses=[c.status for c in checks])
    return ("incomplete", max((c.retry_at or 0 for c in incomplete), default=0)) if incomplete else ("done", 0)


async def run(submission_id: str) -> str:
    """One attempt at a submission, with the bookkeeping that makes it safe to repeat: a finished one is not asked
    again; one that could not be finished (GitHub or the core in trouble) stays in `pending` for the job."""
    state = plugin.state
    if state.get("done", submission_id) is not None:
        return "already_done"
    tries = (state.get("pending", submission_id) or {"tries": 0})["tries"] + 1
    if tries > MAX_ATTEMPTS:
        state.delete("pending", submission_id)
        plugin.log.warning("gave up", submission=submission_id)
        return "gave_up"
    state.set("pending", submission_id, {"tries": tries, "not_before": clock.timestamp() + RETRY_DELAY})
    try:
        outcome, retry_at = await check_submission(submission_id)
    except (NotFound, Forbidden, Invalid) as error:  # nothing to come back for
        state.delete("pending", submission_id)
        plugin.log.warning("submission skipped", submission=submission_id, status=error.status)
        return "skipped"
    except CoreError as error:  # the core is in trouble: the job tries again
        plugin.log.warning("core error, will retry", submission=submission_id, status=error.status)
        return "core_error"
    if outcome == "incomplete":
        state.set("pending", submission_id, {"tries": tries, "not_before": max(retry_at, clock.timestamp() + RETRY_DELAY)})
        return outcome
    state.delete("pending", submission_id)
    if outcome == "done":
        state.set("done", submission_id, {"at": clock.timestamp()})
    return outcome


@plugin.on("submission.submitted")
async def submitted(event):
    try:
        submission_id = str(UUID(str(event.data.get("submission_id"))))
    except ValueError:
        plugin.log.warning("event without a submission id", event_id=event.id)
        return
    await run(submission_id)


@plugin.on("plugin.settings.changed")
async def settings_changed(event):
    # A new token has its own allowance: forget the reset time stored for the old one.
    plugin.state.delete("github", "reset")


@plugin.job("recheck", every=900)
async def recheck() -> dict[str, Any]:
    state = plugin.state
    state.prune("done", DONE_MEMORY)
    pending = state.items("pending")
    now = clock.timestamp()
    reset = state.get("github", "reset", 0)
    if reset > now:
        return {"pending": len(pending), "checked": 0, "waiting_until": clock.iso(datetime.fromtimestamp(reset, UTC))}
    due = sorted((k for k, v in pending.items() if v.get("not_before", 0) <= now), key=lambda k: pending[k]["not_before"])
    outcomes: dict[str, int] = {}
    for submission_id in due[:RECHECK_BATCH]:
        outcome = await run(submission_id)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return {"pending": len(state.items("pending")), "checked": sum(outcomes.values()), "outcomes": outcomes}


app = plugin.app  # uvicorn github-repo-check.app:app
