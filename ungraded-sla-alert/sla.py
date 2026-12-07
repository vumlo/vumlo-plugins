"""The computation of ungraded-sla-alert, free of I/O: which submissions wait too long for a grade, how a report and a
digest read. `app.py` fetches the rows and writes the results; everything here takes plain values, so a test needs no
core. See README.md for the rules."""

from __future__ import annotations

import math
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Any

from vumlo_plugins import Report, clock

DAY = 86400.0
MAX_DIGEST_LINES = 30  # assignments listed in one mail; the rest is counted
REPORT_TITLE = "Waiting for a grade"


@dataclass(frozen=True)
class Waiting:
    """One student's work on one assignment that has no grade: `since` is the first submission after the last grade
    (or the first submission at all), `attempts` how many submissions have come since."""

    student_id: str
    since: datetime
    attempts: int


@dataclass(frozen=True)
class Scan:
    waiting: list[Waiting]  # oldest first
    invalid: int = 0  # rows left out because a field was unusable
    outside: int = 0  # rows left out because the student is not on the roster any more

    @property
    def oldest(self) -> datetime | None:
        return self.waiting[0].since if self.waiting else None


def parse(value: Any) -> datetime | None:
    """An RFC 3339 time from the core, or None for anything else (missing, junk, a number)."""
    if not isinstance(value, str):
        return None
    try:
        return clock.parse_time(value)
    except ValueError:
        return None


def threshold_days(value: Any, default: float = 3.0) -> float:
    """The `days` setting as a positive finite number; anything else is the default."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return default
    return float(value)


def age_days(since: datetime, now: datetime) -> int:
    """Whole days of real elapsed time (a daylight-saving change makes a local day 23 or 25 hours; waiting is not
    counted in local days). Never negative: a submission from the future, after a clock step, has waited 0 days."""
    return max(0, int((now - since).total_seconds() // DAY))


def scan(rows: list[dict[str, Any]], now: datetime, days: float, known: set[str] | None = None) -> Scan:
    """From the submitted attempts of one assignment (`GET /assignments/{id}/submissions`) pick the students whose work
    has waited at least `days`. A student is waiting while some attempt was submitted after their grade was published
    (or no grade is published at all): the grade of a student is one per assignment, `graded_at` on every row.
    `known` is the set of people on the roster, or None when the roster is not available."""
    attempts: dict[str, list[datetime]] = {}
    graded: dict[str, datetime] = {}
    invalid = outside = 0
    for row in rows:
        student = row.get("student_id") if isinstance(row, dict) else None
        submitted = parse(row.get("submitted_at")) if isinstance(row, dict) else None
        raw = row.get("graded_at") if isinstance(row, dict) else None
        grade = parse(raw)
        if not isinstance(student, str) or not student or submitted is None or (raw is not None and grade is None):
            invalid += 1
            continue
        if known is not None and student not in known:
            outside += 1
            continue
        attempts.setdefault(student, []).append(submitted)
        if grade is not None and (student not in graded or grade > graded[student]):
            graded[student] = grade
    limit = timedelta(days=days)
    waiting = []
    for student, times in attempts.items():
        since = [t for t in times if student not in graded or t > graded[student]]
        if since and now - min(since) >= limit:
            waiting.append(Waiting(student, min(since), len(since)))
    waiting.sort(key=lambda w: (w.since, w.student_id))
    return Scan(waiting, invalid, outside)


def level(oldest_age: int | None, days: float) -> str:
    """`ok` nothing waits, `warn` something does, `alert` something has waited twice the limit."""
    if oldest_age is None:
        return "ok"
    return "alert" if oldest_age >= 2 * days else "warn"


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def span(days: float) -> str:
    """"3 days", "1 day", "1.5 days"."""
    return f"{days:g} day" + ("" if days == 1 else "s")


def one_line(text: Any, limit: int = 80) -> str:
    """Control characters out (a mail subject or a table cell must not carry them), cut to `limit`."""
    clean = "".join(" " if unicodedata.category(c) == "Cc" else c for c in str(text)).strip()
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def assignment_report(result: Scan, days: float, now: datetime, zone: tzinfo, name) -> Report:
    """The report on one assignment. `name(student_id)` gives the short display name (staff-only report)."""
    oldest = age_days(result.oldest, now) if result.oldest else None
    waiting = result.waiting
    if not waiting:
        summary = f"No submission has waited {span(days)} for a grade."
    else:
        summary = f"{len(waiting)} waiting {span(days)} or more; the oldest {plural(oldest, 'day')}."
    facts = [("Limit (days)", f"{days:g}"), ("Waiting", len(waiting))]
    if oldest is not None:
        facts.append(("Oldest (days)", oldest))
    if result.invalid:
        facts.append(("Rows left out (unusable)", result.invalid))
    if result.outside:
        facts.append(("Rows left out (not on the roster)", result.outside))
    rows = [[name(w.student_id), w.since.astimezone(zone).date().isoformat(), age_days(w.since, now), w.attempts]
            for w in waiting]
    return Report.build(
        summary, level=level(oldest, days), title=REPORT_TITLE,
        columns=["Student", "Submitted", "Waiting (days)", "Attempts"], rows=rows, facts=facts,
        data={"waiting": len(waiting), "oldest_days": oldest, "limit_days": days})


@dataclass(frozen=True)
class Line:
    title: str
    count: int
    oldest_days: int


def digest(lines: list[Line], days: float) -> tuple[str, str]:
    """(subject, text) of the mail to a course's teachers. Counts only: names stay in the staff-only report, a mail
    travels further than the app does."""
    ordered = sorted(lines, key=lambda l: (-l.oldest_days, -l.count, l.title))
    total = sum(l.count for l in ordered)
    limit = span(days)
    subject = f"Ungraded work: {total} waiting {limit} or more"
    body = [f"{plural(total, 'student submission')} {'has' if total == 1 else 'have'} waited {limit} or more for a "
            f"grade, across {plural(len(ordered), 'assignment')}.", ""]
    for line in ordered[:MAX_DIGEST_LINES]:
        body.append(f"- {one_line(line.title)}: {line.count} waiting, the oldest {plural(line.oldest_days, 'day')}")
    if len(ordered) > MAX_DIGEST_LINES:
        body.append(f"... and {plural(len(ordered) - MAX_DIGEST_LINES, 'more assignment')}.")
    body += ["", "Open the course to see the list for each assignment in its Plugin reports."]
    return subject, "\n".join(body)


def short_name(member: dict[str, Any]) -> str:
    """"Олена К." from a roster row: the first name and the first letter of the surname."""
    name, surname = str(member.get("name") or "").strip(), str(member.get("surname") or "").strip()
    return f"{name} {surname[:1].upper()}." if name and surname else name or surname


def name_lookup(members: list[dict[str, Any]]):
    """`student_id -> display name`. Two people who would read the same get the end of their id added; a person who is
    not on the roster (or when there is no roster) is "Student xxxx"."""
    base = {m["user_id"]: short_name(m) for m in members if isinstance(m.get("user_id"), str)}
    taken = Counter(n for n in base.values() if n)

    def name(student_id: str) -> str:
        shown = base.get(student_id, "")
        if not shown:
            return f"Student {student_id[-4:]}"
        return f"{shown} [{student_id[-4:]}]" if taken[shown] > 1 else shown

    return name
