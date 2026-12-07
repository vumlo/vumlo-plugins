"""deadline-change-alert end to end against FakeCore: events and sweeps in, mails out, and what happens when the core
misbehaves."""

import asyncio
import json
import time
from datetime import timedelta

import httpx
import pytest

from vumlo_plugins import clock, validate_manifest
from vumlo_plugins.testing.signed import signed_event

OLD = "2026-03-06T21:59:00Z"  # 23:59 in Kyiv
NEW = "2026-03-09T21:59:00Z"
EVENT = "assignment.deadline_changed"


@pytest.fixture
def world(fake):
    course = fake.add_course("Алгоритми")
    olena = fake.add_user("Олена", "Шевченко")
    petro = fake.add_user("Петро", "Іванченко")
    teacher = fake.add_user("Марія", "Коваль", role="teacher")
    fake.enroll(course, olena)
    fake.enroll(course, petro)
    fake.enroll(course, teacher, "teacher")
    work = fake.add_assignment(course, title="Есе №1", due_at=OLD)
    return fake, course, (olena, petro), teacher, work


def event_data(course, work):
    return {"course_id": course["id"], "assignment_id": work["id"]}


async def seed(fake, plugin):
    """What the first sweep does: remember every deadline, say nothing."""
    result = await fake.run_job(plugin, "sync")
    clock.advance(minutes=5)
    return result


async def change(fake, plugin, course, work, due_at, **kw):
    fake.change_assignment(work, due_at=due_at)
    return await fake.deliver(plugin, EVENT, event_data(course, work), **kw)


def all_mails(fake):
    return [m for m in fake.mails if m["kind"] == "deadline_changed"]


# ---- manifest -----------------------------------------------------------------------------------------------------


def test_manifest_is_valid_and_asks_only_for_what_it_uses(plugin):
    manifest = validate_manifest(plugin.manifest())
    assert manifest["id"] == "deadline-change-alert"
    assert sorted(manifest["scopes"]) == ["assignments:read", "mail:send", "settings:read"]
    assert EVENT in manifest["subscribes"] and "plugin.settings.changed" in manifest["subscribes"]
    assert [(r["method"], r["path"], r["roles"]) for r in manifest["routes"]] == [("POST", "/jobs/{name}", ["admin"])]
    assert set(manifest["settings"]) == {"enabled", "timezone", "language"}
    assert all(spec["scope"] == "course" and "default" in spec for spec in manifest["settings"].values())


def test_the_sweep_is_a_scheduled_job(plugin):
    assert list(plugin.scheduler.jobs) == ["sync"] and plugin.scheduler.jobs["sync"].every == 300


# ---- the happy path -----------------------------------------------------------------------------------------------


async def test_a_moved_deadline_mails_the_students_old_and_new(plugin, world):
    fake, course, (olena, petro), teacher, work = world
    fake.set_setting("timezone", "Europe/Kyiv", course)
    await seed(fake, plugin)
    response = await change(fake, plugin, course, work, NEW)
    assert response.status_code == 202
    assert [len(fake.mails_to(p)) for p in (olena, petro, teacher)] == [1, 1, 0]
    mail = fake.mails_to(olena)[0]
    assert mail["subject"] == "Deadline changed: Есе №1"
    assert "Was: Friday, 6 March 2026, 23:59 (Europe/Kyiv, UTC+02:00)" in mail["text"]
    assert "Now: Monday, 9 March 2026, 23:59 (Europe/Kyiv, UTC+02:00)" in mail["text"]
    assert mail["link_path"] == f"/course/item?id={course['id']}&item={work['id']}"
    assert mail["dedupe_key"].startswith(f"dc:{work['id']}:1:")
    assert mail["course_id"] == course["id"]
    assert not plugin.state.items("notices")  # delivered: nothing waits


async def test_the_default_timezone_is_utc(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    assert "Now: Monday, 9 March 2026, 21:59 (UTC, UTC+00:00)" in fake.mails_to(olena)[0]["text"]


async def test_a_changed_setting_applies_after_plugin_settings_changed(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)  # cached as UTC
    fake.set_setting("timezone", "Europe/Kyiv", course)
    await fake.deliver(plugin, "plugin.settings.changed", {})
    await change(fake, plugin, course, work, "2026-03-12T21:59:00Z")
    assert "(Europe/Kyiv, UTC+02:00)" in fake.mails_to(olena)[1]["text"]


async def test_course_language_ukrainian_and_both(plugin, world):
    fake, course, (olena, _), _, work = world
    fake.set_setting("language", "uk", course)
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    mail = fake.mails_to(olena)[0]
    assert mail["subject"] == "Змінено термін здачі: Есе №1" and "Було: " in mail["text"]
    fake.set_setting("language", "both", course)
    await fake.deliver(plugin, "plugin.settings.changed", {})
    await change(fake, plugin, course, work, "2026-03-12T21:59:00Z")
    assert "Was: " in fake.mails_to(olena)[1]["text"] and "Було: " in fake.mails_to(olena)[1]["text"]


async def test_set_and_removed_deadlines(plugin, world):
    fake, course, (olena, _), _, work = world
    free = fake.add_assignment(course, title="Без терміну")
    await seed(fake, plugin)
    await change(fake, plugin, course, free, NEW)
    await change(fake, plugin, course, work, None)
    set_mail, gone_mail = fake.mails_to(olena)
    assert "A deadline was set" in set_mail["text"] and "Was" not in set_mail["text"]
    assert "was removed" in gone_mail["text"] and "Now: no deadline" in gone_mail["text"]


# ---- the memory: events and sweeps meet ---------------------------------------------------------------------------


async def test_the_first_sweep_is_silent_and_remembers_everything(plugin, world):
    fake, course, _, _, work = world
    other = fake.add_assignment(fake.add_course("Інша"), title="X")
    result = await seed(fake, plugin)
    assert result["ok"] and result["seen"] == 2 and result["queued"] == 0
    assert not fake.mails
    assert plugin.state.get("deadlines", work["id"]) == {"due_at": OLD, "rev": 0}
    assert plugin.state.get("deadlines", other["id"])["due_at"] is None


async def test_a_redelivered_event_and_a_second_event_for_the_same_change_mail_once(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW, event_id="same")
    await fake.deliver(plugin, EVENT, event_data(course, work), event_id="same")
    await fake.deliver(plugin, EVENT, event_data(course, work), event_id="another-id-same-change")
    assert len(fake.mails_to(olena)) == 1


async def test_a_sweep_finds_a_change_whose_event_never_came(plugin, world):
    fake, course, (olena, petro), _, work = world
    await seed(fake, plugin)
    fake.change_assignment(work, due_at=NEW)
    result = await fake.run_job(plugin, "sync")
    assert result["queued"] == 1 and result["delivered"] == {"sent": 1}
    assert len(fake.mails_to(olena)) == len(fake.mails_to(petro)) == 1
    assert "Was: " in fake.mails_to(olena)[0]["text"]


async def test_the_event_after_the_sweep_adds_nothing_and_the_sweep_after_the_event_adds_nothing(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.change_assignment(work, due_at=NEW)
    await fake.run_job(plugin, "sync")
    await fake.deliver(plugin, EVENT, event_data(course, work))
    await fake.run_job(plugin, "sync")
    await change(fake, plugin, course, work, "2026-03-12T21:59:00Z")
    await fake.run_job(plugin, "sync")
    assert len(fake.mails_to(olena)) == 2


async def test_a_change_in_the_same_second_as_the_cursor_is_not_missed(plugin, world):
    fake, course, (olena, _), _, work = world
    await fake.run_job(plugin, "sync")  # no clock advance: the change has the cursor's own updated_at
    fake.change_assignment(work, due_at=NEW)
    await fake.run_job(plugin, "sync")
    assert len(fake.mails_to(olena)) == 1


async def test_the_sweep_only_asks_for_what_changed_since_the_last_one(plugin, world):
    fake, course, _, _, work = world
    for i in range(5):
        fake.add_assignment(course, title=f"A{i}")
    await seed(fake, plugin)
    clock.advance(hours=1)
    fake.change_assignment(work, due_at=NEW)
    assert (await fake.run_job(plugin, "sync"))["queued"] == 1
    fake.calls.clear()
    clock.advance(hours=1)
    result = await fake.run_job(plugin, "sync")
    assert result["seen"] == 1 and result["queued"] == 0  # only the newest one again (the cursor is inclusive)
    assert "updated_since" in fake.calls[0].query


async def test_an_event_for_an_assignment_never_seen_names_only_the_new_deadline(plugin, world):
    fake, course, (olena, _), _, work = world
    await change(fake, plugin, course, work, NEW)  # no sweep yet
    mail = fake.mails_to(olena)[0]
    assert "New deadline: Monday, 9 March 2026" in mail["text"] and "Was" not in mail["text"]
    assert plugin.state.get("deadlines", work["id"])["due_at"] == NEW


async def test_a_new_assignment_found_by_a_later_sweep_is_not_announced(plugin, world):
    fake, course, _, _, _ = world
    await seed(fake, plugin)
    fresh = fake.add_assignment(course, title="Нова", due_at=NEW)
    result = await fake.run_job(plugin, "sync")
    assert result["queued"] == 0 and not fake.mails
    assert plugin.state.get("deadlines", fresh["id"]) == {"due_at": NEW, "rev": 0}


async def test_a_draft_that_is_published_later_is_not_announced(plugin, world):
    fake, course, _, _, _ = world
    draft = fake.add_assignment(course, title="Чернетка", due_at=OLD, published=False)
    await seed(fake, plugin)
    fake.change_assignment(draft, published=True)
    await fake.run_job(plugin, "sync")
    assert not fake.mails


async def test_a_sub_minute_shift_is_remembered_but_not_mailed(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    await change(fake, plugin, course, work, "2026-03-06T21:59:30Z")
    assert not fake.mails and plugin.state.get("deadlines", work["id"])["due_at"] == "2026-03-06T21:59:30Z"
    assert not plugin.state.items("notices")


async def test_the_same_instant_in_another_spelling_is_no_change(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    await change(fake, plugin, course, work, "2026-03-06T23:59:00+02:00")
    assert not fake.mails


async def test_back_and_forth_before_delivery_sends_nothing_when_it_ends_where_it_began(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.mail_configured = False  # mail down: notices wait
    await change(fake, plugin, course, work, NEW)
    assert list(plugin.state.items("notices")) == [work["id"]]
    await change(fake, plugin, course, work, OLD)
    assert not plugin.state.items("notices")
    fake.mail_configured = True
    await fake.run_job(plugin, "sync")
    assert not fake.mails


async def test_two_changes_before_delivery_are_one_mail_from_the_first_old_to_the_last_new(plugin, world):
    fake, course, (olena, _), _, work = world
    fake.set_setting("timezone", "Europe/Kyiv", course)
    await seed(fake, plugin)
    fake.mail_configured = False
    await change(fake, plugin, course, work, NEW)
    await change(fake, plugin, course, work, "2026-03-12T21:59:00Z")
    fake.mail_configured = True
    await fake.run_job(plugin, "sync")
    (mail,) = fake.mails_to(olena)
    assert "Was: Friday, 6 March" in mail["text"] and "Now: Thursday, 12 March" in mail["text"]
    assert mail["dedupe_key"].startswith(f"dc:{work['id']}:2:")


async def test_a_deadline_that_moves_again_later_is_a_new_mail_even_back_to_an_old_value(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    await change(fake, plugin, course, work, OLD)  # back to the first value: a new revision, a new key
    await change(fake, plugin, course, work, NEW)
    assert len(fake.mails_to(olena)) == 3
    assert len({m["dedupe_key"] for m in fake.mails_to(olena)}) == 3


async def test_a_lost_memory_after_a_restart_does_not_resend_what_the_core_already_took(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    key = fake.mails_to(olena)[0]["dedupe_key"]
    # the notice was sent but the plugin crashed before it forgot it: the same change comes round again
    notice = {"old": OLD, "new": NEW, "rev": 1, "since": clock.timestamp(), "course_id": course["id"], "title": "Есе №1"}
    plugin.state.set("notices", work["id"], notice)
    await fake.run_job(plugin, "sync")
    assert len(fake.mails_to(olena)) == 1 and fake.mails_to(olena)[0]["dedupe_key"] == key
    assert not plugin.state.items("notices")


async def test_starting_the_server_remembers_the_deadlines_at_once(plugin, world):
    fake, course, _, _, work = world
    async with plugin.app.router.lifespan_context(plugin.app):
        for _ in range(100):
            if plugin.state.get("deadlines", work["id"]):
                break
            await asyncio.sleep(0.01)
        assert plugin.state.get("deadlines", work["id"]) == {"due_at": OLD, "rev": 0} and not fake.mails


async def test_starting_with_the_core_down_still_starts(plugin, world):
    fake, *_ = world
    fake.fail("GET", "/assignments", 503, times=99)
    async with plugin.app.router.lifespan_context(plugin.app):
        await asyncio.sleep(0.05)


# ---- settings -----------------------------------------------------------------------------------------------------


async def test_a_course_can_switch_the_alert_off_and_back_on_without_a_flood(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.set_setting("enabled", False, course)
    await fake.deliver(plugin, "plugin.settings.changed", {})
    await change(fake, plugin, course, work, NEW)
    assert not fake.mails and not plugin.state.items("notices")
    fake.set_setting("enabled", True, course)
    await fake.deliver(plugin, "plugin.settings.changed", {})
    await fake.run_job(plugin, "sync")
    assert not fake.mails  # the change made while it was off is not sent afterwards
    await change(fake, plugin, course, work, "2026-03-12T21:59:00Z")
    assert len(fake.mails_to(olena)) == 1


async def test_the_institution_value_applies_to_a_course_that_set_nothing(plugin, fake):
    other = fake.add_course()
    student = fake.add_user("Іра", "Л")
    fake.enroll(other, student)
    work = fake.add_assignment(other, title="Т", due_at=OLD)
    fake.set_setting("timezone", "Europe/Kyiv", fake.add_course("with value"))
    await seed(fake, plugin)
    await change(fake, plugin, other, work, NEW)
    assert "(UTC, UTC+00:00)" in fake.mails_to(student)[0]["text"]


async def test_an_unusable_timezone_value_means_utc_and_the_mail_still_goes(plugin, world):
    fake, course, (olena, _), _, work = world
    fake.course_values[course["id"]] = {"timezone": "Mars/Base"}  # the core would refuse it; if it ever did not
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    assert "(UTC, UTC+00:00)" in fake.mails_to(olena)[0]["text"]


# ---- audiences and odd rosters ------------------------------------------------------------------------------------


async def test_an_empty_course_is_not_an_error(plugin, fake):
    course = fake.add_course()
    work = fake.add_assignment(course, due_at=OLD)
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    assert not fake.mails and not plugin.state.items("notices")


async def test_one_student(plugin, fake):
    course = fake.add_course()
    solo = fake.add_user("Соломія", "Одинак")
    fake.enroll(course, solo)
    work = fake.add_assignment(course, due_at=OLD)
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    assert len(fake.mails_to(solo)) == 1


async def test_a_student_who_opted_out_gets_nothing_and_the_others_do(plugin, world):
    fake, course, (olena, petro), _, work = world
    fake.opt_out(olena, "deadline_changed")
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    assert not fake.mails_to(olena) and len(fake.mails_to(petro)) == 1


async def test_a_title_with_control_characters_and_a_huge_length_makes_a_valid_mail(plugin, fake):
    course = fake.add_course()
    student = fake.add_user("Дана", "К")
    fake.enroll(course, student)
    work = fake.add_assignment(course, title="Лаб\x00 №2\n" + "я" * 1000, due_at=OLD)
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    mail = fake.mails_to(student)[0]
    assert "\x00" not in mail["subject"] and len(mail["subject"]) <= 200 and "\n" not in mail["subject"]


# ---- the core misbehaves ------------------------------------------------------------------------------------------


async def test_a_429_on_mail_is_waited_out_and_the_mail_goes(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.fail("POST", "/mail", 429, times=1, retry_after=2)
    await change(fake, plugin, course, work, NEW)
    assert fake.slept == [2.0] and len(fake.mails_to(olena)) == 1


async def test_a_long_429_keeps_the_notice_and_the_next_sweep_sends_it(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.fail("POST", "/mail", 429, times=1, retry_after=3600)
    await change(fake, plugin, course, work, NEW)
    assert not fake.mails and list(plugin.state.items("notices")) == [work["id"]]
    result = await fake.run_job(plugin, "sync")
    assert result["delivered"] == {"sent": 1} and len(fake.mails_to(olena)) == 1
    assert not plugin.state.items("notices")


async def test_a_500_on_mail_keeps_the_notice_for_the_next_sweep(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.fail("POST", "/mail", 500, times=1)
    await change(fake, plugin, course, work, NEW)
    assert not fake.mails and plugin.state.get("notices", work["id"])["new"] == NEW
    await fake.run_job(plugin, "sync")
    assert len(fake.mails_to(olena)) == 1


async def test_mail_not_configured_keeps_the_notice_and_the_job_reports_a_retry(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.mail_configured = False
    await change(fake, plugin, course, work, NEW)
    result = await fake.run_job(plugin, "sync")
    assert result["ok"] and result["delivered"] == {"retry": 1}
    fake.mail_configured = True
    assert (await fake.run_job(plugin, "sync"))["delivered"] == {"sent": 1}
    assert len(fake.mails_to(olena)) == 1


async def test_a_withheld_mail_scope_keeps_the_notice_until_it_is_granted(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.grant(scopes={"assignments:read", "settings:read"})
    await change(fake, plugin, course, work, NEW)
    assert not fake.mails and plugin.state.get("notices", work["id"])
    fake.grant(scopes={"assignments:read", "settings:read", "mail:send"})
    await fake.run_job(plugin, "sync")
    assert len(fake.mails_to(olena)) == 1


async def test_a_404_on_mail_drops_the_notice(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    fake.fail("POST", "/mail", 404)
    await change(fake, plugin, course, work, NEW)
    assert not fake.mails and not plugin.state.items("notices")
    assert (await fake.run_job(plugin, "sync"))["delivered"] == {}


async def test_a_422_on_mail_drops_the_notice_instead_of_asking_again_for_ever(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    fake.mail_limits["max_audience"] = 1  # a class larger than one call may reach
    await change(fake, plugin, course, work, NEW)
    assert not fake.mails and not plugin.state.items("notices")


async def test_a_notice_that_could_not_be_sent_for_two_days_is_dropped(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    fake.mail_configured = False
    await change(fake, plugin, course, work, NEW)
    fake.mail_configured = True
    clock.advance(days=2, seconds=1)
    result = await fake.run_job(plugin, "sync")
    assert result["delivered"] == {"expired": 1} and not fake.mails and not plugin.state.items("notices")


async def test_the_assignment_gone_by_the_time_the_event_is_handled(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    fake.delete_assignment(work)
    response = await fake.deliver(plugin, EVENT, event_data(course, work))  # 404 from the core
    assert response.status_code == 202 and not fake.mails


async def test_an_event_about_an_assignment_that_never_existed(plugin, fake):
    course = fake.add_course()
    response = await fake.deliver(plugin, EVENT, {"course_id": course["id"], "assignment_id": fake._id()})
    assert response.status_code == 202 and not fake.mails


async def test_an_event_for_a_course_outside_the_grant_does_nothing(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    fake.grant(courses=[fake.add_course("another")])
    fake.change_assignment(work, due_at=NEW)
    await fake.deliver(plugin, EVENT, event_data(course, work), force=True)
    assert not fake.mails


@pytest.mark.parametrize("data", [{}, {"assignment_id": None}, {"assignment_id": "../../etc"}, {"assignment_id": 7},
                                  {"assignment_id": "not-a-uuid"}, {"assignment_id": ["x"]}])
async def test_an_event_without_a_usable_assignment_id_is_ignored(plugin, fake, data):
    response = await fake.deliver(plugin, EVENT, data, force=True)
    assert response.status_code == 202 and not fake.calls and not fake.mails


async def test_core_down_on_the_event_loses_nothing_because_the_sweep_finds_it(plugin, world, capsys):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.change_assignment(work, due_at=NEW)
    fake.fail("GET", "/assignments/", 500, times=99)
    response = await fake.deliver(plugin, EVENT, event_data(course, work))
    assert response.status_code == 202 and not fake.mails
    assert "event handler failed" in capsys.readouterr().out
    fake._failures.clear()
    await fake.run_job(plugin, "sync")
    assert len(fake.mails_to(olena)) == 1


async def test_a_failing_sweep_is_reported_and_does_not_move_the_cursor(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    cursor = plugin.state.get("sync", "cursor")
    clock.advance(hours=1)
    fake.change_assignment(work, due_at=NEW)
    fake.fail("GET", "/assignments", 500, times=99)
    result = await plugin.scheduler.run("sync")  # the route would be a 502 to the operator; the job reports it
    assert result == {"job": "sync", "ok": False, "error": "ServerError"} and plugin.state.get("sync", "cursor") == cursor
    fake._failures.clear()
    assert (await fake.run_job(plugin, "sync"))["queued"] == 1
    assert len(fake.mails_to(olena)) == 1


async def test_settings_unreachable_means_defaults_and_the_mail_still_goes(plugin, world):
    fake, course, (olena, _), _, work = world
    await seed(fake, plugin)
    fake.fail("GET", "/settings", 503, times=99)
    await change(fake, plugin, course, work, NEW)
    assert len(fake.mails_to(olena)) == 1


async def test_a_deadline_the_core_sends_garbled_is_left_alone(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    fake.assignments[work["id"]]["due_at"] = "soon"
    fake.validate = False
    result = await fake.run_job(plugin, "sync")
    assert result["ok"] and not fake.mails
    assert plugin.state.get("deadlines", work["id"])["due_at"] == OLD


# ---- clocks and zones ---------------------------------------------------------------------------------------------


async def test_a_deadline_moved_across_the_spring_clock_change_reads_right(plugin, world):
    fake, course, (olena, _), _, work = world
    fake.set_setting("timezone", "Europe/Kyiv", course)
    fake.change_assignment(work, due_at="2026-03-28T21:59:00Z")  # 23:59 EET the day before
    await seed(fake, plugin)
    await change(fake, plugin, course, work, "2026-03-29T20:59:00Z")  # 23:59 EEST, one hour earlier in UTC
    text = fake.mails_to(olena)[0]["text"]
    assert "Was: Saturday, 28 March 2026, 23:59 (Europe/Kyiv, UTC+02:00)" in text
    assert "Now: Sunday, 29 March 2026, 23:59 (Europe/Kyiv, UTC+03:00)" in text


async def test_the_night_the_clocks_go_back_the_two_03_30_are_two_deadlines(plugin, world):
    fake, course, (olena, _), _, work = world
    fake.set_setting("timezone", "Europe/Kyiv", course)
    fake.change_assignment(work, due_at="2026-10-25T00:30:00Z")
    await seed(fake, plugin)
    await change(fake, plugin, course, work, "2026-10-25T01:30:00Z")
    text = fake.mails_to(olena)[0]["text"]
    assert "Was: Sunday, 25 October 2026, 03:30 (Europe/Kyiv, UTC+03:00)" in text
    assert "Now: Sunday, 25 October 2026, 03:30 (Europe/Kyiv, UTC+02:00)" in text


# ---- volume -------------------------------------------------------------------------------------------------------


async def test_a_huge_catalogue_is_swept_in_pages_and_one_change_is_one_notice(plugin, fake):
    course = fake.add_course()
    student = fake.add_user("Масовий", "Тест")
    fake.enroll(course, student)
    for i in range(1500):
        fake.add_assignment(course, title=f"Завдання {i}", due_at=OLD,
                            updated_at=clock.now() + timedelta(seconds=i))  # distinct times, as real edits have
    started = time.monotonic()
    first = await fake.run_job(plugin, "sync")
    assert first["seen"] == 1500 and first["queued"] == 0
    clock.advance(hours=3)
    target = list(fake.assignments.values())[777]
    fake.change_assignment(target, due_at=NEW)
    second = await fake.run_job(plugin, "sync")
    assert second["seen"] == 2 and second["delivered"] == {"sent": 1}  # the changed one and the cursor's own
    assert len(fake.mails_to(student)) == 1 and "Завдання 777" in fake.mails_to(student)[0]["subject"]
    assert time.monotonic() - started < 60


async def test_many_changes_at_once_each_get_their_own_mail(plugin, fake):
    course = fake.add_course()
    student = fake.add_user("Багато", "Змін")
    fake.enroll(course, student)
    works = [fake.add_assignment(course, title=f"W{i}", due_at=OLD) for i in range(60)]
    await seed(fake, plugin)
    for w in works:
        fake.change_assignment(w, due_at=NEW)
    result = await fake.run_job(plugin, "sync")
    assert result["queued"] == 60 and result["delivered"] == {"sent": 60}
    # the core's daily limit per person (20) skips the rest of an audience; the plugin does not fight it
    assert len(fake.mails_to(student)) == fake.mail_limits["recipient_daily"] == len(all_mails(fake))


# ---- signatures ---------------------------------------------------------------------------------------------------


async def post_raw(plugin, body, headers):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=plugin.app), base_url="http://plugin.test") as http:
        return await http.post("/events", content=body, headers=headers)


async def test_an_event_signed_with_another_secret_is_refused_and_does_nothing(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    fake.change_assignment(work, due_at=NEW)
    fake.calls.clear()
    body, headers = signed_event("not-the-secret", EVENT, event_data(course, work))
    response = await post_raw(plugin, body, headers)
    await plugin.drain()
    assert response.status_code == 401 and not fake.mails and not fake.calls


async def test_a_tampered_body_a_stale_timestamp_and_no_signature_are_refused(plugin, world):
    fake, course, _, _, work = world
    await seed(fake, plugin)
    fake.change_assignment(work, due_at=NEW)
    body, headers = signed_event(fake.secret, EVENT, event_data(course, work))
    assert (await post_raw(plugin, body.replace(b"deadline_changed", b"deadline_changer"), headers)).status_code == 401
    old, old_headers = signed_event(fake.secret, EVENT, event_data(course, work), timestamp=1)
    assert (await post_raw(plugin, old, old_headers)).status_code == 401
    assert (await post_raw(plugin, body, {})).status_code == 401
    await plugin.drain()
    assert not fake.mails


async def test_the_jobs_route_wants_an_administrator(plugin, world):
    fake, course, (olena, _), teacher, _ = world
    for person in (olena, teacher):
        assert (await fake.call(plugin, "POST", "/jobs/sync", user=person)).status_code == 403
    assert (await fake.call(plugin, "POST", "/jobs/nope", user=fake.admin)).status_code == 404
    ok = await fake.call(plugin, "POST", "/jobs/sync", user=fake.admin)
    assert ok.status_code == 200 and ok.json()["ok"] is True


async def test_health_and_manifest_are_served_without_secrets(plugin, fake):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=plugin.app), base_url="http://plugin.test") as http:
        health = (await http.get("/health")).json()
        manifest = (await http.get("/manifest")).json()
    assert health["status"] == "ok" and health["jobs"] == ["sync"]
    assert fake.secret not in json.dumps(health) and fake.token not in json.dumps(health)
    assert manifest["id"] == "deadline-change-alert"


# ---- privacy ------------------------------------------------------------------------------------------------------


async def test_logs_and_state_hold_no_names_or_addresses(plugin, world, capsys):
    fake, course, (olena, petro), teacher, work = world
    await seed(fake, plugin)
    await change(fake, plugin, course, work, NEW)
    fake.fail("POST", "/mail", 500, times=1)
    await change(fake, plugin, course, work, OLD)
    await fake.run_job(plugin, "sync")
    out = capsys.readouterr().out
    state = json.dumps({ns: plugin.state.items(ns) for ns in ("deadlines", "notices", "sync")}, ensure_ascii=False)
    for private in ("Олена", "Шевченко", "Петро", "Іванченко", "Коваль", olena["id"], petro["id"], teacher["id"],
                    "@", fake.token, fake.secret):
        assert private not in out and private not in state
    assert fake.reports_for("assignment", work) == {} and fake.reports_for("course", course) == {}
