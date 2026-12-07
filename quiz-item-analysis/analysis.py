"""Item analysis of a quiz: pure functions, no I/O (the plugin's `app.py` reads the core and writes the report).

Input is what the plugin API gives (`PluginQuiz.config` without the answer key, `PluginAttempt.scores`) plus the
chosen options read from the submissions. Output is one `QuestionStat` per automatically scored question:

* difficulty: mean share of the points that students earned (1.0 = everybody got it right);
* discrimination: the difference between the upper and the lower 27% of students (ranked by their total) in that share;
  ties on the cut-off are shared fractionally, so the result does not depend on the order of the input;
* distractors: how often each option was picked (and, for a single choice, which option is the key, as the one
  whose pickers all got full points, because the key itself is never given to a plugin).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

UPPER_LOWER = Decimal("0.27")
AUTO_TYPES = ("single_choice", "multiple_choice", "number", "short_text")  # `long_text` is graded by hand
CHOICE_TYPES = ("single_choice", "multiple_choice")
MAX_STUDENTS = 20_000  # ponytail: a cut list says so in the report; raise it or sample if a quiz ever needs more
LABEL_CHARS = 50
PROMPT_NODES = 2_000

TOO_EASY, TOO_HARD, NEGATIVE = "too easy", "too hard", "negative discrimination"


@dataclass(frozen=True)
class Question:
    id: str
    kind: str
    points: Decimal
    options: tuple[str, ...]
    label: str


@dataclass(frozen=True)
class Sheet:
    """One student's attempt: the score of each question, and (when known) the options picked per question."""

    student_id: str
    scores: dict[str, Decimal]
    answers: dict[str, tuple[str, ...]] | None = None


@dataclass
class OptionStat:
    id: str
    picked: int
    share: float  # of the sheets whose answers are known
    is_key: bool = False


@dataclass
class QuestionStat:
    question: Question
    number: int  # position in the quiz, from 1
    scored: int  # sheets that have a score for it
    difficulty: float | None
    discrimination: float | None
    flags: list[str] = field(default_factory=list)
    options: list[OptionStat] = field(default_factory=list)
    blank_share: float | None = None  # share of known answers that picked nothing


@dataclass
class Analysis:
    students: int
    group_size: int
    mean_percent: float | None
    stats: list[QuestionStat]
    manual_questions: int
    answers_known: int
    truncated: bool = False


# ---- reading what the core says ---------------------------------------------------------------------------------


def to_decimal(value: Any) -> Decimal | None:
    """A score as the core writes it (decimal text); anything that is not a finite number is `None`."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def text_of(node: Any, limit: int = LABEL_CHARS) -> str:
    """The plain text of a question prompt (a block document), shortened. Never recurses deeper than the stack."""
    found: list[str] = []
    stack, seen = [node], 0
    while stack and seen < PROMPT_NODES and sum(len(t) for t in found) <= limit * 4:
        current = stack.pop()
        seen += 1
        if isinstance(current, dict):
            if isinstance(current.get("text"), str):
                found.append(current["text"])
            stack.extend(reversed(current.get("content") or []) if isinstance(current.get("content"), list) else [])
        elif isinstance(current, list):
            stack.extend(reversed(current))
    text = re.sub(r"\s+", " ", " ".join(found)).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def questions_of(config: Any) -> list[Question]:
    """The questions of a quiz config, in order; a malformed or repeated one is skipped, never an error."""
    raw = config.get("questions") if isinstance(config, dict) else None
    questions: list[Question] = []
    seen: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] in seen:
            continue
        points = to_decimal(item.get("points"))
        if not isinstance(item.get("type"), str) or points is None or points <= 0:
            continue
        seen.add(item["id"])
        options = tuple(dict.fromkeys(
            o["id"] for o in item.get("options") or [] if isinstance(o, dict) and isinstance(o.get("id"), str)))
        questions.append(Question(item["id"], item["type"], points, options,
                                  text_of(item.get("prompt")) or item["id"]))
    return questions


def sheet_scores(raw: Any) -> dict[str, Decimal]:
    """`PluginAttempt.scores`: question id to decimal text; a question without a usable score is left out."""
    if not isinstance(raw, dict):
        return {}
    return {k: d for k, v in raw.items() if isinstance(k, str) and (d := to_decimal(v)) is not None}


def total(scores: dict[str, Decimal], questions: list[Question]) -> Decimal:
    return sum((scores[q.id] for q in questions if q.id in scores), Decimal(0))


def pick_attempts(attempts: list[dict[str, Any]], policy: str, questions: list[Question]) -> list[dict[str, Any]]:
    """One attempt per student, by `policy`: `first`, `last` or `best` (highest total; the earlier one on a tie).
    Rows that are not attempts are dropped. The result is in the order the attempts were submitted."""
    auto = [q for q in questions if q.kind in AUTO_TYPES]
    chosen: dict[str, dict[str, Any]] = {}

    def order(a: dict[str, Any]) -> tuple:
        number = a.get("attempt") if isinstance(a.get("attempt"), int) else 0
        return number, str(a.get("submitted_at", "")), a["id"]

    def better(new: dict[str, Any], old: dict[str, Any]) -> bool:
        if policy == "last":
            return order(new) > order(old)
        if policy == "best":
            a, b = total(sheet_scores(new.get("scores")), auto), total(sheet_scores(old.get("scores")), auto)
            return a > b or (a == b and order(new) < order(old))
        return order(new) < order(old)

    for a in attempts:
        if not isinstance(a, dict) or not isinstance(a.get("id"), str) or not isinstance(a.get("student_id"), str):
            continue
        if a["student_id"] not in chosen or better(a, chosen[a["student_id"]]):
            chosen[a["student_id"]] = a
    return sorted(chosen.values(), key=lambda a: (str(a.get("submitted_at", "")), a["id"]))


# ---- the statistics ---------------------------------------------------------------------------------------------


def group_size(students: int) -> int:
    """27% of the students, at least one (0 when there is nobody to compare)."""
    if students < 2:
        return 0
    return max(1, int((Decimal(students) * UPPER_LOWER).quantize(Decimal(1), ROUND_HALF_UP)))


def group_weights(totals: dict[str, Decimal], top: bool) -> dict[str, float]:
    """The upper (`top`) or lower group as weights that add up to the group size. Students strictly beyond the
    cut-off count fully; those tied on it share the places that are left, so the same totals always give the same
    groups, whatever the order, and a class that all scored alike has upper and lower groups that are equal."""
    k = group_size(len(totals))
    if not k:
        return {}
    cut = sorted(totals.values(), reverse=top)[k - 1]
    beyond = [s for s, t in totals.items() if (t > cut if top else t < cut)]
    tied = [s for s, t in totals.items() if t == cut]
    share = (k - len(beyond)) / len(tied)
    return {**dict.fromkeys(beyond, 1.0), **dict.fromkeys(tied, share)}


def _weighted_mean(weights: dict[str, float], fractions: dict[str, float]) -> float | None:
    mass = sum(w for s, w in weights.items() if s in fractions)
    if mass <= 0:
        return None
    return sum(w * fractions[s] for s, w in weights.items() if s in fractions) / mass


def _fractions(question: Question, sheets: list[Sheet]) -> dict[str, float]:
    return {s.student_id: min(max(float(s.scores[question.id] / question.points), 0.0), 1.0)
            for s in sheets if question.id in s.scores}


def _options(question: Question, sheets: list[Sheet], fractions: dict[str, float]):
    known = [s for s in sheets if s.answers is not None]
    if not question.options or not known:
        return [], None
    picks = {o: [] for o in question.options}
    blank = 0
    for s in known:
        chosen = [o for o in (s.answers or {}).get(question.id, ()) if o in picks]
        blank += not chosen
        for o in dict.fromkeys(chosen):
            picks[o].append(s.student_id)
    stats = []
    for option, pickers in picks.items():
        # The key is never given to a plugin; for a single choice it is the option whose pickers all earned full points.
        is_key = (question.kind == "single_choice" and bool(pickers)
                  and all(fractions.get(p) == 1.0 for p in pickers))
        stats.append(OptionStat(option, len(pickers), len(pickers) / len(known), is_key))
    return stats, blank / len(known)


def analyze(questions: list[Question], sheets: list[Sheet], *, easy: float = 0.9, hard: float = 0.2,
            truncated: bool = False) -> Analysis:
    """The item analysis of `sheets` (one per student) over the automatically scored `questions`."""
    sheets = list({s.student_id: s for s in sheets}.values())
    auto = [q for q in questions if q.kind in AUTO_TYPES]
    totals = {s.student_id: total(s.scores, auto) for s in sheets}
    upper, lower = group_weights(totals, True), group_weights(totals, False)
    most = sum((q.points for q in auto), Decimal(0))
    mean = (float(sum(totals.values(), Decimal(0)) / len(sheets) / most) if sheets and most > 0 else None)
    stats = []
    for number, question in enumerate(questions, start=1):
        if question.kind not in AUTO_TYPES:
            continue
        fractions = _fractions(question, sheets)
        difficulty = sum(fractions.values()) / len(fractions) if fractions else None
        high, low = _weighted_mean(upper, fractions), _weighted_mean(lower, fractions)
        discrimination = None if high is None or low is None else high - low
        flags = []
        if difficulty is not None and difficulty >= easy:
            flags.append(TOO_EASY)
        if difficulty is not None and difficulty <= hard:
            flags.append(TOO_HARD)
        if discrimination is not None and round(discrimination, 2) < 0:
            flags.append(NEGATIVE)
        options, blank = _options(question, sheets, fractions) if question.kind in CHOICE_TYPES else ([], None)
        stats.append(QuestionStat(question, number, len(fractions), difficulty, discrimination, flags, options, blank))
    return Analysis(len(sheets), group_size(len(sheets)), mean, stats, len(questions) - len(auto),
                    sum(s.answers is not None for s in sheets), truncated)
