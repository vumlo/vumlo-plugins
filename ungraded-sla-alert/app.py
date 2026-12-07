"""ungraded-sla-alert: every morning, find the work that has waited too long for a grade, list it in a report on each
assignment and mail a digest to the course's teachers. See README.md. Run: `uvicorn ungraded-sla-alert.app:app`."""

from __future__ import annotations

import os
from collections import Counter
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from vumlo_plugins import (CoreError, Forbidden, NotFound, Plugin, RateLimited, ServerError, Unavailable, Unreachable,
                           clock, setting)

from .sla import Line, age_days, assignment_report, digest, name_lookup, scan, threshold_days

KEY = "ungraded-sla"  # the report key, on every assignment
KIND = "ungraded_digest"  # the mail kind: what a teacher opts out of
DEFAULT_DAYS = 3.0

plugin = Plugin(
    "ungraded-sla-alert", "1.0.0",
    scopes=["assignments:read", "submissions:read", "roster:read", "reports:write", "settings:read", "mail:send"],
    settings={
        "days": setting("number", default=DEFAULT_DAYS, minimum=1, maximum=60, scope="course",
                        description="Work that has waited this many days for a grade is reported and mailed"),
        "send_digest": setting("boolean", default=True, scope="course",
                               description="Mail the daily digest to the course's teachers (the reports are always written)"),
    },
)

TRANSIENT = (RateLimited, ServerError, Unreachable, Unavailable)  # the core may answer later


def local_zone() -> ZoneInfo:
    """The timezone of the cron lines (`VUMLO_TZ`): the day a digest belongs to, and the dates in a report."""
    try:
        return ZoneInfo(os.getenv("VUMLO_TZ") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def today() -> str:
    return clock.now().astimezone(local_zone()).date().isoformat()


async def process_course(course_id: str, assignments: list[dict[str, Any]]) -> dict[str, int]:
    """Read one course, write the report of each of its assignments, mail the digest. Safe to repeat: a report key
    replaces itself and the digest has a dedupe key per course and local day."""
    client, now, zone = plugin.client, clock.now(), local_zone()
    config = await plugin.config.get(course_id)
    days = threshold_days(config.get("days"), DEFAULT_DAYS)
    try:
        members = await client.members(course_id)
        known = {m["user_id"] for m in members if isinstance(m.get("user_id"), str)}
    except Forbidden:  # no roster: names become "Student 1a2b" and nobody is left out
        members, known = [], None
    name = name_lookup(members)

    lines: list[Line] = []
    waiting_total = 0
    for assignment in assignments:
        try:
            result = scan(await client.submissions(assignment["id"]), now, days, known)
        except NotFound:  # deleted or unpublished since the list was read
            continue
        if result.waiting:
            await client.reports.put("assignment", assignment["id"], KEY,
                                     assignment_report(result, days, now, zone, name))
            plugin.state.set("reported", assignment["id"], 1)
            waiting_total += len(result.waiting)
            lines.append(Line(str(assignment.get("title") or ""), len(result.waiting),
                              age_days(result.oldest, now)))
        elif plugin.state.get("reported", assignment["id"]):
            await client.reports.delete("assignment", assignment["id"], KEY)  # graded since: nothing left to show
            plugin.state.delete("reported", assignment["id"])
        if result.invalid:
            plugin.log.warning("rows with unusable fields left out", assignment_id=assignment["id"],
                               rows=result.invalid)

    sent = skipped = 0
    if lines and config.get("send_digest", True):
        subject, text = digest(lines, days)
        try:
            answer = await client.mail.send(kind=KIND, course_id=course_id, audience="teachers", subject=subject,
                                            text=text, link_path=f"/courses/{course_id}",
                                            dedupe_key=f"sla-{course_id}-{today()}")
            sent, skipped = answer.accepted, answer.skipped
        except Unavailable:  # `[mail]` is not configured: the reports stand, mail waits for the administrator
            plugin.log.warning("mail is not configured, digest not sent", course_id=course_id)
    plugin.log.info("course scanned", course_id=course_id, assignments=len(assignments), waiting=waiting_total,
                    mails=sent, skipped=skipped)
    return {"waiting": waiting_total, "mails": sent, "mails_skipped": skipped}


async def run(only: set[str] | None = None) -> dict[str, int]:
    """The work of both jobs: every course the plugin reaches, or just those in `only`. A course that cannot be read
    now is put on the retry list and the others go on."""
    state, result = plugin.state, Counter()
    try:
        assignments = await plugin.client.assignments()
    except TRANSIENT:
        state.set("retry", "*", {"day": today()})
        raise
    state.delete("retry", "*")
    by_course: dict[str, list[dict[str, Any]]] = {}
    for assignment in assignments:
        if assignment.get("kind") != "no_submission" and isinstance(assignment.get("course_id"), str):
            by_course.setdefault(assignment["course_id"], []).append(assignment)
    for course_id, items in by_course.items():
        if only is not None and course_id not in only:
            continue
        try:
            for key, value in (await process_course(course_id, items)).items():
                result[key] += value
            state.delete("retry", course_id)
            result["courses"] += 1
        except TRANSIENT as error:
            state.set("retry", course_id, {"day": today()})
            result["retry"] += 1
            plugin.log.warning("the core did not answer, will retry", course_id=course_id, status=error.status)
        except CoreError as error:  # 403 (course left the grant), 404, 422: asking again would not help
            state.delete("retry", course_id)
            result["failed"] += 1
            plugin.log.warning("cannot scan the course", course_id=course_id, status=error.status)
    return dict(result)


@plugin.job("digest", cron="0 8 * * *")
async def daily() -> dict[str, int]:
    """08:00 in `VUMLO_TZ`, and on demand through `POST /jobs/digest`."""
    return await run()


@plugin.job("retry", every=1800)
async def retry() -> dict[str, int]:
    """Runs again, the same day, what the core could not answer. After midnight the daily job takes over."""
    waiting = {k: v for k, v in plugin.state.items("retry").items() if isinstance(v, dict) and v.get("day") == today()}
    for key in set(plugin.state.items("retry")) - waiting.keys():
        plugin.state.delete("retry", key)
    if not waiting:
        return {"retried": 0}
    return {"retried": len(waiting)} | await run(None if "*" in waiting else set(waiting))


app = plugin.app  # uvicorn ungraded-sla-alert.app:app
