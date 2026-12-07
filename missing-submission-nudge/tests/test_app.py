"""missing-submission-nudge end to end against FakeCore: the hourly job in, mails out, and what happens when the
core misbehaves."""

from datetime import timedelta

import httpx
import pytest

from vumlo_plugins import clock, validate_manifest
from vumlo_plugins.testing.signed import signed_call_headers, signed_event

NAMES = [("Олена", "Шевченко"), ("Богдан", "Коваленко"), ("Sam", "Student"), ("Іван", "Петренко")]


def in_hours(hours):
    return clock.now() + timedelta(hours=hours)


class World:
    def __init__(self, fake, plugin, students=3, hours=10, title="Essay 1"):
        self.fake, self.plugin = fake, plugin
        self.course = fake.add_course("Ukrainian literature")
        self.students = []
        for i in range(students):
            name, surname = NAMES[i % len(NAMES)]
            student = fake.add_user(name, surname)
            fake.enroll(self.course, student)
            self.students.append(student)
        self.work = fake.add_assignment(self.course, title=title, due_at=in_hours(hours))

    async def run(self):
        return await self.fake.run_job(self.plugin, "nudge")

    def mailed(self):
        return sorted(m["to_user_id"] for m in self.fake.mails)

    def submit(self, student, **kw):
        return self.fake.add_submission(self.work, student, **kw)


@pytest.fixture
def world(fake, plugin):
    return World(fake, plugin)


# ---- manifest -----------------------------------------------------------------------------------------------------


def test_manifest_is_valid_and_asks_only_for_what_it_uses(plugin):
    manifest = validate_manifest(plugin.manifest())
    assert manifest["id"] == "missing-submission-nudge"
    assert set(manifest["scopes"]) == {"assignments:read", "roster:read", "submissions:read", "settings:read",
                                       "mail:send"}
    assert manifest["subscribes"] == ["plugin.settings.changed"]  # time-based: no event but the settings one
    assert [(r["method"], r["path"], r["roles"]) for r in manifest["routes"]] == [("POST", "/jobs/{name}", ["admin"])]
    assert set(manifest["settings"]) == {"enabled", "hours_before", "timezone", "language"}
    assert all(spec.get("scope") == "course" for spec in manifest["settings"].values())
    assert manifest["settings"]["hours_before"]["default"] == 24


def test_the_job_is_hourly(plugin):
    job = plugin.scheduler.jobs["nudge"]
    assert job.cron == "7 * * * *" and job.every is None


# ---- the happy path -----------------------------------------------------------------------------------------------


async def test_students_without_a_submission_are_mailed(world):
    done = world.submit(world.students[0])
    result = await world.run()
    assert result["ok"] and result["job"] == "nudge"
    assert (result["assignments"], result["accepted"], result["errors"], result["stopped"]) == (1, 2, 0, None)
    assert world.mailed() == sorted(s["id"] for s in world.students[1:])
    assert world.fake.mails_to(world.students[0]) == []
    mail = world.fake.mails_to(world.students[1])[0]
    assert mail["kind"] == "missing_submission"
    assert mail["subject"] == "Reminder: Essay 1 is due " + (in_hours(10).strftime("%Y-%m-%d %H:%M") + " (UTC, UTC+00:00)")
    assert mail["text"].startswith("Hello Богдан,") and "\"Essay 1\"" in mail["text"]
    assert mail["link_path"] == f"/course/item?id={world.course['id']}&item={world.work['id']}"
    assert mail["dedupe_key"] == f"{world.work['id']}:20260302T220000Z"
    assert done["id"]  # the submitter got nothing


async def test_ukrainian_course_with_a_kyiv_deadline(world):
    world.fake.set_setting("language", "uk", world.course)
    world.fake.set_setting("timezone", "Europe/Kyiv", world.course)
    await world.run()
    mail = world.fake.mails_to(world.students[0])[0]
    assert mail["subject"].startswith("Нагадування: «Essay 1»") and "2026-03-03 00:00 (Europe/Kyiv, UTC+02:00)" in mail["subject"]
    assert mail["text"].startswith("Вітаємо, Олена!")


async def test_a_second_attempt_counts_as_submitted(world):
    world.submit(world.students[0], attempt=2)
    await world.run()
    assert world.students[0]["id"] not in world.mailed() and len(world.fake.mails) == 2


async def test_only_students_are_mailed(world):
    teacher = world.fake.add_user("Teo", "Teacher", role="teacher")
    world.fake.enroll(world.course, teacher, "teacher")
    assistant = world.fake.add_user("Ann", "Assistant")
    world.fake.enroll(world.course, assistant, "assistant")
    await world.run()
    assert teacher["id"] not in world.mailed() and assistant["id"] not in world.mailed() and len(world.fake.mails) == 3


async def test_one_student(fake, plugin):
    w = World(fake, plugin, students=1)
    assert (await w.run())["accepted"] == 1


async def test_empty_course_makes_no_mail_and_no_submission_call(fake, plugin):
    w = World(fake, plugin, students=0)
    result = await w.run()
    assert result["ok"] and result["assignments"] == 1 and result["accepted"] == 0 and fake.mails == []
    assert not any(c.template.endswith("/submissions") for c in fake.calls)


async def test_everybody_submitted(world):
    for s in world.students:
        world.submit(s)
    result = await world.run()
    assert result["accepted"] == 0 and world.fake.mails == []


async def test_two_assignments_due_at_the_same_moment(fake, plugin):
    w = World(fake, plugin, students=2)
    second = fake.add_assignment(w.course, title="Essay 2", due_at=in_hours(10))
    result = await w.run()
    assert result["assignments"] == 2 and result["accepted"] == 4
    assert {m["dedupe_key"].split(":")[0] for m in fake.mails} == {w.work["id"], second["id"]}


# ---- which assignments -------------------------------------------------------------------------------------------


async def test_outside_the_window_then_inside(fake, plugin):
    w = World(fake, plugin, hours=48)
    assert (await w.run())["assignments"] == 0 and fake.mails == []
    clock.advance(hours=25)  # 23 hours to go
    assert (await w.run())["accepted"] == 3


async def test_the_window_edge_is_inclusive(fake, plugin):
    w = World(fake, plugin, hours=24)
    assert (await w.run())["accepted"] == 3


async def test_closed_assignments_are_never_nudged(fake, plugin):
    w = World(fake, plugin, hours=-1)
    result = await w.run()
    assert result["assignments"] == 0 and fake.mails == []


async def test_deadline_right_now_is_closed(fake, plugin):
    w = World(fake, plugin, hours=0)
    assert (await w.run())["assignments"] == 0


async def test_no_deadline_no_reminder(fake, plugin):
    w = World(fake, plugin)
    fake.change_assignment(w.work, due_at=None)
    assert (await w.run())["assignments"] == 0 and fake.mails == []


async def test_a_draft_assignment_is_not_even_listed(fake, plugin):
    w = World(fake, plugin)
    fake.change_assignment(w.work, published=False)
    assert (await w.run())["assignments"] == 0 and fake.mails == []


async def test_a_deleted_assignment_is_gone(fake, plugin):
    w = World(fake, plugin)
    fake.delete_assignment(w.work)
    assert (await w.run())["assignments"] == 0


async def test_course_setting_widens_the_window(fake, plugin):
    w = World(fake, plugin, hours=40)
    assert (await w.run())["assignments"] == 0
    fake.set_setting("hours_before", 48, w.course)
    plugin.config.invalidate()
    assert (await w.run())["accepted"] == 3


async def test_course_setting_narrows_the_window(fake, plugin):
    w = World(fake, plugin, hours=10)
    fake.set_setting("hours_before", 5, w.course)
    plugin.config.invalidate()
    assert (await w.run())["assignments"] == 0 and fake.mails == []


async def test_courses_are_set_apart_by_their_own_settings(fake, plugin):
    a, b = World(fake, plugin, hours=40), World(fake, plugin, hours=40)
    fake.set_setting("hours_before", 48, a.course)
    plugin.config.invalidate()
    await a.run()
    assert {m["to_user_id"] for m in fake.mails} == {s["id"] for s in a.students}  # b keeps the default 24


async def test_a_disabled_course_is_skipped(fake, plugin):
    a, b = World(fake, plugin), World(fake, plugin)
    fake.set_setting("enabled", False, a.course)
    plugin.config.invalidate()
    result = await a.run()
    assert result["assignments"] == 1 and {m["to_user_id"] for m in fake.mails} == {s["id"] for s in b.students}


# ---- idempotence, moved deadlines ---------------------------------------------------------------------------------


async def test_running_again_sends_nothing_new_and_asks_the_core_less(world):
    await world.run()
    calls = len(world.fake.calls)
    again = await world.run()
    assert again["accepted"] == 0 and len(world.fake.mails) == 3
    assert not any(c.method == "POST" for c in world.fake.calls[calls:])  # no mail call at all


async def test_lost_state_is_harmless_because_the_core_dedupes(world, plugin):
    await world.run()
    for key in list(plugin.state.items("sent")):
        plugin.state.delete("sent", key)
    again = await world.run()
    assert again["accepted"] == 0 and again["skipped"] == {"duplicate": 3} and len(world.fake.mails) == 3


async def test_a_student_who_joins_later_is_reminded_once(world):
    await world.run()
    late = world.fake.add_user("Late", "Joiner")
    world.fake.enroll(world.course, late)
    clock.advance(hours=1)
    assert (await world.run())["accepted"] == 1
    assert (await world.run())["accepted"] == 0
    assert len(world.fake.mails) == 4


async def test_a_moved_deadline_reminds_again(world):
    await world.run()
    world.fake.change_assignment(world.work, due_at=in_hours(20))
    result = await world.run()
    assert result["accepted"] == 3 and len(world.fake.mails) == 6
    assert len({m["dedupe_key"] for m in world.fake.mails}) == 2


async def test_a_moved_deadline_out_of_the_window_waits_for_it(world):
    await world.run()
    world.fake.change_assignment(world.work, due_at=in_hours(72))
    assert (await world.run())["assignments"] == 0
    clock.advance(hours=50)  # 22 hours left
    assert (await world.run())["accepted"] == 3


async def test_touching_the_assignment_without_moving_the_deadline_does_not_remind(world):
    await world.run()
    world.fake.change_assignment(world.work, title="Essay 1 (revised)")
    assert (await world.run())["accepted"] == 0 and len(world.fake.mails) == 3


async def test_a_student_who_submits_after_a_failed_mail_is_not_mailed_next_hour(world):
    world.fake.fail("POST", "/mail", 500, times=1)
    first = await world.run()  # the first student's mail failed
    missed = next(s for s in world.students if world.fake.mails_to(s) == [])
    assert first["errors"] == 1
    world.submit(missed)
    assert (await world.run())["accepted"] == 0
    assert world.fake.mails_to(missed) == []


# ---- what the core refuses to mail -------------------------------------------------------------------------------


async def test_opt_out_no_address_and_disabled_are_counted_not_retried(world):
    world.fake.opt_out(world.students[0], "missing_submission")
    world.fake.users[world.students[1]["id"]]["has_address"] = False
    world.fake.users[world.students[2]["id"]]["status"] = "disabled"
    result = await world.run()
    assert result["accepted"] == 0 and result["skipped"] == {"opted_out": 1, "no_address": 1, "disabled": 1}
    posts = sum(1 for c in world.fake.calls if c.method == "POST")
    again = await world.run()
    assert again["skipped"] == {} and sum(1 for c in world.fake.calls if c.method == "POST") == posts


# ---- huge input and the limits of the core ------------------------------------------------------------------------


async def test_more_students_than_the_hourly_mail_limit_finish_in_the_next_hour(fake, plugin):
    w = World(fake, plugin, students=1)
    for i in range(599):
        fake.enroll(w.course, fake.add_user(f"S{i}", "Student"))
    first = await w.run()
    assert first["accepted"] == 500 and first["stopped"] == "core_refusing" and first["errors"] == 3
    clock.advance(hours=1, seconds=1)
    second = await w.run()
    assert second["accepted"] == 100 and second["stopped"] is None
    assert len(fake.mails) == 600 and len({m["to_user_id"] for m in fake.mails}) == 600


async def test_one_person_over_the_daily_limit_does_not_block_the_others(world):
    world.fake.fail("POST", "/mail", 429, times=1, retry_after=3600)
    result = await world.run()
    assert result["accepted"] == 2 and result["errors"] == 1 and result["stopped"] is None
    clock.advance(hours=1)
    assert (await world.run())["accepted"] == 1 and len(world.fake.mails) == 3


async def test_mail_not_configured_stops_the_run_and_resumes_later(world):
    world.fake.mail_configured = False
    result = await world.run()
    assert result["ok"] and result["stopped"] == "mail_unavailable" and result["accepted"] == 0
    world.fake.mail_configured = True
    assert (await world.run())["accepted"] == 3


async def test_mail_scope_not_granted_stops_after_three_refusals(fake, plugin):
    w = World(fake, plugin, students=5)
    fake.grant(scopes={"assignments:read", "roster:read", "submissions:read", "settings:read"})
    result = await w.run()
    assert result["stopped"] == "core_refusing" and result["errors"] == 3 and fake.mails == []


async def test_mail_server_error_is_not_resent_blindly_and_is_tried_next_hour(world):
    world.fake.fail("POST", "/mail", 500, times=1)
    result = await world.run()
    assert result["accepted"] == 2 and result["errors"] == 1
    assert (await world.run())["accepted"] == 1 and len(world.fake.mails) == 3


# ---- the core misbehaves while reading ---------------------------------------------------------------------------


async def test_a_busy_core_is_waited_for(world):
    world.fake.fail("GET", "/plugin-api/assignments", 429, times=1, retry_after=1)
    assert (await world.run())["accepted"] == 3
    assert world.fake.slept == [1.0]


async def test_a_core_that_stays_down_fails_the_job_without_mail(world, plugin):
    world.fake.fail("GET", "/plugin-api/assignments", 500, times=20)
    result = await plugin.scheduler.run("nudge")
    assert result == {"job": "nudge", "ok": False, "error": "ServerError"} and world.fake.mails == []
    world.fake.slept.clear()
    world.fake._failures.clear()
    assert (await world.run())["accepted"] == 3  # the next hour is fine


async def test_a_long_rate_limit_fails_the_job_for_this_hour(world, plugin):
    world.fake.fail("GET", "/plugin-api/assignments", 429, times=1, retry_after=3600)
    result = await plugin.scheduler.run("nudge")
    assert result["ok"] is False and result["error"] == "RateLimited" and world.fake.slept == []


async def test_a_vanished_course_is_skipped_and_the_others_go_on(fake, plugin):
    first, second = World(fake, plugin, hours=5), World(fake, plugin, hours=6)
    fake.fail("GET", "/members", 404, times=1)
    result = await first.run()
    assert result["ok"] and result["errors"] == 1 and result["assignments"] == 2 and result["accepted"] == 3
    assert {m["to_user_id"] for m in fake.mails} == {s["id"] for s in second.students}
    assert (await first.run())["accepted"] == 3  # the next hour the first one is read again


async def test_a_course_outside_the_grant_is_skipped(fake, plugin):
    first, second = World(fake, plugin, hours=5), World(fake, plugin, hours=6)
    fake.fail("GET", "/members", 403, times=1)
    result = await first.run()
    assert result["errors"] == 1 and result["accepted"] == 3


async def test_a_failing_submission_list_does_not_mail_everyone_as_if_nobody_submitted(world):
    world.submit(world.students[0])
    world.fake.fail("GET", "/submissions", 500, times=10)
    result = await world.run()
    assert result["errors"] == 1 and world.fake.mails == []
    world.fake._failures.clear()
    assert (await world.run())["accepted"] == 2 and world.students[0]["id"] not in world.mailed()


async def test_settings_unreadable_means_defaults(world):
    world.fake.fail("GET", "/plugin-api/settings", 500, times=20)
    assert (await world.run())["accepted"] == 3


async def test_a_bad_timezone_setting_shows_utc(world, plugin):
    plugin.config.invalidate()
    world.fake.course_values[world.course["id"]] = {"timezone": "Mars/Base"}  # a string the core accepts
    await world.run()
    assert "(UTC, UTC+00:00)" in world.fake.mails[0]["subject"]


# ---- events, routes, signatures -----------------------------------------------------------------------------------


async def test_settings_changed_event_drops_the_cache_and_a_redelivery_is_ignored(world, plugin):
    world.fake.set_setting("hours_before", 5, world.course)
    plugin.config.invalidate()
    assert (await world.run())["assignments"] == 0
    world.fake.set_setting("hours_before", 20, world.course)  # the plugin still holds the cached 5
    assert (await world.run())["assignments"] == 0
    first = await world.fake.deliver(plugin, "plugin.settings.changed", {}, event_id="same-one")
    second = await world.fake.deliver(plugin, "plugin.settings.changed", {}, event_id="same-one")
    assert first.status_code == second.status_code == 202
    assert (await world.run())["accepted"] == 3


async def test_an_event_with_a_bad_signature_is_refused(fake, plugin):
    body, headers = signed_event("not-the-secret", "plugin.settings.changed", {})
    async with fake._plugin_http(plugin) as http:
        response = await http.post("/events", content=body, headers=headers)
    assert response.status_code == 401


async def test_the_job_route_refuses_a_bad_signature_and_a_stale_one(world, plugin):
    admin = world.fake.admin
    async with world.fake._plugin_http(plugin) as http:
        forged = signed_call_headers("not-the-secret", "POST", "/jobs/nudge", user=admin["id"], role="admin")
        assert (await http.post("/jobs/nudge", headers=forged)).status_code == 401
        old = signed_call_headers(world.fake.secret, "POST", "/jobs/nudge", user=admin["id"], role="admin",
                                  timestamp=clock.timestamp() - 3600)
        assert (await http.post("/jobs/nudge", headers=old)).status_code == 401
        anonymous = signed_call_headers(world.fake.secret, "POST", "/jobs/nudge")
        assert (await http.post("/jobs/nudge", headers=anonymous)).status_code == 403
    assert world.fake.mails == []


async def test_only_an_administrator_runs_the_job(world, plugin):
    teacher = world.fake.add_user("Teo", "Teacher", role="teacher")
    for person in (teacher, world.students[0]):
        response = await world.fake.call(plugin, "POST", "/jobs/nudge", user=person)
        assert response.status_code == 403
    assert world.fake.mails == []
    assert (await world.fake.call(plugin, "POST", "/jobs/nope", user=world.fake.admin)).status_code == 404
    assert (await world.fake.call(plugin, "POST", "/jobs/nudge")).status_code == 401


async def test_the_job_route_answers_a_small_json_result(world, plugin):
    response = await world.fake.call(plugin, "POST", "/jobs/nudge", user=world.fake.admin)
    assert response.status_code == 200
    assert response.json() == {"assignments": 1, "accepted": 3, "skipped": {}, "errors": 0, "stopped": None,
                               "job": "nudge", "ok": True}


async def test_health_shows_no_secret(plugin, fake):
    async with fake._plugin_http(plugin) as http:
        text = (await http.get("/health")).text
    assert fake.secret not in text and fake.token not in text and "nudge" in text


# ---- privacy ------------------------------------------------------------------------------------------------------


async def test_logs_carry_no_names_addresses_or_tokens(world, capsys):
    world.fake.fail("POST", "/mail", 500, times=1)
    await world.run()
    out = capsys.readouterr().out
    assert out  # it did log something
    for secret in ("Олена", "Богдан", "Шевченко", "@", world.fake.token, world.fake.secret, "Essay 1"):
        assert secret not in out


async def test_mails_carry_no_address_and_the_report_scope_is_not_requested(world, plugin):
    await world.run()
    for mail in world.fake.mails:
        assert "@" not in mail["subject"] + mail["text"]
    assert "reports:write" not in plugin.manifest()["scopes"]
