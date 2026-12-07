"""The risk rule of at-risk-students, as pure functions: core rows in, one `StudentRisk` per student out. No I/O, no clock
(`now` is a parameter), so every branch is a unit test.

What is counted, per student, over the published assignments of a course:

* missing: the assignment is past its deadline and the student has neither a submitted attempt nor a published grade
  (a teacher who grades work by hand has handled it);
* late: the student's first submitted attempt at an assignment was late (the core's `is_late`);
* average: the mean percent (score / maximum points * 100) of the published grades that have a number;
* trend: the mean of the latest grades minus the mean of the grades before them (needs four grades).

The level is the strongest signal: `high` when a count or the average crosses its high threshold, `medium` when it
crosses the medium one or the trend falls by `trend_drop` points or more, else `low`. The same words are shown to the
teacher by `Rules.describe()`, so the report never hides why a student is on the list.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from vumlo_plugins import clock

LEVELS = ("low", "medium", "high")
MAX_TREND_WINDOW = 3
MIN_GRADES_FOR_TREND = 4


@dataclass(frozen=True)
class Rules:
    missing_medium: int = 2
    missing_high: int = 4
    late_medium: int = 3
    late_high: int = 6
    average_medium: float = 70.0
    average_high: float = 50.0
    trend_drop: float = 15.0
    min_graded: int = 2
    digest_enabled: bool = True

    @classmethod
    def from_settings(cls, values: dict[str, Any]) -> Rules:
        """The settings of a course. A value of the wrong kind falls back to the default (the SDK already ignores
        values that break the manifest), and thresholds that contradict each other are pulled together so that
        `high` is never gentler than `medium`."""
        d = cls()

        def number(key: str, default: float) -> float:
            v = values.get(key)
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else default

        missing_high = int(number("missing_high", d.missing_high))
        late_high = int(number("late_high", d.late_high))
        average_medium = number("average_medium", d.average_medium)
        flag = values.get("digest_enabled")
        return cls(
            missing_medium=min(int(number("missing_medium", d.missing_medium)), missing_high),
            missing_high=missing_high,
            late_medium=min(int(number("late_medium", d.late_medium)), late_high),
            late_high=late_high,
            average_medium=average_medium,
            average_high=min(number("average_high", d.average_high), average_medium),
            trend_drop=number("trend_drop", d.trend_drop),
            min_graded=max(1, int(number("min_graded", d.min_graded))),
            digest_enabled=flag if isinstance(flag, bool) else d.digest_enabled,
        )

    def describe(self) -> tuple[str, str]:
        """The rule in words: (high, medium). Shown in the report and in the digest."""
        high = (f"{self.missing_high} or more missing, or {self.late_high} or more late, "
                f"or an average below {self.average_high:g}%")
        medium = (f"{self.missing_medium} or more missing, or {self.late_medium} or more late, "
                  f"or an average below {self.average_medium:g}%, or grades falling by {self.trend_drop:g} points")
        return high + f" (average counts from {self.min_graded} graded)", medium


@dataclass
class StudentRisk:
    student_id: str
    name: str
    missing: int
    late: int
    graded: int
    average: float | None
    trend: float | None
    level: str
    reasons: list[str]


@dataclass(frozen=True)
class Course:
    risks: list[StudentRisk]
    assignments_due: int  # past their deadline: what "missing" is counted over
    assignments_graded: int

    def count(self, level: str) -> int:
        return sum(r.level == level for r in self.risks)


# ---- parsing the core's rows ---------------------------------------------------------------------------------


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return clock.parse_time(value)
    except ValueError:
        return None


def parse_number(value: Any) -> Decimal | None:
    """A decimal text (or a number) from the core; `None` for nothing, junk, NaN or infinity."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def percent(grade: dict[str, Any], fallback_max: Any) -> float | None:
    """score / maximum * 100; `None` when the grade has no number or the maximum is not above zero."""
    score = parse_number(grade.get("score"))
    maximum = parse_number(grade.get("max_points"))
    if maximum is None or maximum <= 0:
        maximum = parse_number(fallback_max)
    if score is None or maximum is None or maximum <= 0:
        return None
    return float(score / maximum * 100)


def trend(percents: list[float]) -> float | None:
    """The mean of the latest `k` grades minus the mean of the `k` before them, `k = min(3, n // 2)`; `None` below four
    grades. `percents` is in the order the grades were published."""
    n = len(percents)
    if n < MIN_GRADES_FOR_TREND:
        return None
    k = min(MAX_TREND_WINDOW, n // 2)
    recent, before = percents[-k:], percents[-2 * k:-k]
    return sum(recent) / k - sum(before) / k


# ---- the rule --------------------------------------------------------------------------------------------------


def judge(missing: int, late: int, graded: int, average: float | None, change: float | None,
          rules: Rules) -> tuple[str, list[str]]:
    """(level, reasons) for one student. Each reason is a short phrase for the "Why" column."""
    level, reasons = 0, []

    def flag(rank: int, why: str) -> None:
        nonlocal level
        level = max(level, rank)
        reasons.append(why)

    if missing >= rules.missing_high:
        flag(2, f"{missing} missing")
    elif missing >= rules.missing_medium:
        flag(1, f"{missing} missing")
    if late >= rules.late_high:
        flag(2, f"{late} late")
    elif late >= rules.late_medium:
        flag(1, f"{late} late")
    if average is not None and graded >= rules.min_graded:
        if average < rules.average_high:
            flag(2, f"average {average:.0f}%")
        elif average < rules.average_medium:
            flag(1, f"average {average:.0f}%")
    if change is not None and change <= -rules.trend_drop:
        flag(1, f"falling {abs(change):.0f} points")
    return LEVELS[level], reasons


def assess(
    roster: dict[str, str], assignments: list[dict[str, Any]], grades: list[dict[str, Any]],
    submissions: dict[str, list[dict[str, Any]]], now: datetime, rules: Rules,
) -> Course:
    """`roster` maps a student's id to the name to show. `assignments` are the published ones of the course;
    `submissions` maps the id of each assignment that is past due to its submitted attempts (an assignment missing
    from it is not counted for "missing" and "late"). Rows about people off the roster or assignments off the list
    are ignored."""
    by_id = {a["id"]: a for a in assignments if isinstance(a.get("id"), str)}
    due: set[str] = set()
    for key, work in by_id.items():
        deadline = parse_time(work.get("due_at"))
        if deadline is not None and deadline <= now and key in submissions:
            due.add(key)

    graded_by: dict[tuple[str, str], dict[str, Any]] = {}
    for row in grades:
        key = (row.get("student_id"), row.get("assignment_id"))
        if key[0] in roster and key[1] in by_id:
            graded_by[key] = row  # one grade per student and assignment; a repeat is the later fact

    first_late: dict[tuple[str, str], tuple[datetime, bool]] = {}
    for work_id in due:
        for sub in submissions[work_id]:
            student, when = sub.get("student_id"), parse_time(sub.get("submitted_at"))
            if student not in roster or when is None:
                continue
            seen = first_late.get((student, work_id))
            if seen is None or when < seen[0]:
                first_late[(student, work_id)] = (when, sub.get("is_late") is True)

    percents: dict[str, list[tuple[datetime, float]]] = {s: [] for s in roster}
    for (student, work_id), row in graded_by.items():
        value = percent(row, by_id[work_id].get("max_points"))
        when = parse_time(row.get("published_at"))
        if value is not None:
            percents[student].append((when or datetime.min.replace(tzinfo=now.tzinfo), value))

    risks = []
    for student, name in roster.items():
        missing = sum(1 for w in due if (student, w) not in graded_by and (student, w) not in first_late)
        late = sum(1 for w in due if first_late.get((student, w), (None, False))[1])
        series = [v for _, v in sorted(percents[student], key=lambda p: p[0])]
        average = sum(series) / len(series) if series else None
        change = trend(series)
        level, reasons = judge(missing, late, len(series), average, change, rules)
        risks.append(StudentRisk(student, name, missing, late, len(series), average, change, level, reasons))

    risks.sort(key=lambda r: (-LEVELS.index(r.level), -r.missing, r.average if r.average is not None else 1e9,
                              r.name.casefold(), r.student_id))
    return Course(risks, len(due), len({w for (_, w) in graded_by}))
