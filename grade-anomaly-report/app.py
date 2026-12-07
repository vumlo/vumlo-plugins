"""grade-anomaly-report: when grades are published, look for what a teacher should double-check (outliers, one grade
for everybody, piles at zero or at the maximum, grades published long after the deadline) and write a report on the
assignment and one on the course. See README.md. Run: `uvicorn grade-anomaly-report.app:app`."""

from __future__ import annotations

from collections import Counter
from typing import Any
from uuid import UUID

from vumlo_plugins import (CoreError, Forbidden, Plugin, RateLimited, ServerError, Unavailable, Unreachable, setting)

from .analysis import (Analysis, Entry, Rules, analyse, collect, course_outliers, parse_time, student_means)
from .reports import KEY, CourseRow, assignment_report, course_report

plugin = Plugin(
    "grade-anomaly-report", "1.0.0",
    scopes=["grades:read", "assignments:read", "roster:read", "reports:write", "settings:read"],
    settings={
        "z_threshold": setting("number", default=3.5, minimum=1, maximum=10, scope="course",
                               description="A grade is an outlier above this modified z-score (3.5 is the usual choice)"),
        "min_grades": setting("number", default=8, minimum=3, maximum=1000, scope="course",
                              description="Statistical checks need at least this many numeric grades"),
        "pile_up_percent": setting("number", default=30, minimum=5, maximum=100, scope="course",
                                   description="Flag when this share of the grades is at zero or at the maximum"),
        "identical_percent": setting("number", default=80, minimum=30, maximum=100, scope="course",
                                     description="Flag when this share of the grades is one and the same"),
        "late_grading_days": setting("number", default=14, minimum=1, maximum=365, scope="course",
                                     description="Flag grades published more than this many days after the deadline"),
    },
)

TRANSIENT = (RateLimited, ServerError, Unreachable, Unavailable)  # the core may answer next time
MAX_ATTEMPTS = 12  # of retries, one every 15 minutes: after three hours a later grade event starts it again
_queue: dict[str, set[str]] = {}  # course id -> assignments to recompute; a pass already running takes new ones


# ---- names ---------------------------------------------------------------------------------------------------


def short_name(member: dict[str, Any]) -> str:
    """"Олена К." from a roster row: the first name and the first letter of the surname."""
    name, surname = str(member.get("name") or "").strip(), str(member.get("surname") or "").strip()
    if name and surname:
        return f"{name} {surname[:1].upper()}."
    return name or surname


def name_lookup(members: list[dict[str, Any]]):
    """`student_id -> display name`. Two people who would read the same get the end of their id added; a person who
    is not on the roster any more is "Student xxxx"."""
    base = {m["user_id"]: short_name(m) for m in members if isinstance(m.get("user_id"), str)}
    taken = Counter(n for n in base.values() if n)

    def name(student_id: str) -> str:
        shown = base.get(student_id, "")
        if not shown:
            return f"Student {student_id[-4:]}"
        return f"{shown} [{student_id[-4:]}]" if taken[shown] > 1 else shown

    return name


# ---- the work ------------------------------------------------------------------------------------------------


async def compute(course_id: str, assignment_ids: set[str]) -> None:
    """Read the course, write the report of each wanted assignment and the one of the course. Safe to repeat: the
    same key replaces the same report."""
    client = plugin.client
    rules = Rules.from_settings(await plugin.config.get(course_id))
    assignments = {a["id"]: a for a in await client.assignments(course_id)}
    grades = await client.grades(course_id)
    try:
        members = await client.members(course_id)
    except Forbidden:  # roster not granted: the reports still work, with anonymous names
        members = []
    name = name_lookup(members)

    by_assignment: dict[str, list[dict[str, Any]]] = {}
    for row in grades:
        by_assignment.setdefault(row.get("assignment_id"), []).append(row)

    entries: dict[str, list[Entry]] = {}
    analyses: dict[str, Analysis] = {}
    for assignment_id, assignment in assignments.items():
        published = by_assignment.get(assignment_id)
        if not published:
            continue
        found, ungraded, invalid = collect(published, assignment.get("max_points"))
        entries[assignment_id] = found
        analyses[assignment_id] = analyse(found, rules, ungraded=ungraded, invalid=invalid,
                                          due_at=parse_time(assignment.get("due_at")))

    for assignment_id in assignment_ids & assignments.keys():
        analysis = analyses.get(assignment_id) or analyse([], rules)
        report = assignment_report(analysis, rules, entries.get(assignment_id, []), name)
        await client.reports.put("assignment", assignment_id, KEY, report)

    means = student_means(entries)
    table = [CourseRow(assignments[i]["title"], a) for i, a in analyses.items() if a.graded]
    pooled = [e.value for found in entries.values() for e in found]
    await client.reports.put("course", course_id, KEY,
                             course_report(table, means, course_outliers(means, rules), rules, name, pooled))
    plugin.log.info("reports written", course_id=course_id, assignments=len(assignment_ids & assignments.keys()),
                    grades=len(pooled))


def _pending_key(course_id: str, assignment_id: str) -> str:
    return f"{course_id}:{assignment_id}"


def _retry_later(course_id: str, assignment_id: str) -> None:
    key = _pending_key(course_id, assignment_id)
    attempts = (plugin.state.get("pending", key) or {}).get("attempts", 0) + 1
    if attempts > MAX_ATTEMPTS:
        plugin.state.delete("pending", key)
        plugin.log.warning("giving up until the next grade event", course_id=course_id, assignment_id=assignment_id)
    else:
        plugin.state.set("pending", key, {"course_id": course_id, "assignment_id": assignment_id,
                                          "attempts": attempts})


async def refresh(course_id: str, assignment_id: str) -> None:
    """Recompute after a grade. A bulk publication sends one event per student: while a pass runs for a course, the
    others only add their assignment to it, so a class of 500 costs two reads of the course, not 500."""
    queue = _queue.get(course_id)
    if queue is not None:
        queue.add(assignment_id)
        return
    queue = _queue[course_id] = {assignment_id}
    try:
        while queue:
            batch = set(queue)
            queue.clear()
            try:
                await compute(course_id, batch)
            except TRANSIENT as error:
                for item in batch:
                    _retry_later(course_id, item)
                plugin.log.warning("the core did not answer, will retry", course_id=course_id, status=error.status)
            except CoreError as error:  # 403, 404, 422: asking again would not help
                plugin.log.warning("cannot write the reports", course_id=course_id, status=error.status)
                for item in batch:
                    plugin.state.delete("pending", _pending_key(course_id, item))
            else:
                for item in batch:
                    plugin.state.delete("pending", _pending_key(course_id, item))
    finally:
        del _queue[course_id]


def _uuid(value: Any) -> str | None:
    try:
        return str(UUID(str(value))) if isinstance(value, str) else None
    except ValueError:
        return None


@plugin.on("grade.published")
async def grade_published(event) -> None:
    course_id, assignment_id = _uuid(event.data.get("course_id")), _uuid(event.data.get("assignment_id"))
    if course_id is None or assignment_id is None:
        plugin.log.warning("grade event without a course or an assignment", event_id=event.id)
        return
    await refresh(course_id, assignment_id)


@plugin.job("retry-pending", every=900)
async def retry_pending() -> dict[str, int]:
    """Runs again what could not be written because the core was busy or down."""
    waiting = plugin.state.items("pending")
    for item in waiting.values():
        await refresh(item["course_id"], item["assignment_id"])
    return {"retried": len(waiting), "still_pending": len(plugin.state.items("pending"))}


app = plugin.app  # uvicorn grade-anomaly-report.app:app
