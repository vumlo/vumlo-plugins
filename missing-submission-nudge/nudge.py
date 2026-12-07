"""Pure computation of missing-submission-nudge: who is reminded, of what, with which words. No I/O, no clock reads
(the caller passes `now`), so every branch is tested without a core."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from vumlo_plugins import clock

DEFAULT_HOURS = 24
MIN_HOURS = 1
MAX_HOURS = 336  # two weeks: a longer lead stops being a reminder
LANGUAGES = ("en", "uk")
MAX_TITLE_IN_SUBJECT = 120

TEXTS = {
    "en": {
        "subject": "Reminder: {title} is due {when}",
        "hello": "Hello {name},",
        "hello_anonymous": "Hello,",
        "body": "You have not submitted \"{title}\" yet. The deadline is {when}.\n\n"
                "Please submit your work before then.",
    },
    "uk": {
        "subject": "Нагадування: «{title}» — термін здачі {when}",
        "hello": "Вітаємо, {name}!",
        "hello_anonymous": "Вітаємо!",
        "body": "Ви ще не здали роботу «{title}». Термін здачі: {when}.\n\n"
                "Будь ласка, здайте роботу до цього часу.",
    },
}


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    hours_before: float = DEFAULT_HOURS
    timezone: str = "UTC"
    language: str = "en"


def read_settings(values: dict[str, Any]) -> Settings:
    """The plugin's settings from what `plugin.config.get` returned; a value that is not usable is the default."""
    hours = values.get("hours_before")
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not MIN_HOURS <= hours <= MAX_HOURS:
        hours = DEFAULT_HOURS
    language = values.get("language")
    zone = values.get("timezone")
    return Settings(
        enabled=values.get("enabled") is not False,
        hours_before=hours,
        timezone=zone if isinstance(zone, str) and zone.strip() else "UTC",
        language=language if language in LANGUAGES else "en",
    )


def parse_due(text: Any) -> datetime | None:
    """The deadline of an assignment as an aware datetime, or `None` (no deadline, or not a time)."""
    if not isinstance(text, str) or not text:
        return None
    try:
        return clock.parse_time(text)
    except ValueError:
        return None


def is_due_soon(due: datetime | None, now: datetime, hours_before: float) -> bool:
    """The deadline is still ahead and within `hours_before`. An assignment whose deadline has passed is closed:
    it is never nudged, and neither is one without a deadline."""
    return due is not None and now < due <= now + timedelta(hours=hours_before)


def missing_students(students: list[dict[str, Any]], submitted: set[str]) -> list[dict[str, Any]]:
    """The students of the roster with no submitted attempt, once each, in user-id order. Only role `student`
    counts: a teacher on the roster is never nudged."""
    chosen: dict[str, dict[str, Any]] = {}
    for member in students:
        user_id = member.get("user_id")
        if member.get("role", "student") == "student" and isinstance(user_id, str) and user_id not in submitted:
            chosen.setdefault(user_id, member)
    return [chosen[user_id] for user_id in sorted(chosen)]


def dedupe_key(assignment_id: str, due: datetime) -> str:
    """One reminder per assignment and per deadline: a moved deadline is a new key, so the student is reminded
    again. Fits the core's 100 characters (36 + 1 + 16)."""
    return f"{assignment_id}:{due.astimezone(UTC):%Y%m%dT%H%M%SZ}"


def sent_key(key: str, user_id: str) -> str:
    return f"{key}:{user_id}"


def zone_of(name: str) -> tuple[ZoneInfo | None, bool]:
    """The zone for a name, UTC when it is not one. The flag says whether the name was good."""
    try:
        return ZoneInfo(name.strip()), True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None, False


def local_deadline(due: datetime, zone_name: str) -> tuple[str, bool]:
    """`2026-03-29 03:30 (Europe/Kyiv, UTC+03:00)`: the wall clock of the zone at that instant, with its offset on
    that day (so a deadline just after a clock change shows the offset that holds). The flag is false when the zone
    name was not usable and UTC was shown."""
    zone, good = zone_of(zone_name)
    label = zone_name.strip() if good else "UTC"
    local = due.astimezone(zone) if zone else due.astimezone(UTC)
    offset = local.utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    return f"{local:%Y-%m-%d %H:%M} ({label}, UTC{sign}{hours:02d}:{rest:02d})", good


def _clean(text: str) -> str:
    return "".join(c for c in text if unicodedata.category(c) != "Cc").strip()


def compose(language: str, name: str, title: str, when: str) -> tuple[str, str]:
    """The subject and the plain text of the reminder. The core adds the link and the footer."""
    words = TEXTS.get(language, TEXTS["en"])
    title = _clean(title) or "—"
    short = title if len(title) <= MAX_TITLE_IN_SUBJECT else title[: MAX_TITLE_IN_SUBJECT - 1] + "…"
    name = _clean(name)
    greeting = words["hello"].format(name=name) if name else words["hello_anonymous"]
    return (words["subject"].format(title=short, when=when),
            f"{greeting}\n\n{words['body'].format(title=title, when=when)}")


def first_name(member: dict[str, Any]) -> str:
    name = member.get("name")
    return name if isinstance(name, str) else ""
