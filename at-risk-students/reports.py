"""The course report and the weekly digest of at-risk-students, built from a `Course` (pure, no I/O). Plain text. A
student appears as the first name and the initial of the surname; the report is for staff, and nothing here is an
address."""

from __future__ import annotations

import unicodedata
from collections import Counter
from typing import Any

from vumlo_plugins import Report

from .analysis import Course, Rules, StudentRisk

KEY = "at-risk"
MAIL_KIND = "at_risk_digest"
TITLE = "Students at risk"
DIGEST_LIST = 25  # names per level in the mail; the course page has the whole table


def _clean(text: Any) -> str:
    return " ".join("".join(" " if unicodedata.category(c) == "Cc" else c for c in str(text or "")).split())


def short_name(member: dict[str, Any]) -> str:
    """"Олена К." from a roster row."""
    name, surname = _clean(member.get("name")), _clean(member.get("surname"))
    return f"{name} {surname[:1].upper()}." if name and surname else name or surname


def roster_names(members: list[dict[str, Any]]) -> dict[str, str]:
    """`student_id -> name to show`. Two people who would read the same get the end of their id added; a person
    with no name is "Student xxxx"."""
    base = {m["user_id"]: short_name(m) for m in members if isinstance(m.get("user_id"), str)}
    taken = Counter(n for n in base.values() if n)
    return {uid: (f"{n} [{uid[-4:]}]" if taken[n] > 1 else n) if n else f"Student {uid[-4:]}"
            for uid, n in base.items()}


def _num(value: float | None, digits: int = 1) -> float | str:
    return "" if value is None else round(value, digits)


def _trend(risk: StudentRisk) -> str:
    if risk.trend is None:
        return ""
    points = round(risk.trend)
    return "0" if points == 0 else f"{points:+d}"


def course_report(course: Course, rules: Rules) -> Report:
    total, high, medium = len(course.risks), course.count("high"), course.count("medium")
    high_rule, medium_rule = rules.describe()
    facts: list[tuple[str, Any]] = [
        ("Students", total), ("High risk", high), ("Medium risk", medium), ("Low risk", course.count("low")),
        ("Assignments past deadline", course.assignments_due), ("Assignments with grades", course.assignments_graded),
        ("High risk if", high_rule), ("Medium risk if", medium_rule),
    ]
    if total == 0:
        return Report.build("No students are enrolled in this course yet.", level="info", title=TITLE, facts=facts)
    if high == 0 and medium == 0:
        summary = f"No student is at risk ({total} checked)."
        if course.assignments_due == 0 and course.assignments_graded == 0:
            summary = f"Nothing to judge yet: no deadline has passed and nothing is graded ({total} enrolled)."
        return Report.build(summary, level="ok", title=TITLE, facts=facts)
    rows = [[r.name, r.level, r.missing, r.late, _num(r.average), _trend(r), "; ".join(r.reasons)]
            for r in course.risks if r.level != "low"]
    parts = [f"{n} at {level} risk" for n, level in ((high, "high"), (medium, "medium")) if n]
    return Report.build(
        f"{' and '.join(parts)} out of {total} student{'s' if total != 1 else ''}.", level="alert" if high else "warn", title=TITLE,
        columns=["Student", "Risk", "Missing", "Late", "Average %", "Trend", "Why"], rows=rows, facts=facts,
        data={"counts": {"students": total, "high": high, "medium": medium}})


def digest(course: Course, rules: Rules) -> tuple[str, str] | None:
    """(subject, text) of the weekly mail, or `None` when no student is at medium or high risk."""
    high, medium = course.count("high"), course.count("medium")
    if not high and not medium:
        return None
    subject = f"Weekly digest: {high} high and {medium} medium risk students"
    lines = ["Weekly digest of students at risk.", "",
             f"{high} high risk and {medium} medium risk out of {len(course.risks)} students.", ""]
    for level, title in (("high", "High risk"), ("medium", "Medium risk")):
        group = [r for r in course.risks if r.level == level]
        if not group:
            continue
        lines.append(f"{title} ({len(group)})")
        lines += [f"- {r.name}: {'; '.join(r.reasons)}" for r in group[:DIGEST_LIST]]
        if len(group) > DIGEST_LIST:
            lines.append(f"- and {len(group) - DIGEST_LIST} more, see the course page")
        lines.append("")
    high_rule, medium_rule = rules.describe()
    lines += ["How this is decided:", f"High risk: {high_rule}.", f"Medium risk: {medium_rule}.", "",
              "The full table is in the Plugin reports of the course page."]
    return subject, "\n".join(lines)
