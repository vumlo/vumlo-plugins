"""Pure computation of new-submission-notify: what a mail says, how a digest is laid out, which pending entries are
worth keeping. No I/O and no clock reads (the caller passes the time), so every branch is tested without a core."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MODES = ("immediate", "hourly_digest")
DEFAULT_MODE = "immediate"
LANGUAGES = ("en", "uk")
MAX_TITLE = 120  # of an assignment title anywhere in a mail
MAX_SUBJECT_TITLE = 100
MAX_NAME = 80
MAX_ASSIGNMENTS = 10  # assignments listed in one digest; the rest are counted
MAX_PER_ASSIGNMENT = 8  # students listed under one assignment; the rest are counted
MAX_DIGEST = 500  # entries one digest takes; the rest waits for the next run
MAX_AGE = 3 * 24 * 3600  # a submission the core will not let us announce for this long is given up

TEXTS = {
    "en": {
        "subject": "New submission: {title}",
        "digest_subject": "New submissions: {n}",
        "title": "New submission", "student": "Student", "submitted": "Submitted", "deadline": "Deadline",
        "attempt": "Attempt", "late": "Late", "late_word": "late", "attempt_word": "attempt {n}",
        "yes": "yes", "unknown": "a student", "no_title": "an assignment",
        "digest_head": "New submissions since the last digest: {n}",
        "more": "… and {k} more", "others": "In {a} other assignments: {k}",
    },
    "uk": {
        "subject": "Нова робота: {title}",
        "digest_subject": "Нові роботи: {n}",
        "title": "Нова робота", "student": "Студент(ка)", "submitted": "Подано", "deadline": "Термін здачі",
        "attempt": "Спроба", "late": "Із запізненням", "late_word": "із запізненням", "attempt_word": "спроба {n}",
        "yes": "так", "unknown": "невідомо", "no_title": "завдання",
        "digest_head": "Нові роботи від минулої добірки: {n}",
        "more": "… ще {k}", "others": "В інших завданнях ({a}): {k}",
    },
}

_BIDI = dict.fromkeys(list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A)))
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Settings:
    mode: str = DEFAULT_MODE
    language: str = "en"
    timezone: str = "UTC"


def read_settings(values: dict[str, Any]) -> Settings:
    """The plugin's settings from what `plugin.config.get` returned; a value that is not usable is the default."""
    mode, language, zone = values.get("mode"), values.get("language"), values.get("timezone")
    return Settings(
        mode=mode if mode in MODES else DEFAULT_MODE,
        language=language if language in LANGUAGES else "en",
        timezone=zone.strip() if isinstance(zone, str) and zone.strip() else "UTC",
    )


def clean(text: Any, limit: int) -> str:
    """One line of plain text: no control or bidi-override characters, whitespace collapsed, at most `limit` characters."""
    if not isinstance(text, str):
        return ""
    text = "".join(" " if unicodedata.category(c) == "Cc" else c for c in text.translate(_BIDI))
    text = _SPACE.sub(" ", unicodedata.normalize("NFC", text)).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def person_name(member: dict[str, Any]) -> str:
    return clean(f"{member.get('name') or ''} {member.get('surname') or ''}", MAX_NAME)


def uuid_or_none(value: Any) -> str | None:
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        return None


def parse_event(data: Any) -> dict[str, str] | None:
    """The four ids an event carries, or `None` when any is missing or not a UUID."""
    if not isinstance(data, dict):
        return None
    ids = {k: uuid_or_none(data.get(k)) for k in ("submission_id", "course_id", "assignment_id", "student_id")}
    return None if None in ids.values() else ids  # type: ignore[return-value]


def entry_is_valid(entry: Any) -> bool:
    return (isinstance(entry, dict) and entry.get("mode") in MODES and isinstance(entry.get("at"), int)
            and all(uuid_or_none(entry.get(k)) for k in ("course_id", "assignment_id", "student_id")))


def is_expired(entry: dict[str, Any], now_ts: int) -> bool:
    return now_ts - entry["at"] > MAX_AGE


def zone_of(name: str) -> tuple[ZoneInfo | None, bool]:
    """The zone for a name; the flag says whether the name was good (UTC is used when not)."""
    try:
        return ZoneInfo(name.strip()), True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None, False


def local_time(moment: datetime | None, zone_name: str) -> str:
    """`2026-03-29 04:30 (Europe/Kyiv, UTC+03:00)`: the wall clock of the zone at that instant with the offset that
    holds on that day, so the two sides of a clock change read differently. An unusable zone name shows UTC."""
    if moment is None:
        return ""
    zone, good = zone_of(zone_name)
    local = moment.astimezone(zone or UTC)
    minutes = int((local.utcoffset() or timedelta(0)).total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    label = zone_name.strip() if good else "UTC"
    return f"{local:%Y-%m-%d %H:%M} ({label}, UTC{sign}{hours:02d}:{rest:02d})"


@dataclass(frozen=True)
class Line:
    student: str  # "" when the roster does not know the person
    when: datetime | None
    late: bool = False
    attempt: int = 1


@dataclass
class Group:
    title: str
    total: int  # all submissions of the assignment in this digest; `lines` is the part that is listed
    lines: list[Line] = field(default_factory=list)


def _tail(language: str, line: Line, zone: str) -> str:
    words = TEXTS.get(language, TEXTS["en"])
    parts = [local_time(line.when, zone)] if line.when else []
    if line.late:
        parts.append(words["late_word"])
    if line.attempt > 1:
        parts.append(words["attempt_word"].format(n=line.attempt))
    return ", ".join(parts)


def single_mail(language: str, zone: str, line: Line, title: str, due: datetime | None) -> tuple[str, str]:
    """The subject and the plain text for one submission. The core adds the link and the footer."""
    words = TEXTS.get(language, TEXTS["en"])
    title = clean(title, MAX_TITLE) or words["no_title"]
    rows = [f"{words['title']}: {title}", f"{words['student']}: {line.student or words['unknown']}"]
    if line.when:
        rows.append(f"{words['submitted']}: {local_time(line.when, zone)}")
    if due:
        rows.append(f"{words['deadline']}: {local_time(due, zone)}")
    if line.attempt > 1:
        rows.append(f"{words['attempt']}: {line.attempt}")
    if line.late:
        rows.append(f"{words['late']}: {words['yes']}")
    return words["subject"].format(title=clean(title, MAX_SUBJECT_TITLE)), "\n".join(rows)


def digest_mail(language: str, zone: str, groups: list[Group], hidden_assignments: int = 0,
                hidden_submissions: int = 0) -> tuple[str, str]:
    """One mail for the submissions of an hour: a block per assignment, students under it, the rest counted."""
    words = TEXTS.get(language, TEXTS["en"])
    n = sum(g.total for g in groups) + hidden_submissions
    rows = [words["digest_head"].format(n=n)]
    for group in groups:
        rows += ["", f"{clean(group.title, MAX_TITLE) or words['no_title']} ({group.total})"]
        for line in group.lines:
            tail = _tail(language, line, zone)
            rows.append(f"- {line.student or words['unknown']}" + (f" — {tail}" if tail else ""))
        if group.total > len(group.lines):
            rows.append("- " + words["more"].format(k=group.total - len(group.lines)))
    if hidden_submissions:
        rows += ["", words["others"].format(a=hidden_assignments, k=hidden_submissions)]
    return words["digest_subject"].format(n=n), "\n".join(rows)


@dataclass
class Plan:
    groups: list[tuple[str, list[str], list[str]]]  # (assignment id, all submission ids, ids to list)
    hidden_assignments: int
    hidden_submissions: int


def plan_digest(entries: list[tuple[str, dict[str, Any]]]) -> Plan:
    """Lays the pending entries `(submission id, entry)` of one course out: the busiest MAX_ASSIGNMENTS assignments
    get a block, each lists the first MAX_PER_ASSIGNMENT submissions in arrival order; everything else is counted."""
    by_assignment: dict[str, list[tuple[int, str]]] = {}
    for sid, entry in entries:
        by_assignment.setdefault(entry["assignment_id"], []).append((entry["at"], sid))
    ranked = sorted(by_assignment.items(), key=lambda kv: (-len(kv[1]), min(kv[1]), kv[0]))
    groups = []
    for assignment_id, items in ranked[:MAX_ASSIGNMENTS]:
        ids = [sid for _, sid in sorted(items)]
        groups.append((assignment_id, ids, ids[:MAX_PER_ASSIGNMENT]))
    rest = ranked[MAX_ASSIGNMENTS:]
    return Plan(groups, len(rest), sum(len(items) for _, items in rest))


def digest_key(submission_ids: list[str]) -> str:
    """The same set of submissions is the same mail to the core, so a rerun after a lost answer sends nothing twice.
    Fits the core's 100 characters."""
    return "digest:" + hashlib.sha256("\n".join(sorted(submission_ids)).encode()).hexdigest()[:32]
