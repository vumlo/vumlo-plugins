"""missing-submission-nudge: every hour, mail the students of a course who have not submitted an assignment whose
deadline is within `hours_before`. The computation is in `nudge.py`; this file reads the core and sends the mail."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from vumlo_plugins import CoreError, NotFound, Plugin, Unavailable, clock, setting

from .nudge import (DEFAULT_HOURS, LANGUAGES, MAX_HOURS, MIN_HOURS, compose, dedupe_key, first_name, is_due_soon,
                    local_deadline, missing_students, parse_due, read_settings, sent_key)

JOB = "nudge"
MAIL_KIND = "missing_submission"
SENT = "sent"  # State namespace: "<assignment>:<deadline>:<student>" once the core took the mail (or refused it for good)
SENT_MEMORY = 45 * 24 * 3600  # the core dedupes for 30 days; a window is at most two weeks
MAX_FAILURES_IN_A_ROW = 3  # then the core is limiting us or is down: stop, the next run continues

plugin = Plugin(
    "missing-submission-nudge", "1.0.0",
    scopes=["assignments:read", "roster:read", "submissions:read", "settings:read", "mail:send"],
    settings={
        "enabled": setting("boolean", default=True, scope="course",
                           description="Send reminders for the assignments of this course."),
        "hours_before": setting("number", default=DEFAULT_HOURS, minimum=MIN_HOURS, maximum=MAX_HOURS, scope="course",
                                description="Remind students without a submission when the deadline is this many "
                                            "hours away or less."),
        "timezone": setting("string", default="UTC", scope="course",
                            description="IANA timezone the deadline is shown in, e.g. Europe/Kyiv."),
        "language": setting("string", default="en", enum=list(LANGUAGES), scope="course",
                            description="Language of the reminder: en or uk."),
    },
)


class StopRun(Exception):
    """The rest of this run would fail the same way: leave it for the next hour."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class Tally:
    assignments: int = 0  # assignments inside their reminder window
    accepted: int = 0  # mails the core took
    skipped: dict[str, int] = field(default_factory=dict)  # what the core left out: opted_out, duplicate...
    errors: int = 0
    stopped: str | None = None
    in_a_row: int = 0

    def result(self) -> dict[str, Any]:
        return {"assignments": self.assignments, "accepted": self.accepted, "skipped": dict(self.skipped),
                "errors": self.errors, "stopped": self.stopped}


@plugin.job(JOB, cron="7 * * * *")  # hourly, off the :00 mark
async def nudge() -> dict[str, Any]:
    return await run_nudge(clock.now())


async def run_nudge(now: datetime) -> dict[str, Any]:
    tally = Tally()
    assignments = await plugin.client.assignments()  # a failure here is the job's failure: nothing was done
    for item in sorted(assignments, key=lambda a: (str(a.get("due_at")), str(a.get("id")))):
        due = parse_due(item.get("due_at"))
        if due is None or due <= now:
            continue
        settings = read_settings(await plugin.config.get(item["course_id"]))
        if not settings.enabled or not is_due_soon(due, now, settings.hours_before):
            continue
        tally.assignments += 1
        try:
            await nudge_assignment(item, due, settings, tally)
        except StopRun as stop:
            tally.stopped = stop.reason
            plugin.log.warning("run stopped", reason=stop.reason)
            break
        except CoreError as error:  # this assignment or course is unreadable (gone, outside the grant): the next one
            tally.errors += 1
            plugin.log.warning("assignment skipped", assignment_id=item["id"], status=error.status)
    plugin.state.prune(SENT, SENT_MEMORY)
    plugin.log.info("nudge done", **{k: v for k, v in tally.result().items() if not isinstance(v, dict)})
    return tally.result()


async def nudge_assignment(item: dict[str, Any], due: datetime, settings, tally: Tally) -> None:
    key = dedupe_key(item["id"], due)
    roster = await plugin.client.members(item["course_id"], "student")
    waiting = [m for m in missing_students(roster, set()) if not plugin.state.get(SENT, sent_key(key, m["user_id"]))]
    if not waiting:
        return  # everybody was reminded already: no second call
    submitted = {s["student_id"] for s in await plugin.client.submissions(item["id"])}
    when, zone_ok = local_deadline(due, settings.timezone)
    if not zone_ok:
        plugin.log.warning("timezone setting is not a zone, showing UTC", course_id=item["course_id"])
    link = f"/course/item?id={item['course_id']}&item={item['id']}"
    for member in missing_students(waiting, submitted):
        subject, text = compose(settings.language, first_name(member), item.get("title") or "", when)
        await remind(member["user_id"], subject, text, link, key, tally)


async def remind(user_id: str, subject: str, text: str, link: str, key: str, tally: Tally) -> None:
    try:
        answer = await plugin.client.mail.send(kind=MAIL_KIND, user_id=user_id, subject=subject, text=text,
                                               link_path=link, dedupe_key=key)
    except Unavailable:
        raise StopRun("mail_unavailable") from None
    except NotFound:  # the person is gone from the core since the roster was read
        tally.errors += 1
        return
    except CoreError as error:  # 429, 403, 5xx, unreachable: the person is not marked, so the next run tries again
        tally.errors += 1
        tally.in_a_row += 1
        plugin.log.warning("mail not sent", status=error.status, user_id=user_id)
        if tally.in_a_row >= MAX_FAILURES_IN_A_ROW:
            raise StopRun("core_refusing") from None
        return
    tally.in_a_row = 0
    plugin.state.set(SENT, sent_key(key, user_id), True)  # also when the core skipped them (opted out, no address)
    tally.accepted += answer.accepted
    for reason, count in answer.skipped_reasons.items():
        if count:
            tally.skipped[reason] = tally.skipped.get(reason, 0) + count


app = plugin.app  # uvicorn missing-submission-nudge.app:app
