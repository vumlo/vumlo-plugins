"""quiz-item-analysis: after students submit a quiz, tell the teacher which questions work and which do not.

The core announces `attempt.autograded`; the plugin only notes that the quiz changed. A job reads the quiz and its
attempts once the class has been quiet for `debounce_minutes` (so a lecture hall of 100 students is one analysis, not
100), computes the item analysis (`analysis.py`) and replaces the assignment report `item-analysis`. A nightly job does
the same for every quiz that changed, which also covers events that were lost. Reading is idempotent and so is the
report (same key), so running a job twice, or an event twice, is harmless.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any
from uuid import UUID

from vumlo_plugins import CoreError, Forbidden, Gone, Invalid, NotFound, Plugin, clock, setting

from . import analysis as ia

REPORT_KEY = "item-analysis"
PENDING = "pending"  # assignment id -> {"first": when the first unprocessed event came, "at": the latest}
ANSWERS = "answers"  # attempt id -> the options picked (a submitted attempt never changes, so this never goes stale)
DONE = "done"  # assignment id -> signature of what the report in the core was computed from
MAX_WAIT = 30 * 60  # a class that never goes quiet is analysed at least this often
ANSWER_CACHE_SECONDS = 180 * 24 * 3600
FETCH_AT_ONCE = 8
POLICIES = ("first", "last", "best")

plugin = Plugin(
    "quiz-item-analysis", "1.0.0",
    scopes=["attempts:read", "submissions:read", "assignments:read", "reports:write", "settings:read"],
    settings={
        "min_attempts": setting("number", default=10, minimum=4, maximum=100000, scope="course",
                                description="Students needed before the analysis is shown (fewer is mostly noise)."),
        "easy_threshold": setting("number", default=0.9, minimum=0.5, maximum=1, scope="course",
                                  description="A question that students got at least this share of its points right is 'too easy'."),
        "hard_threshold": setting("number", default=0.2, minimum=0, maximum=0.5, scope="course",
                                  description="A question that students got at most this share of its points right is 'too hard'."),
        "attempt_policy": setting("string", default="first", enum=list(POLICIES), scope="course",
                                  description="Which attempt of a student is analysed: first, last or best."),
        "debounce_minutes": setting("number", default=5, minimum=0, maximum=60,
                                    description="Minutes without a new attempt before a quiz is analysed."),
    },
)


# ---- settings ----------------------------------------------------------------------------------------------------


def thresholds(values: dict[str, Any]) -> dict[str, Any]:
    """The settings of a course as the analysis needs them. A pair of thresholds that contradict each other
    (hard >= easy) falls back to the defaults rather than flagging every question."""
    spec = plugin.setting_specs
    easy, hard = values.get("easy_threshold"), values.get("hard_threshold")
    if not (isinstance(easy, (int, float)) and isinstance(hard, (int, float)) and hard < easy):
        easy, hard = spec["easy_threshold"]["default"], spec["hard_threshold"]["default"]
    policy = values.get("attempt_policy")
    minimum = values.get("min_attempts")
    return {
        "easy": float(easy), "hard": float(hard),
        "policy": policy if policy in POLICIES else spec["attempt_policy"]["default"],
        "minimum": int(minimum) if isinstance(minimum, (int, float)) and minimum >= 2 else spec["min_attempts"]["default"],
    }


# ---- the report --------------------------------------------------------------------------------------------------


def waiting_report(students: int, minimum: int):
    return plugin.report(
        f"Waiting for more attempts: {students} of {minimum} students so far. Item statistics from fewer are mostly noise.",
        level="info", title="Quiz item analysis", facts=[("Students", students), ("Needed", minimum)])


def nothing_to_analyse_report(manual: int):
    return plugin.report("This quiz has no automatically scored question to analyse.", level="info",
                         title="Quiz item analysis", facts=[("Manually graded questions", manual)])


def option_cell(stat: ia.QuestionStat) -> str:
    if not stat.options:
        return "-"
    parts = [f"{o.id} {o.share:.0%}{'*' if o.is_key else ''}" for o in stat.options]
    if stat.blank_share:
        parts.append(f"none {stat.blank_share:.0%}")
    return " | ".join(parts)


def build_report(result: ia.Analysis, minimum: int):
    if result.students < minimum:
        return waiting_report(result.students, minimum)
    if not result.stats:
        return nothing_to_analyse_report(result.manual_questions)
    flagged = [s for s in result.stats if s.flags]
    count = Counter(f for s in flagged for f in s.flags)
    parts = [f"{count[f]} {f}" for f in (ia.TOO_EASY, ia.TOO_HARD, ia.NEGATIVE) if count[f]]
    summary = (f"{result.students} students, {len(result.stats)} questions analysed: "
               + (", ".join(parts) if parts else "no question flagged"))
    ordered = flagged + [s for s in result.stats if not s.flags]  # when the table is cut for size, the problems stay
    rows = [[s.number, s.question.label, s.question.kind.replace("_", " "), s.scored,
             "n/a" if s.difficulty is None else round(s.difficulty, 2),
             "n/a" if s.discrimination is None else round(s.discrimination, 2),
             ", ".join(s.flags) or "-", option_cell(s)] for s in ordered]
    facts: list[tuple[str, Any]] = [("Students", result.students)]
    if result.mean_percent is not None:
        facts.append(("Average score", f"{result.mean_percent:.1%}"))
    facts.append(("Upper and lower group", f"{result.group_size} students each (27%)"))
    if any(s.question.kind in ia.CHOICE_TYPES for s in result.stats):
        facts.append(("Answers read", f"{result.answers_known} of {result.students}"))
    if result.manual_questions:
        facts.append(("Manually graded, not analysed", result.manual_questions))
    if result.truncated:
        facts.append(("Students not analysed", f"more than {ia.MAX_STUDENTS}: the first {ia.MAX_STUDENTS} were used"))
    facts.append(("Reading the options", "* marks the key of a single choice (inferred); difficulty 1 = all correct"))
    return plugin.report(
        summary, level="warn" if flagged else "ok", title="Quiz item analysis",
        columns=["#", "Question", "Type", "Scored", "Difficulty", "Discrimination", "Flags", "Options picked"],
        rows=rows, facts=facts)


# ---- reading the core --------------------------------------------------------------------------------------------


def valid_answers(content: Any) -> dict[str, list[str]]:
    """The option lists of a quiz submission's `{"answers": {...}}`; text and number answers are left out."""
    answers = content.get("answers") if isinstance(content, dict) else None
    if not isinstance(answers, dict):
        return {}
    return {q: v for q, v in answers.items() if isinstance(q, str) and isinstance(v, list)
            and all(isinstance(o, str) for o in v)}


async def read_answers(attempt_ids: list[str]) -> dict[str, dict[str, list[str]]]:
    """The picked options per attempt, from the cache or the core. An attempt the core no longer shows is left out;
    a core that fails (429, 5xx) fails the whole read, so a half-read quiz is never reported as complete."""
    found: dict[str, dict[str, list[str]]] = {}
    todo = []
    for attempt_id in attempt_ids:
        hit = plugin.state.get(ANSWERS, attempt_id)
        if hit is None:
            todo.append(attempt_id)
        else:
            found[attempt_id] = hit
    gate, denied = asyncio.Semaphore(FETCH_AT_ONCE), False

    async def fetch(attempt_id: str) -> None:
        nonlocal denied
        async with gate:
            if denied:
                return
            try:
                sub = await plugin.client.submission(attempt_id)
            except Forbidden:
                denied = True  # the scope or the course is not granted: asking for the others would not change it
                return
            except (NotFound, Gone):
                return
        found[attempt_id] = valid_answers(sub.get("content"))
        plugin.state.set(ANSWERS, attempt_id, found[attempt_id])

    try:
        async with asyncio.TaskGroup() as group:
            for attempt_id in todo:
                group.create_task(fetch(attempt_id))
    except ExceptionGroup as failed:
        raise failed.exceptions[0] from None  # a CoreError, as the caller expects, not the group around it
    return found


def signature(attempts: list[dict[str, Any]], config: dict[str, Any]) -> str:
    last = max((str(a.get("submitted_at", "")) for a in attempts if isinstance(a, dict)), default="")
    return f"{len(attempts)}|{last}|{config['easy']}|{config['hard']}|{config['policy']}|{config['minimum']}"


async def analyze_assignment(assignment_id: str, attempts: list[dict[str, Any]] | None = None) -> str:
    """Reads one quiz and replaces its report. Returns what happened: `reported`, `unchanged` (nothing new since the
    report), `empty` (no attempt, no report) or `skipped` (not a quiz, or not reachable: nothing to retry)."""
    client = plugin.client
    try:
        quiz = await client.assignment(assignment_id)
        if quiz.get("kind") != "quiz":
            return "skipped"
        if attempts is None:
            attempts = await client.attempts(assignment_id)
    except (NotFound, Forbidden, Gone, Invalid):
        return "skipped"
    config = thresholds(await plugin.config.get(quiz["course_id"]))
    sig = signature(attempts, config)
    if plugin.state.get(DONE, assignment_id) == sig:
        return "unchanged"
    if not attempts:
        if plugin.state.get("reported", assignment_id):
            await client.reports.delete("assignment", assignment_id, REPORT_KEY)
            plugin.state.delete("reported", assignment_id)
        plugin.state.set(DONE, assignment_id, sig)
        return "empty"
    questions = ia.questions_of(quiz.get("config"))
    picked = ia.pick_attempts(attempts, config["policy"], questions)
    truncated = len(picked) > ia.MAX_STUDENTS
    picked = picked[: ia.MAX_STUDENTS]
    answers: dict[str, dict[str, list[str]]] = {}
    if len(picked) >= config["minimum"] and any(q.kind in ia.CHOICE_TYPES for q in questions):
        answers = await read_answers([a["id"] for a in picked])
    sheets = [ia.Sheet(a["student_id"], ia.sheet_scores(a.get("scores")),
                       {q: tuple(v) for q, v in answers[a["id"]].items()} if a["id"] in answers else None)
              for a in picked]
    result = ia.analyze(questions, sheets, easy=config["easy"], hard=config["hard"], truncated=truncated)
    await client.reports.put("assignment", assignment_id, REPORT_KEY, build_report(result, config["minimum"]))
    plugin.state.set("reported", assignment_id, True)
    plugin.state.set(DONE, assignment_id, sig)
    plugin.log.info("quiz analysed", assignment_id=assignment_id, students=result.students,
                    flagged=sum(bool(s.flags) for s in result.stats))
    return "reported"


# ---- events and jobs ---------------------------------------------------------------------------------------------


@plugin.on("attempt.autograded")
async def attempt_submitted(event):
    """Only notes that the quiz changed (again): the work is in the job, after the debounce."""
    try:
        assignment_id = str(UUID(str(event.data.get("assignment_id"))))
    except ValueError:
        plugin.log.warning("quiz event without a usable assignment id", event_id=event.id)
        return
    now = clock.timestamp()
    entry = plugin.state.get(PENDING, assignment_id)
    plugin.state.set(PENDING, assignment_id, {"first": entry["first"] if entry else now, "at": now})


def due(entry: dict[str, Any], quiet: float, now: int) -> bool:
    return now - entry["at"] >= quiet or now - entry["first"] >= MAX_WAIT


@plugin.job("flush-pending", every=60)
async def flush_pending() -> dict[str, int]:
    quiet = float((await plugin.config.get()).get("debounce_minutes", 5)) * 60
    now, counts = clock.timestamp(), Counter()
    for assignment_id, entry in sorted(plugin.state.items(PENDING).items()):
        if not due(entry, quiet, now):
            counts["waiting"] += 1
            continue
        try:
            counts[await analyze_assignment(assignment_id)] += 1
        except CoreError as error:
            # Stays pending and is tried again on the next run (and by the nightly job).
            plugin.log.warning("quiz not analysed yet", assignment_id=assignment_id, status=error.status)
            counts["failed"] += 1
            continue
        if plugin.state.get(PENDING, assignment_id) == entry:  # an attempt that came meanwhile keeps it pending
            plugin.state.delete(PENDING, assignment_id)
    return dict(counts)


@plugin.job("nightly", cron="30 4 * * *")  # 04:30: a time that exists, once, in every European and American zone on every day
async def nightly() -> dict[str, int]:
    quizzes = [a for a in await plugin.client.assignments() if a.get("kind") == "quiz"]
    counts = Counter(quizzes=len(quizzes))
    for quiz in quizzes:
        try:
            counts[await analyze_assignment(quiz["id"])] += 1
        except CoreError as error:
            plugin.log.warning("quiz not analysed", assignment_id=quiz["id"], status=error.status)
            counts["failed"] += 1
    plugin.state.prune(ANSWERS, ANSWER_CACHE_SECONDS)
    return dict(counts)


app = plugin.app
