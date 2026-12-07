"""at-risk-students: finds the students of a course who miss deadlines, hand in late or fall behind, writes the staff a
report on the course, and mails the teachers a digest on Monday. The rule is in `analysis.py`, the texts in
`reports.py`; this file reads the core and writes to it. See README.md. Run: `uvicorn at-risk-students.app:app`."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from vumlo_plugins import (CoreError, Forbidden, NotFound, Plugin, RateLimited, ServerError, Unavailable, Unreachable,
                           clock, setting)

from .analysis import Course, Rules, assess, parse_time
from .reports import KEY, MAIL_KIND, course_report, digest, roster_names

plugin = Plugin(
    "at-risk-students", "1.0.0",
    scopes=["assignments:read", "roster:read", "grades:read", "submissions:read", "reports:write", "settings:read",
            "mail:send"],
    settings={
        "missing_medium": setting("number", default=2, minimum=1, maximum=100, scope="course",
                                  description="Medium risk from this many missing submissions (past the deadline, nothing handed in or graded)"),
        "missing_high": setting("number", default=4, minimum=1, maximum=100, scope="course",
                                description="High risk from this many missing submissions"),
        "late_medium": setting("number", default=3, minimum=1, maximum=100, scope="course",
                               description="Medium risk from this many late submissions"),
        "late_high": setting("number", default=6, minimum=1, maximum=100, scope="course",
                             description="High risk from this many late submissions"),
        "average_medium": setting("number", default=70, minimum=0, maximum=100, scope="course",
                                  description="Medium risk when the average grade is below this percent"),
        "average_high": setting("number", default=50, minimum=0, maximum=100, scope="course",
                                description="High risk when the average grade is below this percent"),
        "trend_drop": setting("number", default=15, minimum=1, maximum=100, scope="course",
                              description="Medium risk when recent grades are this many percent points below the ones before"),
        "min_graded": setting("number", default=2, minimum=1, maximum=20, scope="course",
                              description="The average counts only from this many graded assignments"),
        "digest_enabled": setting("boolean", default=True, scope="course",
                                  description="Mail the teachers a weekly digest of students at medium or high risk"),
    },
)

TRANSIENT = (RateLimited, ServerError, Unreachable, Unavailable)  # the core may answer next time
MAX_ATTEMPTS = 12  # one retry every five minutes: after an hour the daily run is what catches up
_running: dict[str, bool] = {}  # course id -> "asked again while a pass was running"


def _uuid(value: Any) -> str | None:
    try:
        return str(UUID(str(value))) if isinstance(value, str) else None
    except ValueError:
        return None


# ---- reading the course ----------------------------------------------------------------------------------------


async def analyse(course_id: str) -> tuple[Course, Rules]:
    """Read the course from the core and judge it. Only reads; safe to repeat."""
    client = plugin.client
    rules = Rules.from_settings(await plugin.config.get(course_id))
    now = clock.now()
    assignments = await client.assignments(course_id)
    members = await client.members(course_id, "student")
    grades = await client.grades(course_id)
    submissions: dict[str, list[dict[str, Any]]] = {}
    kept = []
    for work in assignments:
        deadline = parse_time(work.get("due_at"))
        if deadline is None or deadline > now:
            kept.append(work)  # no deadline, or not yet: nothing can be missing or late, only graded
            continue
        try:
            submissions[work["id"]] = await client.submissions(work["id"])
        except NotFound:  # deleted while we read: leave it out, or every student would be "missing" it
            plugin.log.info("assignment vanished", course_id=course_id)
            continue
        kept.append(work)
    return assess(roster_names(members), kept, grades, submissions, now, rules), rules


async def publish(course_id: str) -> Course:
    course, rules = await analyse(course_id)
    await plugin.client.reports.put("course", course_id, KEY, course_report(course, rules))
    plugin.log.info("report written", course_id=course_id, students=len(course.risks), high=course.count("high"),
                    medium=course.count("medium"))
    return course


# ---- events: mark the course, recompute once for a burst ---------------------------------------------------------


def _mark_dirty(course_id: str) -> None:
    plugin.state.set("dirty", course_id, {"attempts": 0})


def _fail_dirty(course_id: str) -> None:
    attempts = (plugin.state.get("dirty", course_id) or {}).get("attempts", 0) + 1
    if attempts > MAX_ATTEMPTS:
        plugin.state.delete("dirty", course_id)
        plugin.log.warning("giving up until the next event or the daily run", course_id=course_id)
    else:
        plugin.state.set("dirty", course_id, {"attempts": attempts})


async def refresh(course_id: str) -> None:
    """Recompute a course. A bulk grade publication sends one event per student: while a pass runs for a course the
    others only ask for one more, so a class of 500 costs two passes, not 500."""
    if course_id in _running:
        _running[course_id] = True
        return
    _running[course_id] = True
    try:
        while _running[course_id]:
            _running[course_id] = False
            try:
                await publish(course_id)
            except TRANSIENT as error:
                _fail_dirty(course_id)
                plugin.log.warning("the core did not answer, will retry", course_id=course_id, status=error.status)
                return
            except CoreError as error:  # 403, 404, 422: asking again would not help
                plugin.state.delete("dirty", course_id)
                plugin.log.warning("cannot write the report", course_id=course_id, status=error.status)
                return
        plugin.state.delete("dirty", course_id)
    finally:
        del _running[course_id]


async def on_change(event) -> None:
    course_id = _uuid(event.data.get("course_id"))
    if course_id is None:
        plugin.log.warning("event without a course", event_id=event.id, event_type=event.type)
        return
    _mark_dirty(course_id)
    await refresh(course_id)


for _event in ("submission.submitted", "grade.published", "enrollment.changed"):
    plugin.on(_event)(on_change)


# ---- the digest ----------------------------------------------------------------------------------------------------


def week_key(now: datetime) -> str:
    """The ISO week of the local date (`VUMLO_TZ`): the digest is once per such week, whenever it is sent."""
    try:
        zone = ZoneInfo(os.getenv("VUMLO_TZ") or "UTC")
    except (KeyError, ValueError, OSError):
        zone = ZoneInfo("UTC")
    year, week, _ = now.astimezone(zone).isocalendar()
    return f"{year}-W{week:02d}"


async def send_digest(course_id: str) -> str:
    """One course's digest. Returns what happened: sent, nothing (no one at risk), disabled, mail-off, retry."""
    course, rules = await analyse(course_id)
    if not rules.digest_enabled:
        return "disabled"
    mail = digest(course, rules)
    if mail is None:
        return "nothing"
    week = week_key(clock.now())
    try:
        await plugin.client.mail.send(
            kind=MAIL_KIND, course_id=course_id, audience="teachers", subject=mail[0], text=mail[1],
            link_path=f"/courses/{course_id}", dedupe_key=f"at-risk-digest:{course_id}:{week}")
    except Forbidden:
        return "mail-off"  # mail:send not granted for this course
    except Unavailable:
        return "mail-off"  # [mail] not configured in the core
    except (RateLimited, ServerError, Unreachable):
        plugin.state.set("digest_retry", course_id, {"week": week})
        return "retry"
    plugin.state.delete("digest_retry", course_id)
    return "sent"


# ---- jobs --------------------------------------------------------------------------------------------------------


async def course_ids() -> list[str]:
    """Every course the plugin reaches that has an assignment."""
    seen: dict[str, None] = {}
    for work in await plugin.client.assignments():
        if isinstance(work.get("course_id"), str):
            seen[work["course_id"]] = None
    return list(seen)


@plugin.job("daily-refresh", cron="0 6 * * *")
async def daily_refresh() -> dict[str, int]:
    """Every course again: lateness comes with the clock, not with an event."""
    done = failed = 0
    for course_id in await course_ids():
        try:
            await publish(course_id)
            plugin.state.delete("dirty", course_id)
            done += 1
        except CoreError as error:
            failed += 1
            plugin.log.warning("course skipped", course_id=course_id, status=error.status)
    return {"courses": done, "failed": failed}


@plugin.job("weekly-digest", cron="30 6 * * 1")
async def weekly_digest() -> dict[str, Any]:
    """The Monday mail to the teachers of every course. Twice in one week sends once (a dedupe key per week)."""
    counts: dict[str, int] = {}
    for course_id in await course_ids():
        try:
            outcome = await send_digest(course_id)
        except CoreError as error:
            outcome = "failed"
            plugin.log.warning("digest skipped", course_id=course_id, status=error.status)
        counts[outcome] = counts.get(outcome, 0) + 1
    return {"outcomes": counts}


@plugin.job("flush", every=300)
async def flush() -> dict[str, int]:
    """What could not be done because the core was busy: reports to recompute, digests to send again."""
    dirty = list(plugin.state.items("dirty"))
    for course_id in dirty:
        await refresh(course_id)
    week, retried = week_key(clock.now()), 0
    for course_id, item in plugin.state.items("digest_retry").items():
        if item.get("week") != week:
            plugin.state.delete("digest_retry", course_id)  # a new week has its own Monday
            continue
        try:
            await send_digest(course_id)
        except CoreError:
            pass
        retried += 1
    return {"recomputed": len(dirty), "digests_retried": retried}


app = plugin.app  # uvicorn at-risk-students.app:app
