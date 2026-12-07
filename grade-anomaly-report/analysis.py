"""The arithmetic of grade-anomaly-report: pure functions, no I/O, no clock.

Grades are compared as percent of their own maximum, so assignments with different scales can be pooled. Every
statistical check needs `Rules.min_grades` grades; below that only the facts and the late-grading check run, because
three grades cannot make an "outlier".
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from vumlo_plugins import clock

MODZ_FACTOR = 0.6745  # Iglewicz and Hoaglin: M = 0.6745 (x - median) / MAD
MEAN_AD_FACTOR = 1.253314  # when MAD is 0 (more than half the grades equal): M = (x - median) / (1.253314 MeanAD)
EPSILON = 1e-9
MIN_PILE = 3  # fewer grades at zero or at the maximum are never a "pile-up", whatever the share
LEVEL_ORDER = ("info", "ok", "warn", "alert")


@dataclass(frozen=True)
class Rules:
    z_threshold: float = 3.5
    min_grades: int = 8
    pile_up_percent: float = 30.0
    identical_percent: float = 80.0
    late_days: float = 14.0

    @classmethod
    def from_settings(cls, values: dict[str, Any]) -> Rules:
        """The settings of a course; a value that is missing or senseless falls back to the default."""
        d = cls()

        def number(name: str, default: float, low: float, high: float) -> float:
            try:
                x = float(values.get(name, default))
            except (TypeError, ValueError):
                return default
            return x if math.isfinite(x) and low <= x <= high else default

        return cls(
            z_threshold=number("z_threshold", d.z_threshold, 1, 10),
            min_grades=int(number("min_grades", d.min_grades, 3, 1000)),
            pile_up_percent=number("pile_up_percent", d.pile_up_percent, 5, 100),
            identical_percent=number("identical_percent", d.identical_percent, 30, 100),
            late_days=number("late_grading_days", d.late_days, 1, 365),
        )


@dataclass(frozen=True)
class Entry:
    """One published grade with a number: `score` of `max_points`, as percent in `value`."""
    student_id: str
    score: float
    max_points: float
    published_at: datetime | None

    @property
    def value(self) -> float:
        return self.score / self.max_points * 100

    @property
    def at_ceiling(self) -> bool:
        return self.score >= self.max_points

    @property
    def at_floor(self) -> bool:
        return self.score == 0


@dataclass(frozen=True)
class Stats:
    n: int
    mean: float
    median: float
    stdev: float
    minimum: float
    maximum: float


@dataclass(frozen=True)
class Outlier:
    student_id: str
    value: float
    direction: str  # "low" | "high"
    z: float


@dataclass(frozen=True)
class Late:
    student_id: str
    days: float


@dataclass(frozen=True)
class Analysis:
    graded: int
    ungraded: int  # published without a score (excused, withdrawn)
    invalid: int  # a score or a maximum that is not a usable number
    stats: Stats | None
    analysed: bool  # enough grades for the statistical checks
    outliers: tuple[Outlier, ...]
    identical: tuple[float, int] | None  # (percent, how many students)
    floor: int  # grades at zero
    ceiling: int  # grades at the maximum
    floor_flag: bool
    ceiling_flag: bool
    late: tuple[Late, ...]
    flags: tuple[str, ...]  # "outliers", "identical", "floor", "ceiling", "late"
    level: str


# ---- reading the core's rows ---------------------------------------------------------------------------------


def parse_number(raw: Any) -> float | None:
    """A non-negative finite number from a decimal string (the core's `"7.50"`) or a JSON number; else `None`."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        number = Decimal(str(raw).strip())
        if not number.is_finite():
            return None
        value = float(number)
    except (InvalidOperation, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def parse_time(raw: Any) -> datetime | None:
    try:
        return clock.parse_time(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def collect(grades: list[dict[str, Any]], fallback_max: Any = None) -> tuple[list[Entry], int, int]:
    """`(entries, ungraded, invalid)` from the rows of `GET /plugin-api/grades`. A student has one grade per
    assignment; if a row repeats, the latest publication wins."""
    latest: dict[str, tuple[float, Entry | None, str]] = {}
    for row in grades:
        student = row.get("student_id") if isinstance(row, dict) else None
        if not isinstance(student, str) or not student:
            latest[f"?{len(latest)}"] = (0.0, None, "invalid")  # no student to key on: counted, never merged
            continue
        published = parse_time(row.get("published_at"))
        stamp = published.timestamp() if published else float("-inf")
        if row.get("score") is None:
            kind, entry = "ungraded", None
        else:
            score = parse_number(row.get("score"))
            top = parse_number(row.get("max_points"))
            if top is None:
                top = parse_number(fallback_max)
            if score is None or not top or top <= 0:
                kind, entry = "invalid", None
            else:
                kind, entry = "ok", Entry(student, score, top, published)
        old = latest.get(student)
        if old is None or stamp >= old[0]:
            latest[student] = (stamp, entry, kind)
    entries = [e for _, e, _ in latest.values() if e is not None]
    return (entries, sum(k == "ungraded" for _, _, k in latest.values()),
            sum(k == "invalid" for _, _, k in latest.values()))


# ---- statistics ----------------------------------------------------------------------------------------------


def describe(values: list[float]) -> Stats | None:
    if not values:
        return None
    return Stats(len(values), math.fsum(values) / len(values), statistics.median(values),
                 statistics.stdev(values) if len(values) > 1 else 0.0, min(values), max(values))


def modified_z(values: list[float]) -> list[float]:
    """Robust z-scores: from the median and the MAD, so one huge value does not hide itself by raising the mean.
    Where more than half the values are equal (MAD 0) the mean absolute deviation stands in; with all equal: 0."""
    n = len(values)
    if n < 3:
        return [0.0] * n
    median = statistics.median(values)
    deviations = [abs(v - median) for v in values]
    mad = statistics.median(deviations)
    if mad > EPSILON:
        return [MODZ_FACTOR * (v - median) / mad for v in values]
    mean_ad = math.fsum(deviations) / n
    if mean_ad > EPSILON:
        return [(v - median) / (MEAN_AD_FACTOR * mean_ad) for v in values]
    return [0.0] * n


def iqr_fences(values: list[float], k: float = 1.5) -> tuple[float, float] | None:
    """Tukey's fences, or `None` when there are under four values or no spread between the quartiles (then every
    value that differs would be "an outlier", which says nothing)."""
    if len(values) < 4:
        return None
    q1, _, q3 = statistics.quantiles(values, n=4, method="inclusive")
    spread = q3 - q1
    return None if spread <= EPSILON else (q1 - k * spread, q3 + k * spread)


# ---- one assignment ------------------------------------------------------------------------------------------


def analyse(entries: list[Entry], rules: Rules, *, ungraded: int = 0, invalid: int = 0,
            due_at: datetime | None = None) -> Analysis:
    n = len(entries)
    values = [e.value for e in entries]
    analysed = n >= rules.min_grades
    floor = sum(e.at_floor for e in entries)
    ceiling = sum(e.at_ceiling for e in entries)
    floor_flag = analysed and floor >= MIN_PILE and floor / n * 100 >= rules.pile_up_percent
    ceiling_flag = analysed and ceiling >= MIN_PILE and ceiling / n * 100 >= rules.pile_up_percent

    outliers: list[Outlier] = []
    identical = None
    if analysed:
        for entry, z in zip(entries, modified_z(values)):
            if abs(z) > rules.z_threshold:
                outliers.append(Outlier(entry.student_id, entry.value, "high" if z > 0 else "low", z))
        outliers.sort(key=lambda o: (-abs(o.z), o.student_id))
        # A pile at zero or at the maximum has its own flag; "identical" is about any other value everyone shares.
        inside = Counter(e.value for e in entries if not (e.at_floor or e.at_ceiling))
        if inside:
            top, count = min(inside.items(), key=lambda kv: (-kv[1], kv[0]))
            if count >= MIN_PILE and count / n * 100 >= rules.identical_percent:
                identical = (top, count)

    late = []
    if due_at is not None:
        for entry in entries:
            if entry.published_at is not None:
                days = (entry.published_at - due_at).total_seconds() / 86400
                if days > rules.late_days:
                    late.append(Late(entry.student_id, days))
        late.sort(key=lambda x: (-x.days, x.student_id))

    flags = tuple(code for code, on in (
        ("outliers", bool(outliers)), ("identical", identical is not None), ("floor", floor_flag),
        ("ceiling", ceiling_flag), ("late", bool(late))) if on)
    if identical is not None:
        level = "alert"
    elif flags:
        level = "warn"
    elif n == 0 or not analysed:
        level = "info"
    else:
        level = "ok"
    return Analysis(n, ungraded, invalid, describe(values), analysed, tuple(outliers), identical, floor, ceiling,
                    floor_flag, ceiling_flag, tuple(late), flags, level)


# ---- the whole course ----------------------------------------------------------------------------------------


def student_means(by_assignment: dict[str, list[Entry]]) -> dict[str, float]:
    """The average percent of each student over the assignments they were graded in."""
    sums: dict[str, list[float]] = {}
    for entries in by_assignment.values():
        for entry in entries:
            sums.setdefault(entry.student_id, []).append(entry.value)
    return {student: math.fsum(v) / len(v) for student, v in sums.items()}


def course_outliers(means: dict[str, float], rules: Rules) -> list[Outlier]:
    """Students whose course average lies outside Tukey's fences (needs `min_grades` students, at least four)."""
    if len(means) < max(rules.min_grades, 4):
        return []
    fences = iqr_fences(list(means.values()))
    if fences is None:
        return []
    low, high = fences
    middle = statistics.median(means.values())
    found = [Outlier(s, v, "low" if v < low else "high", 0.0) for s, v in means.items() if v < low or v > high]
    found.sort(key=lambda o: (-abs(o.value - middle), o.student_id))
    return found


def worst(levels: list[str]) -> str:
    return max(levels, key=LEVEL_ORDER.index, default="info")
