"""new-submission-notify: when a student submits, mail the course's teachers, at once or as an hourly digest.

The event handler first records the submission in `State` (so a core that is down loses nothing), then, in
`immediate` mode, tries to send it. The hourly `digest` job sends the digests and retries whatever is still pending.
The computation is in `notify.py`; this file reads the core and sends the mail."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from urllib.parse import quote

from vumlo_plugins import CoreError, Forbidden, Gone, NotFound, Plugin, clock, setting

from .notify import (DEFAULT_MODE, LANGUAGES, MAX_DIGEST, MODES, Group, Line, digest_key, digest_mail, entry_is_valid,
                     is_expired, parse_event, person_name, plan_digest, read_settings, single_mail)

JOB = "digest"
KIND = "new_submission"
DIGEST_KIND = "new_submission_digest"
PENDING = "pending"  # State namespace: submission id -> {course_id, assignment_id, student_id, mode, at}
NOTIFIED = "notified"  # submission ids the core has accepted a mail for
ROSTER = "roster"  # course id -> {at, names: {user id: "Name Surname"}}
NOTIFIED_MEMORY = 45 * 24 * 3600  # the core dedupes for 30 days
ROSTER_TTL = 600
ROSTER_MISS_AFTER = 60  # a student missing from a roster this old may have joined since: read it again
MAX_FAILURES_IN_A_ROW = 3  # then the core is limiting us or is down: stop, the next run continues

plugin = Plugin(
    "new-submission-notify", "1.0.0",
    scopes=["assignments:read", "roster:read", "submissions:read", "settings:read", "mail:send"],
    settings={
        "mode": setting("string", default=DEFAULT_MODE, enum=list(MODES), scope="course",
                        description="immediate: one mail per submission. hourly_digest: one mail an hour per course."),
        "timezone": setting("string", default="UTC", scope="course",
                            description="IANA timezone the times in the mail are shown in, e.g. Europe/Kyiv."),
        "language": setting("string", default="en", enum=list(LANGUAGES), scope="course",
                            description="Language of the mail: en or uk."),
    },
)

SENT, GONE, RETRY = "sent", "gone", "retry"  # what became of one pending item


@plugin.on("submission.submitted")
async def submitted(event):
    ids = parse_event(event.data)
    if ids is None:
        plugin.log.warning("event without usable ids", event_id=event.id)
        return
    sid = ids["submission_id"]
    if plugin.state.get(NOTIFIED, sid):  # the same submission under another event id
        return
    settings = read_settings(await plugin.config.get(ids["course_id"]))
    entry = plugin.state.get(PENDING, sid) or {
        "course_id": ids["course_id"], "assignment_id": ids["assignment_id"], "student_id": ids["student_id"],
        "mode": settings.mode, "at": clock.timestamp()}
    plugin.state.set(PENDING, sid, entry)
    if settings.mode == "immediate":
        await send_single(sid, entry, {})  # a failure leaves it pending: the job tries again


def _gone(error: CoreError) -> bool:
    """Deleted or withdrawn since the event. A 403 is not: a scope or a grant an administrator may give back, so the
    item stays pending (until it is too old) instead of being lost."""
    return isinstance(error, (NotFound, Gone))


def _count(tally: dict[str, Any], key: str, by: int = 1) -> None:
    tally[key] = tally.get(key, 0) + by


async def roster_names(course_id: str, need: str | None = None) -> dict[str, str]:
    """user id -> name of the students of a course, cached for a few minutes (a deadline brings a burst of events).
    Unreadable roster: the last one known, else nobody (the mail then says "a student"); a core error otherwise."""
    hit = plugin.state.get(ROSTER, course_id)
    now = clock.timestamp()
    if hit:
        age = now - hit["at"]
        if age < ROSTER_TTL and (need is None or need in hit["names"] or age < ROSTER_MISS_AFTER):
            return hit["names"]
    try:
        members = await plugin.client.members(course_id, "student")
    except CoreError as error:
        if hit:
            return hit["names"]
        if _gone(error) or isinstance(error, Forbidden):  # no roster to read: the mail says "a student"
            return {}
        raise
    names = {m["user_id"]: person_name(m) for m in members if isinstance(m.get("user_id"), str)}
    plugin.state.set(ROSTER, course_id, {"at": now, "names": names})
    return names


async def assignment_of(assignment_id: str) -> dict[str, Any]:
    try:
        return await plugin.client.assignment(assignment_id)
    except NotFound:  # still worth a mail: the title is just missing
        return {}


def _grade_link(course_id: str, assignment_id: str, student_id: str | None = None) -> str:
    link = f"/course/grade?id={quote(course_id)}&item={quote(assignment_id)}"
    return link + (f"&student={quote(student_id)}" if student_id else "")


def _when(text: Any):
    try:
        return clock.parse_time(text) if isinstance(text, str) and text else None
    except ValueError:
        return None


def _line(submission: dict[str, Any], names: dict[str, str], due: datetime | None = None) -> Line:
    attempt = submission.get("attempt")
    when = _when(submission.get("submitted_at"))
    late = submission["is_late"] is True if "is_late" in submission else (
        when is not None and due is not None and when > due
    )
    return Line(names.get(submission.get("student_id"), ""), when, late,
                attempt if isinstance(attempt, int) and attempt > 0 else 1)


async def send_single(sid: str, entry: dict[str, Any], tally: dict[str, Any]) -> str:
    course_id = entry["course_id"]
    settings = read_settings(await plugin.config.get(course_id))
    try:
        submission = await plugin.client.submission(sid)
        assignment = await assignment_of(submission["assignment_id"])
        names = await roster_names(course_id, submission.get("student_id"))
        due = _when(assignment.get("due_at"))
        subject, text = single_mail(settings.language, settings.timezone, _line(submission, names, due),
                                    assignment.get("title") or "", due)
        answer = await plugin.client.mail.send(
            kind=KIND, course_id=course_id, audience="teachers", subject=subject, text=text,
            link_path=_grade_link(course_id, submission["assignment_id"], submission["student_id"]), dedupe_key=sid)
    except CoreError as error:
        if _gone(error):  # withdrawn or deleted: nothing to announce
            plugin.state.delete(PENDING, sid)
            return GONE
        plugin.log.warning("notification postponed", submission_id=sid, status=error.status)
        return RETRY
    _done([sid])
    _count(tally, "mails")
    _count(tally, "accepted", answer.accepted)
    for reason, n in answer.skipped_reasons.items():
        if n:
            _count(tally.setdefault("skipped", {}), reason, n)
            if reason == "rate_limited":
                plugin.log.warning("teachers are over the daily mail limit", submission_id=sid)
    return SENT


def _done(ids: list[str]) -> None:
    for sid in ids:
        plugin.state.set(NOTIFIED, sid, True)
        plugin.state.delete(PENDING, sid)


async def send_digest(course_id: str, items: list[tuple[str, dict[str, Any]]], tally: dict[str, Any]) -> str:
    settings = read_settings(await plugin.config.get(course_id))
    plan = plan_digest(items)
    withdrawn: set[str] = set()
    groups: list[Group] = []
    kept_assignments: list[str] = []
    try:
        names = await roster_names(course_id)
        for assignment_id, ids, shown in plan.groups:
            assignment = await assignment_of(assignment_id)
            due = _when(assignment.get("due_at"))
            lines = []
            for sid in shown:
                try:
                    lines.append(_line(await plugin.client.submission(sid), names, due))
                except CoreError as error:
                    if not _gone(error):
                        raise
                    withdrawn.add(sid)
            gone_here = sum(1 for sid in ids if sid in withdrawn)
            if len(ids) > gone_here:
                groups.append(Group(assignment.get("title") or "", len(ids) - gone_here, lines))
                kept_assignments.append(assignment_id)
        every = [sid for sid, _ in items]
        if not groups and not plan.hidden_submissions:  # every submission was withdrawn
            for sid in every:
                plugin.state.delete(PENDING, sid)
            return GONE
        subject, text = digest_mail(settings.language, settings.timezone, groups, plan.hidden_assignments,
                                    plan.hidden_submissions)
        link = (_grade_link(course_id, kept_assignments[0]) if len(kept_assignments) == 1 and not plan.hidden_submissions
                else f"/course?id={quote(course_id)}")
        answer = await plugin.client.mail.send(kind=DIGEST_KIND, course_id=course_id, audience="teachers",
                                               subject=subject, text=text, link_path=link, dedupe_key=digest_key(every))
    except CoreError as error:
        if _gone(error):
            for sid, _ in items:
                plugin.state.delete(PENDING, sid)
            return GONE
        plugin.log.warning("digest postponed", course_id=course_id, status=error.status)
        return RETRY
    _done(every)
    _count(tally, "mails")
    _count(tally, "accepted", answer.accepted)
    for reason, n in answer.skipped_reasons.items():
        if n:
            _count(tally.setdefault("skipped", {}), reason, n)
    return SENT


@plugin.job(JOB, cron="5 * * * *")  # hourly, off the :00 mark
async def digest() -> dict[str, Any]:
    now = clock.timestamp()
    tally: dict[str, Any] = {"mails": 0, "accepted": 0, "skipped": {}, "dropped": 0, "stopped": False}
    single: list[tuple[str, dict[str, Any]]] = []
    by_course: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for sid, entry in plugin.state.items(PENDING).items():
        if not entry_is_valid(entry) or is_expired(entry, now):
            plugin.state.delete(PENDING, sid)
            tally["dropped"] += 1
            plugin.log.warning("pending notification given up", submission_id=sid)
        elif entry["mode"] == "immediate":
            single.append((sid, entry))
        else:
            by_course.setdefault(entry["course_id"], []).append((sid, entry))
    failures = 0
    work = [("single", sid, entry) for sid, entry in sorted(single, key=lambda i: (i[1]["at"], i[0]))]
    for course_id, items in sorted(by_course.items()):
        items.sort(key=lambda i: (i[1]["at"], i[0]))
        work.append(("digest", course_id, items[:MAX_DIGEST]))
    for kind, key, payload in work:
        try:
            outcome = await (send_single(key, payload, tally) if kind == "single" else send_digest(key, payload, tally))
        except Exception:  # a bug or a value the core's rules refuse (ValueError): give this item up, go on with the rest
            plugin.log.exception("notification failed", kind=kind)
            for sid in [key] if kind == "single" else [sid for sid, _ in payload]:
                plugin.state.delete(PENDING, sid)
            tally["errors"] = tally.get("errors", 0) + 1
            continue
        if outcome == RETRY:
            failures += 1
            if failures >= MAX_FAILURES_IN_A_ROW:
                tally["stopped"] = True
                break
        else:
            failures = 0
            if outcome == GONE:
                tally["dropped"] += 1 if kind == "single" else len(payload)
    plugin.state.prune(NOTIFIED, NOTIFIED_MEMORY)
    plugin.state.prune(ROSTER, 24 * 3600)
    tally["pending"] = len(plugin.state.items(PENDING))
    plugin.log.info("digest done", **{k: v for k, v in tally.items() if not isinstance(v, dict)})
    return tally


app = plugin.app  # uvicorn new-submission-notify.app:app
