"""The two reports of grade-anomaly-report, built from an `Analysis`: pure, no I/O. Plain text for the web panel
(display convention v1, `Report.build`). Students appear by first name and the initial of the surname only; the
reports are for staff, and carry no address."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from vumlo_plugins import Report

from .analysis import Analysis, Entry, Outlier, Rules, Stats, describe, worst

KEY = "grade-anomalies"
MAX_TABLE_ROWS = 1000  # the SDK shows 200 and says how many it left out; this only bounds the work on a huge class

SHORT_FLAGS = {"outliers": "outliers", "identical": "identical grades", "floor": "pile-up at zero",
               "ceiling": "pile-up at the maximum", "late": "late grading"}


def fmt(x: float) -> str:
    return f"{x:.1f}"


def pct(x: float) -> str:
    return f"{x:.1f}%"


def _days(rules: Rules) -> str:
    return f"{rules.late_days:g}"


def phrases(a: Analysis, rules: Rules) -> list[str]:
    """What was found, one phrase per flag, in the words of the summary."""
    found = []
    if a.outliers:
        low = sum(o.direction == "low" for o in a.outliers)
        found.append(f"{len(a.outliers)} outlier{'s' if len(a.outliers) != 1 else ''} "
                     f"({low} low, {len(a.outliers) - low} high)")
    if a.identical:
        found.append(f"{a.identical[1]} of {a.graded} students share one grade ({pct(a.identical[0])})")
    if a.floor_flag:
        found.append(f"{a.floor} grades at zero")
    if a.ceiling_flag:
        found.append(f"{a.ceiling} grades at the maximum")
    if a.late:
        found.append(f"{len(a.late)} graded more than {_days(rules)} days after the deadline")
    return found


def _stat_facts(stats: Stats | None) -> list[tuple[str, str]]:
    if stats is None:
        return []
    return [("Mean", pct(stats.mean)), ("Median", pct(stats.median)), ("Standard deviation", fmt(stats.stdev)),
            ("Lowest", pct(stats.minimum)), ("Highest", pct(stats.maximum))]


def assignment_report(a: Analysis, rules: Rules, entries: list[Entry], name: Callable[[str], str]) -> Report:
    found = phrases(a, rules)
    if a.graded == 0:
        summary = "No numeric grades are published yet."
        if a.ungraded:
            summary += f" {a.ungraded} published without a score."
    elif found:
        summary = f"Anomalies in {a.graded} grades: " + "; ".join(found) + "."
    elif a.analysed:
        summary = f"No anomalies in {a.graded} grades."
    else:
        summary = f"{a.graded} grades: too few for the statistical checks (at least {rules.min_grades} are needed)."

    by_student = {e.student_id: e for e in entries}
    why: dict[str, list[str]] = {}
    for o in a.outliers[:MAX_TABLE_ROWS]:
        why.setdefault(o.student_id, []).append(f"{o.direction} outlier (z {o.z:+.1f})")
    for late in a.late[:MAX_TABLE_ROWS]:
        why.setdefault(late.student_id, []).append(f"graded {late.days:.1f} days after the deadline")
    rows = []
    for student, reasons in list(why.items())[:MAX_TABLE_ROWS]:
        entry = by_student[student]
        rows.append([name(student), round(entry.score, 2), round(entry.value, 1), "; ".join(reasons)])

    facts: list[tuple[str, str]] = [("Graded", str(a.graded))]
    if a.ungraded:
        facts.append(("Published without a score", str(a.ungraded)))
    if a.invalid:
        facts.append(("Unusable scores", str(a.invalid)))
    facts += _stat_facts(a.stats)
    if a.analysed:
        facts.append(("Outlier rule", f"modified z-score above {rules.z_threshold:g}"))
        facts.append(("At zero", str(a.floor)))
        facts.append(("At the maximum", str(a.ceiling)))
    data = {"counts": {"graded": a.graded, "ungraded": a.ungraded, "invalid": a.invalid,
                       "outliers": len(a.outliers), "late": len(a.late), "at_zero": a.floor, "at_maximum": a.ceiling},
            "flags": list(a.flags), "analysed": a.analysed}
    return Report.build(summary, level=a.level, title="Grade anomalies",
                        columns=["Student", "Points", "Percent", "Why"] if rows else None,
                        rows=rows or None, facts=facts, data=data)


# ---- the course ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CourseRow:
    title: str
    analysis: Analysis


def short_flags(a: Analysis) -> str:
    parts = []
    for flag in a.flags:
        count = {"outliers": len(a.outliers), "late": len(a.late)}.get(flag)
        parts.append(SHORT_FLAGS[flag] + (f" ({count})" if count else ""))
    return ", ".join(parts)


def course_report(rows: list[CourseRow], means: dict[str, float], students: list[Outlier], rules: Rules,
                  name: Callable[[str], str], pooled: list[float]) -> Report:
    flagged = [r for r in rows if r.analysis.flags]
    total_graded = sum(r.analysis.graded for r in rows)
    if not rows:
        summary = "No numeric grades are published in this course yet."
    else:
        summary = f"{len(flagged)} of {len(rows)} assignments with grades show anomalies"
        if students:
            summary += f"; {len(students)} student{'s stand' if len(students) != 1 else ' stands'} " \
                       "out from the course average"
        summary += "."
    level = worst([r.analysis.level for r in rows] + (["warn"] if students else []))
    order = sorted(rows, key=lambda r: (-(2 if r.analysis.level == "alert" else 1 if r.analysis.flags else 0),
                                        r.title.casefold()))
    table = [[r.title, r.analysis.graded,
              round(r.analysis.stats.mean, 1) if r.analysis.stats else "",
              round(r.analysis.stats.median, 1) if r.analysis.stats else "",
              short_flags(r.analysis) or "-"] for r in order[:MAX_TABLE_ROWS]]
    stats = describe(pooled)
    facts: list[tuple[str, str]] = [("Assignments with grades", str(len(rows))),
                                    ("Assignments with anomalies", str(len(flagged))),
                                    ("Grades", str(total_graded)), ("Students graded", str(len(means)))]
    facts += _stat_facts(stats)[:3]
    if students:
        facts.append(("Course-average rule", "outside 1.5 x IQR of the quartiles"))
    for direction, label in (("low", "Low course average"), ("high", "High course average")):
        for o in [s for s in students if s.direction == direction][:4]:
            facts.append((label, f"{name(o.student_id)} ({pct(o.value)})"))
    data = {"counts": {"assignments": len(rows), "flagged": len(flagged), "grades": total_graded,
                       "students": len(means), "student_outliers": len(students)},
            "flagged_assignments": len(flagged)}
    return Report.build(summary, level=level if rows else "info", title="Grade anomalies in the course",
                        columns=["Assignment", "Graded", "Mean %", "Median %", "Flags"], rows=table,
                        facts=facts, data=data)
