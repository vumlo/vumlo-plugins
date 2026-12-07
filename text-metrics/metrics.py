"""The pure part of text-metrics: text out of a block document, counting, judging against the course limits.

No I/O and no clock here, so every branch is tested without a core. `app.py` does the talking.
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass
from typing import Any

DEFAULT_WPM = 200  # adults read about 200 to 250 words a minute; the lower end suits study material
MIN_WPM, MAX_WPM = 50, 1000
MAX_NESTING = 64  # the core allows 6 levels; this only stops a hostile document from looping a plugin
_END = object()


# ---- text out of a block document (mirrors the core's `plain_text`, ADR-0025) -----------------------------------


def _inline_text(runs: Any) -> str:
    if not isinstance(runs, list):
        return ""
    parts: list[str] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        if run.get("type") == "link":
            parts.append(_inline_text(run.get("content")))
        elif run.get("type") == "math":
            parts.append(_string(run.get("source")))
        else:
            parts.append(_string(run.get("text")))
    return "".join(parts)


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _block_lines(block: dict[str, Any]) -> list[str]:
    kind = block.get("type")
    props = block.get("props") if isinstance(block.get("props"), dict) else {}
    if kind in ("divider", "video", "file"):
        return []
    if kind == "image":
        return [text for text in (_string(props.get("alt")), _string(props.get("caption"))) if text]
    if kind in ("code", "math", "mermaid"):
        return [_string(props.get("source"))]
    if kind == "table":
        rows = props.get("rows") if isinstance(props.get("rows"), list) else []
        return ["\n".join("\t".join(_inline_text(cell) for cell in row) for row in rows if isinstance(row, list))]
    # paragraph, quote, heading and the list items; a block type of a later core with inline `content` counts too
    return [_inline_text(block["content"])] if isinstance(block.get("content"), list) else []


def document_text(content: Any) -> str | None:
    """The text of a submission's block document, blocks in order and a block's children right after it, one block
    per line. `None` when the submission is not a block document (a quiz or a form has `answers`, a file upload has
    `files`): there is no text to measure."""
    if not isinstance(content, dict) or not isinstance(content.get("blocks"), list):
        return None
    lines: list[str] = []
    stack = [iter(content["blocks"])]
    while stack:
        block = next(stack[-1], _END)
        if block is _END:
            stack.pop()
            continue
        if not isinstance(block, dict):
            continue
        lines.extend(_block_lines(block))
        children = block.get("children")
        if isinstance(children, list) and len(stack) < MAX_NESTING:
            stack.append(iter(children))
    return "\n".join(lines)


# ---- counting -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Metrics:
    words: int
    characters: int  # without the line breaks between blocks
    characters_no_spaces: int
    reading_seconds: int

    @property
    def reading_minutes(self) -> int:
        """Whole minutes, rounded up; a text with any word takes at least one."""
        return math.ceil(self.reading_seconds / 60) if self.words else 0


def measure(text: str, words_per_minute: int = DEFAULT_WPM) -> Metrics:
    """Words are what whitespace separates that holds a letter or a digit (so a lone dash is not one, and
    `зв'язок` and `по-перше` are one each). Characters are counted after composing, so `й` typed as `и` plus a
    combining breve is one character, as it is for the person who wrote it. Text without spaces between words
    (Chinese, Japanese) counts as one word per run: a known limit."""
    text = unicodedata.normalize("NFC", text)
    words = sum(1 for token in text.split() if any(char.isalnum() for char in token))
    characters = len(text.replace("\n", "").replace("\r", ""))
    no_spaces = sum(1 for char in text if not char.isspace())
    return Metrics(words, characters, no_spaces, math.ceil(words * 60 / words_per_minute))


# ---- the course's limits --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    min_words: int = 0  # 0: no minimum
    max_words: int = 0  # 0: no maximum
    words_per_minute: int = DEFAULT_WPM

    @property
    def contradictory(self) -> bool:
        return 0 < self.max_words < self.min_words


def _whole(value: Any, default: int, low: int = 0, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    number = int(value)
    return default if number < low or (high is not None and number > high) else number


def read_settings(values: dict[str, Any]) -> Settings:
    """The settings of a course. The reader of the SDK already refuses values outside the manifest's ranges; this keeps
    the plugin safe when it is given something else anyway (a float, a negative number, a boolean)."""
    return Settings(
        min_words=_whole(values.get("min_words"), 0),
        max_words=_whole(values.get("max_words"), 0),
        words_per_minute=_whole(values.get("words_per_minute"), DEFAULT_WPM, MIN_WPM, MAX_WPM),
    )


@dataclass(frozen=True)
class Verdict:
    level: str  # ok, info or warn
    reason: str | None  # why it is a warning


def judge(words: int, settings: Settings) -> Verdict:
    """`warn` for no text at all and for a count outside the limits; `ok` inside them; `info` when the course sets no
    limit. Limits that contradict each other (a minimum above the maximum) are not applied."""
    if words == 0:
        return Verdict("warn", "no text found")
    if settings.contradictory:
        return Verdict("info", None)
    if settings.min_words and words < settings.min_words:
        return Verdict("warn", f"{settings.min_words - words} below the minimum of {settings.min_words}")
    if settings.max_words and words > settings.max_words:
        return Verdict("warn", f"{words - settings.max_words} above the maximum of {settings.max_words}")
    return Verdict("ok" if settings.min_words or settings.max_words else "info", None)


def describe(metrics: Metrics, settings: Settings) -> dict[str, Any]:
    """Everything the report needs, as the arguments of `Report.build`: summary, level, facts and `data` for programs.
    It holds numbers only, never a word of what the student wrote."""
    verdict = judge(metrics.words, settings)
    read = f"about {metrics.reading_minutes} min to read"
    counted = f"{metrics.words} word" + ("" if metrics.words == 1 else "s")
    if metrics.words == 0:
        summary = "No text found in this submission"
    elif verdict.reason:
        summary = f"{counted}, {verdict.reason} ({read})"
    else:
        summary = f"{counted}, {metrics.characters} characters ({read})"
    facts: list[tuple[str, Any]] = [
        ("Words", metrics.words), ("Characters", metrics.characters),
        ("Characters without spaces", metrics.characters_no_spaces),
        ("Reading time", f"{metrics.reading_minutes} min" if metrics.words else "0 min"),
    ]
    if settings.min_words:
        facts.append(("Minimum words", settings.min_words))
    if settings.max_words:
        facts.append(("Maximum words", settings.max_words))
    if settings.contradictory:
        facts.append(("Limits", "ignored: the minimum is above the maximum"))
    data = {
        "words": metrics.words, "characters": metrics.characters, "characters_no_spaces": metrics.characters_no_spaces,
        "reading_seconds": metrics.reading_seconds, "words_per_minute": settings.words_per_minute,
        "min_words": settings.min_words, "max_words": settings.max_words,
    }
    return {"summary": summary, "level": verdict.level, "title": "Text metrics", "facts": facts, "data": data}
