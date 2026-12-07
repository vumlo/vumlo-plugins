"""The pure part of deadline-change-alert: what counts as a change, what a notice says. No I/O, no clock, no state, so
every branch is a plain function call in the tests. `app.py` does the reading, the remembering and the mailing."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from vumlo_plugins import clock

UNKNOWN = "unknown"  # the old deadline when the plugin never saw the assignment before the change
KIND = "deadline_changed"
LANGUAGES = ("en", "uk", "both")
MAX_TITLE = 80

_EN_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_EN_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
              "November", "December")
_UK_DAYS = ("понеділок", "вівторок", "середа", "четвер", "пʼятниця", "субота", "неділя")
_UK_MONTHS = ("січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня",
              "листопада", "грудня")


@dataclass(frozen=True)
class Settings:
    enabled: bool
    zone: tzinfo
    zone_name: str
    language: str


def read_settings(values: dict[str, Any]) -> Settings:
    """The course's settings with a fallback for anything unusable: a notice with the default zone beats no notice."""
    zone, name = load_zone(values.get("timezone"))
    language = values.get("language")
    return Settings(values.get("enabled") is not False, zone, name, language if language in LANGUAGES else "en")


def load_zone(name: Any) -> tuple[tzinfo, str]:
    try:
        if isinstance(name, str) and name.strip() and name.strip().upper() != "UTC":
            return ZoneInfo(name.strip()), name.strip()
    except (ValueError, OSError, KeyError):  # ZoneInfoNotFoundError is a KeyError; `../x` is a ValueError
        pass
    return UTC, "UTC"


def due_iso(assignment: dict[str, Any]) -> str | None:
    """The deadline as one canonical string (UTC, `Z`), so two spellings of one instant compare equal. `None` is "no
    deadline". Raises `ValueError` for a value that is there but is not a time: the caller leaves such a record alone."""
    value = assignment.get("due_at")
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("due_at is not a string")
    return clock.iso(clock.parse_time(value))


# ---- deciding ---------------------------------------------------------------------------------------------------


def decide(cached: dict[str, Any] | None, current: str | None, *, announced: bool) -> tuple[dict[str, Any], tuple | None]:
    """Compare what was remembered with what the core says now. Returns the new memory and the change `(old, new)` or
    `None`. `announced` is true when the core said a change happened (the event): then an assignment never seen before
    is still a change, with an `UNKNOWN` old value. A sweep that meets an unknown assignment only remembers it."""
    if cached is None:
        return {"due_at": current, "rev": 0}, ((UNKNOWN, current) if announced else None)
    if cached.get("due_at") == current:
        return cached, None
    return {"due_at": current, "rev": int(cached.get("rev", 0)) + 1}, (cached.get("due_at"), current)


def merge_pending(pending: dict[str, Any] | None, old: str | None, new: str | None, rev: int, now: int,
                  course_id: str, title: str) -> dict[str, Any] | None:
    """A notice not yet delivered is replaced by one from its first old value to the latest new one: students read one
    mail, not a history. A deadline that went back to where it started leaves nothing to say."""
    if pending is not None:
        old, now = pending["old"], pending["since"]
    if old == new:
        return None
    return {"old": old, "new": new, "rev": rev, "since": now, "course_id": course_id, "title": title}


def visible(old: str | None, new: str | None) -> bool:
    """False when both deadlines read the same to a person (they differ by seconds): no mail for that. Compared as
    instants: the same wall-clock time twice on the night the clocks go back is two deadlines, an hour apart."""
    return old == UNKNOWN or new is None or old is None or _minute(old) != _minute(new)


def _minute(iso: str) -> datetime:
    return clock.parse_time(iso).replace(second=0, microsecond=0)


def dedupe_key(assignment_id: str, notice: dict[str, Any]) -> str:
    """One key per change: the revision counts changes, the new instant keeps a restarted memory from reusing one."""
    new = notice["new"]
    return f"dc:{assignment_id}:{notice['rev']}:{int(clock.parse_time(new).timestamp()) if new else 'none'}"


# ---- saying it --------------------------------------------------------------------------------------------------


def clean_title(title: Any) -> str:
    text = " ".join("".join(c if unicodedata.category(c)[0] != "C" else " " for c in str(title or "")).split())
    if len(text) > MAX_TITLE:
        text = text[: MAX_TITLE - 1].rstrip() + "…"
    return text or "-"


def offset_text(moment: datetime) -> str:
    delta = moment.utcoffset() or timedelta(0)
    minutes = int(delta.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    return f"UTC{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def when(iso: str, zone: tzinfo, zone_name: str, language: str) -> str:
    """`Friday, 6 March 2026, 23:59 (Europe/Kyiv, UTC+02:00)`: the offset is the one in force at that moment, so a
    deadline after a clock change reads right."""
    local = clock.parse_time(iso).astimezone(zone)
    days, months = (_UK_DAYS, _UK_MONTHS) if language == "uk" else (_EN_DAYS, _EN_MONTHS)
    return (f"{days[local.weekday()]}, {local.day} {months[local.month - 1]} {local.year}, {local:%H:%M} "
            f"({zone_name}, {offset_text(local)})")


_WORDS = {
    "en": {"subject": "Deadline changed: {title}", "head": 'The deadline for "{title}" has changed.',
           "set": 'A deadline was set for "{title}".', "gone": 'The deadline for "{title}" was removed.',
           "was": "Was", "now": "Now", "none": "no deadline", "new": "New deadline"},
    "uk": {"subject": "Змінено термін здачі: {title}", "head": 'Змінено термін здачі завдання "{title}".',
           "set": 'Для завдання "{title}" встановлено термін здачі.',
           "gone": 'Термін здачі завдання "{title}" скасовано.', "was": "Було", "now": "Стало",
           "none": "без терміну", "new": "Новий термін"},
}


def compose(notice: dict[str, Any], settings: Settings) -> tuple[str, str]:
    """`(subject, text)` for a notice. Plain text; the core adds the link, the footer and the opt-out."""
    title = clean_title(notice["title"])
    languages = ("en", "uk") if settings.language == "both" else (settings.language,)
    blocks = [_block(notice, title, settings, lang) for lang in languages]
    subject = " / ".join(_WORDS[lang]["subject"].format(title=title) for lang in languages)
    return subject[:200], "\n\n---\n\n".join(blocks)


def _block(notice: dict[str, Any], title: str, settings: Settings, lang: str) -> str:
    w = _WORDS[lang]
    old, new = notice["old"], notice["new"]

    def show(iso: str | None) -> str:
        return w["none"] if iso is None else when(iso, settings.zone, settings.zone_name, lang)

    if old == UNKNOWN:
        if new is None:
            return w["gone"].format(title=title)
        return f'{w["head"].format(title=title)}\n\n{w["new"]}: {show(new)}'
    if old is None:
        return w["set"].format(title=title) + f'\n\n{w["new"]}: {show(new)}'
    head = w["gone"] if new is None else w["head"]
    return head.format(title=title) + f'\n\n{w["was"]}: {show(old)}\n{w["now"]}: {show(new)}'
