"""deadline-change-alert: when a teacher moves, sets or removes the deadline of an assignment, mail the course's
students the old and the new deadline in the course's timezone.

The event says only that a deadline changed, never what it was, so the plugin remembers each assignment's deadline in
its `State` and refreshes that memory by reading the core (a sweep on a clock, and the assignment itself on each event).
A change is found by whichever sees it first; the other finds nothing new. A notice is written down before it is mailed
and removed once the core took the mail, so a failed send is retried by the next sweep. The decisions are in `alerts.py`.
"""

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

from vumlo_plugins import CoreError, Forbidden, Gone, Invalid, NotFound, Plugin, clock, setting

from .alerts import (KIND, LANGUAGES, UNKNOWN, clean_title, compose, decide, dedupe_key, due_iso, merge_pending,
                     read_settings, visible)

CACHE = "deadlines"  # assignment id -> {"due_at", "rev"}
PENDING = "notices"  # assignment id -> a notice that is not yet in the core's mail queue
SYNC = "sync"
CURSOR = "cursor"
SWEEP_SECONDS = 300
NOTICE_MAX_AGE = 2 * 24 * 3600  # a notice that could not be delivered for two days is stale news

plugin = Plugin(
    "deadline-change-alert", "1.0.0",
    scopes=["assignments:read", "mail:send", "settings:read"],
    settings={
        "enabled": setting("boolean", default=True, scope="course",
                           description="Mail the students when a deadline of this course changes."),
        "timezone": setting("string", default="UTC", scope="course",
                            description="IANA timezone the deadlines are written in, e.g. Europe/Kyiv."),
        "language": setting("string", default="en", enum=list(LANGUAGES), scope="course",
                            description="Language of the mail: en, uk, or both."),
    },
)


# ---- remembering --------------------------------------------------------------------------------------------------


def observe(assignment: dict, *, announced: bool) -> bool:
    """Compare an assignment from the core with the memory; remember it; queue a notice if the deadline changed.
    Synchronous on purpose: nothing awaits between the read and the writes, so two tasks cannot interleave here."""
    aid = assignment.get("id")
    try:
        current = due_iso(assignment)
    except ValueError:  # a deadline that is not a time: leave the memory as it was
        plugin.log.warning("deadline is not a time", assignment_id=aid)
        return False
    state = plugin.state
    cached = state.get(CACHE, aid)
    remembered, change = decide(cached, current, announced=announced)
    if remembered != cached:
        state.set(CACHE, aid, remembered)
    if change is None:
        return False
    notice = merge_pending(state.get(PENDING, aid), *change, remembered["rev"], clock.timestamp(),
                           str(assignment.get("course_id")), clean_title(assignment.get("title")))
    if notice is None:
        state.delete(PENDING, aid)
    else:
        state.set(PENDING, aid, notice)
    return notice is not None


async def deliver(aid: str) -> str:
    """Mail the notice of one assignment, if there is one. Returns what happened, for the job's result."""
    notice = plugin.state.get(PENDING, aid)
    if notice is None:
        return "none"
    if clock.timestamp() - notice["since"] > NOTICE_MAX_AGE:
        plugin.state.delete(PENDING, aid)
        plugin.log.warning("notice dropped: too old to send", assignment_id=aid)
        return "expired"
    settings = read_settings(await plugin.config.get(notice["course_id"]))
    if not settings.enabled or not visible(notice["old"], notice["new"]):
        plugin.state.delete(PENDING, aid)
        return "skipped"
    subject, text = compose(notice, settings)
    try:
        result = await plugin.client.mail.send(
            kind=KIND, course_id=notice["course_id"], audience="students", subject=subject, text=text,
            link_path=f"/course/item?id={notice['course_id']}&item={aid}", dedupe_key=dedupe_key(aid, notice))
    except (NotFound, Invalid) as error:  # the course is gone or the core refuses the mail itself: do not ask again
        plugin.state.delete(PENDING, aid)
        plugin.log.error("notice refused by the core", assignment_id=aid, status=error.status)
        return "refused"
    except CoreError as error:  # 429, 5xx, 403 (an administrator may still grant mail:send), mail not configured,
        # core down: the notice stays, the next sweep tries again, and it expires after two days
        plugin.log.warning("notice kept for a retry", assignment_id=aid, status=error.status)
        return "retry"
    if plugin.state.get(PENDING, aid) == notice:  # not replaced by a newer change while the mail was on its way
        plugin.state.delete(PENDING, aid)
    plugin.log.info("deadline notice sent", assignment_id=aid, accepted=result.accepted, skipped=result.skipped)
    return "sent"


# ---- the event ----------------------------------------------------------------------------------------------------


@plugin.on("assignment.deadline_changed")
async def deadline_changed(event):
    aid = event.data.get("assignment_id")
    if not _is_uuid(aid):
        plugin.log.warning("event without a usable assignment id", event_id=event.id)
        return
    try:
        assignment = await plugin.client.assignment(aid)
    except (NotFound, Gone, Forbidden):  # deleted, unpublished again, or outside the grant: nothing to announce
        plugin.log.info("assignment is not readable", assignment_id=aid)
        return
    observe(assignment, announced=True)
    await deliver(str(UUID(aid)))


# ---- the sweep ----------------------------------------------------------------------------------------------------


@plugin.job("sync", every=SWEEP_SECONDS)
async def sync():
    """Read what changed in the core since the last sweep, find deadlines that moved without us hearing of it, and
    deliver every notice still waiting (also those a failed send left behind)."""
    cursor = plugin.state.get(SYNC, CURSOR)
    seen, queued, newest = 0, 0, cursor
    async for assignment in plugin.client.pages("/plugin-api/assignments", updated_since=cursor):
        seen += 1
        queued += observe(assignment, announced=False)
        stamp = assignment.get("updated_at")
        if isinstance(stamp, str) and (newest is None or _later(stamp, newest)):
            newest = stamp
    if newest != cursor:  # only after the whole list was read: a failure half-way re-reads, never skips
        plugin.state.set(SYNC, CURSOR, newest)
    outcomes: dict[str, int] = {}
    for aid in list(plugin.state.items(PENDING)):
        outcome = await deliver(aid)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return {"seen": seen, "queued": queued, "delivered": outcomes}


def _later(a: str, b: str) -> bool:
    try:
        return clock.parse_time(a) > clock.parse_time(b)
    except ValueError:
        return False


def _is_uuid(value) -> bool:
    try:
        UUID(value)
    except (TypeError, ValueError, AttributeError):
        return False
    return True


# ponytail: the SDK scheduler first runs a job one interval after start; remember the deadlines at once instead, so the
# first event after a restart already knows the old value. Upgrade path: a `run_at_start` flag on `Scheduler.add`.
_inner_lifespan = plugin.app.router.lifespan_context


@asynccontextmanager
async def _lifespan(app):
    async with _inner_lifespan(app):
        seed = asyncio.create_task(plugin.scheduler.run("sync"))  # `run` logs a failure and never raises
        try:
            yield
        finally:
            seed.cancel()
            await asyncio.gather(seed, return_exceptions=True)


plugin.app.router.lifespan_context = _lifespan

app = plugin.app  # uvicorn deadline-change-alert.app:app
