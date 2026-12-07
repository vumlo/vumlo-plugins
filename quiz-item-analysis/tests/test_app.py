"""The plugin end to end against FakeCore: events, the debounce, jobs, the report, settings, and a core that fails."""

import importlib
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.cron import CronTrigger

from vumlo_plugins import clock, validate_manifest
from vumlo_plugins.signing import sign
from vumlo_plugins.testing import signed_event

app_module = importlib.import_module("quiz-item-analysis.app")
plugin = app_module.plugin

KEY = "item-analysis"


def puts(fake):
    return [c for c in fake.calls if c.method == "PUT" and "/reports/" in c.template]


async def analyse(world):
    """Deliver the event, let the quiet period pass, run the flush job: what happens after a class finished."""
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    clock.advance(minutes=5)
    return await world.fake.run_job(plugin, "flush-pending")


# ---- the manifest ------------------------------------------------------------------------------------------------


def test_the_manifest_declares_only_what_the_plugin_uses():
    manifest = validate_manifest(plugin.manifest())
    assert manifest["id"] == "quiz-item-analysis"
    assert sorted(manifest["scopes"]) == ["assignments:read", "attempts:read", "reports:write", "settings:read",
                                          "submissions:read"]
    assert manifest["subscribes"] == ["attempt.autograded", "plugin.settings.changed"]
    assert [(r["method"], r["path"], r["roles"]) for r in manifest["routes"]] == [("POST", "/jobs/{name}", ["admin"])]
    assert set(plugin.scheduler.jobs) == {"flush-pending", "nightly"}
    assert set(manifest["settings"]) == {"min_attempts", "easy_threshold", "hard_threshold", "attempt_policy",
                                         "debounce_minutes"}
    assert all("default" in spec for spec in manifest["settings"].values())


# ---- the happy path ----------------------------------------------------------------------------------------------


async def test_a_class_is_analysed_after_the_quiet_period_and_the_report_is_for_staff_to_read(world):
    world.class_of(12)
    assert await analyse(world) == {"reported": 1, "job": "flush-pending", "ok": True}
    report = world.report()
    assert report["summary"] == "12 students, 3 questions analysed: no question flagged"
    display = report["data"]["display"]
    assert display["title"] == "Quiz item analysis" and display["level"] == "ok"
    columns = display["table"]["columns"]
    assert columns[:2] == ["#", "Question"] and display["table"]["rows"]
    rows = {row[0]: row for row in display["table"]["rows"]}
    assert set(rows) == {1, 2, 3}                       # the essay (4) is not analysed
    assert rows[1][1] == "Яка столиця України?"          # Cyrillic prompt as the label
    assert rows[1][3] == 12 and isinstance(rows[1][4], float) and isinstance(rows[1][5], float)
    assert "a " in rows[1][7] and "*" in rows[1][7]      # option 'a' is the inferred key of q1
    facts = {f["label"]: f["value"] for f in display["facts"]}
    assert facts["Students"] == "12" and facts["Manually graded, not analysed"] == "1"
    assert facts["Answers read"] == "12 of 12" and facts["Upper and lower group"] == "3 students each (27%)"
    assert fake_reports_for(world) == {KEY}


def fake_reports_for(world):
    return set(world.fake.reports_for("assignment", world.work))


async def test_the_numbers_are_those_of_the_pure_computation(world):
    world.class_of(12)
    await analyse(world)
    rows = {r[0]: r for r in world.report()["data"]["display"]["table"]["rows"]}
    # q1 is known by students 4..11 (8 of 12); the weak third (0..3) misses it
    assert rows[1][4] == pytest.approx(0.67, abs=0.005)
    assert rows[1][5] == pytest.approx(1.0)          # the top 3 all got it, the bottom 3 none
    assert rows[3][4] == pytest.approx(0.75)         # q3: known by 9 of 12


async def test_the_report_has_no_student_and_no_address(world):
    world.class_of(12)
    await analyse(world)
    body = json.dumps(world.report(), ensure_ascii=False)
    for student in world.students:
        assert student["id"] not in body and student["name"] not in body
    assert "@" not in body and world.fake.token not in body


async def test_nothing_is_mailed(world):
    world.class_of(12)
    await analyse(world)
    assert world.fake.mails == [] and not [c for c in world.fake.calls if "/mail" in c.template]


# ---- the debounce ------------------------------------------------------------------------------------------------


async def test_the_event_only_notes_the_quiz_and_calls_nothing(world):
    world.class_of(12)
    response = await world.fake.deliver(plugin, "attempt.autograded", world.event(), wait=False)
    assert response.status_code == 202
    await plugin.drain()
    assert world.fake.calls == []
    assert list(plugin.state.items("pending")) == [world.work["id"]]


async def test_nothing_is_analysed_before_the_class_has_been_quiet(world):
    world.class_of(12)
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    clock.advance(minutes=4, seconds=59)
    assert await world.fake.run_job(plugin, "flush-pending") == {"waiting": 1, "job": "flush-pending", "ok": True}
    assert world.report() is None
    clock.advance(seconds=1)
    assert (await world.fake.run_job(plugin, "flush-pending"))["reported"] == 1


async def test_every_new_attempt_restarts_the_quiet_period(world):
    world.class_of(12)
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    clock.advance(minutes=4)
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    clock.advance(minutes=4)
    assert (await world.fake.run_job(plugin, "flush-pending"))["waiting"] == 1
    clock.advance(minutes=1)
    assert (await world.fake.run_job(plugin, "flush-pending"))["reported"] == 1


async def test_a_class_that_never_goes_quiet_is_still_analysed_within_half_an_hour(world):
    world.class_of(12)
    for _ in range(7):  # an attempt every 4 minutes for 28 minutes: never 5 quiet minutes in a row
        await world.fake.deliver(plugin, "attempt.autograded", world.event())
        clock.advance(minutes=4)
        assert (await world.fake.run_job(plugin, "flush-pending"))["waiting"] == 1
    assert world.report() is None
    clock.advance(minutes=2)       # 30 minutes after the first attempt of this wave
    assert (await world.fake.run_job(plugin, "flush-pending"))["reported"] == 1


async def test_the_quiet_period_is_a_setting(world):
    world.class_of(12)
    world.fake.set_setting("debounce_minutes", 0)
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    assert (await world.fake.run_job(plugin, "flush-pending"))["reported"] == 1


async def test_an_attempt_that_arrives_during_the_analysis_is_not_forgotten(world, monkeypatch):
    world.class_of(12)
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    clock.advance(minutes=6)
    original = app_module.analyze_assignment

    async def meanwhile(assignment_id, attempts=None):
        outcome = await original(assignment_id, attempts)
        clock.advance(seconds=10)
        await world.fake.deliver(plugin, "attempt.autograded", world.event())
        return outcome

    monkeypatch.setattr(app_module, "analyze_assignment", meanwhile)
    await world.fake.run_job(plugin, "flush-pending")
    assert plugin.state.get("pending", world.work["id"]) is not None  # still pending: a newer event arrived


# ---- idempotence and duplicate delivery -------------------------------------------------------------------------


async def test_the_same_event_twice_and_two_events_make_one_analysis(world):
    world.class_of(12)
    for event_id in ("e1", "e1", "e2"):
        await world.fake.deliver(plugin, "attempt.autograded", world.event(), event_id=event_id)
    clock.advance(minutes=5)
    await world.fake.run_job(plugin, "flush-pending")
    assert len(puts(world.fake)) == 1
    again = await world.fake.run_job(plugin, "flush-pending")        # nothing pending any more
    assert again == {"job": "flush-pending", "ok": True} and len(puts(world.fake)) == 1


async def test_an_unchanged_quiz_is_not_analysed_again(world):
    world.class_of(12)
    await analyse(world)
    assert (await analyse(world))["unchanged"] == 1
    assert (await world.fake.run_job(plugin, "nightly")) == {"quizzes": 1, "unchanged": 1, "job": "nightly", "ok": True}
    assert len(puts(world.fake)) == 1


async def test_a_new_attempt_replaces_the_report_under_the_same_key(world):
    world.class_of(12)
    await analyse(world)
    first = world.report()["summary"]
    world.attempt({"q1": 0, "q2": 0, "q3": 0}, {"q1": ["b"], "q2": ["a"], "q3": "0"}, minutes=60)
    await analyse(world)
    assert world.report()["summary"] != first or "13 students" in world.report()["summary"]
    assert len(puts(world.fake)) == 2 and fake_reports_for(world) == {KEY}


async def test_answers_are_read_once_per_attempt(world):
    world.class_of(12)
    await analyse(world)
    world.attempt({"q1": 1, "q2": 2, "q3": 1}, {"q1": ["a"], "q2": ["b", "c"], "q3": "4"}, minutes=60)
    def reads():
        return [c for c in world.fake.calls if c.method == "GET" and "/submissions/" in c.template]
    assert len(reads()) == 12
    await analyse(world)
    assert len(reads()) == 13                                          # only the new attempt was read


# ---- too few attempts, none, not a quiz ------------------------------------------------------------------------


async def test_below_the_minimum_the_report_says_it_is_waiting_and_reads_no_answers(world):
    world.class_of(9)
    await analyse(world)
    report = world.report()
    assert report["summary"].startswith("Waiting for more attempts: 9 of 10")
    assert report["data"]["display"]["level"] == "info" and "table" not in report["data"]["display"]
    assert not [c for c in world.fake.calls if "/submissions/" in c.template]


async def test_the_minimum_is_a_course_setting(world):
    world.fake.set_setting("min_attempts", 4, world.course)
    world.class_of(5)
    await analyse(world)
    assert world.report()["data"]["display"]["table"]["rows"]


async def test_a_quiz_nobody_took_has_no_report_and_costs_no_write(world):
    assert await analyse(world) == {"empty": 1, "job": "flush-pending", "ok": True}
    assert world.report() is None and puts(world.fake) == []


async def test_a_one_student_course_waits_for_more(world):
    world.class_of(1)
    await analyse(world)
    assert world.report()["summary"].startswith("Waiting for more attempts: 1 of 10")


async def test_a_report_that_was_written_is_removed_when_the_attempts_are_gone(world):
    world.class_of(12)
    await analyse(world)
    world.fake.attempts.clear()
    await analyse(world)
    assert world.report() is None


async def test_an_assignment_that_is_not_a_quiz_is_skipped_and_forgotten(world):
    text = world.fake.add_assignment(world.course, kind="text")
    await world.fake.deliver(plugin, "attempt.autograded", world.event(text))
    clock.advance(minutes=5)
    assert await world.fake.run_job(plugin, "flush-pending") == {"skipped": 1, "job": "flush-pending", "ok": True}
    assert plugin.state.items("pending") == {}


async def test_a_quiz_with_only_manual_questions_gets_an_info_report(world):
    config = {"v": 1, "questions": [{"id": "e1", "type": "long_text", "points": "5", "prompt": {"text": "x"}}]}
    work = world.new_quiz(config)
    for i in range(12):
        world.attempt({"e1": 3}, {}, work=work, minutes=i)
    await analyse_work(world, work)
    assert world.report(work)["summary"] == "This quiz has no automatically scored question to analyse."


async def analyse_work(world, work):
    await world.fake.deliver(plugin, "attempt.autograded", world.event(work))
    clock.advance(minutes=5)
    return await world.fake.run_job(plugin, "flush-pending")


async def test_an_event_without_a_usable_assignment_id_is_dropped(world, capsys):
    for data in ({}, {"assignment_id": "../x"}, {"assignment_id": 5}, {"assignment_id": None}):
        assert (await world.fake.deliver(plugin, "attempt.autograded", data)).status_code == 202
    assert plugin.state.items("pending") == {}
    assert world.fake.calls == []


# ---- settings ---------------------------------------------------------------------------------------------------


async def test_thresholds_come_from_the_course_settings(world):
    world.class_of(12)
    world.fake.set_setting("easy_threshold", 0.6, world.course)
    world.fake.set_setting("hard_threshold", 0.1, world.course)
    await analyse(world)
    rows = {r[0]: r for r in world.report()["data"]["display"]["table"]["rows"]}
    assert "too easy" in rows[3][6] and "too easy" in rows[1][6]      # 0.75 and 0.67 are above 0.6


def test_contradicting_thresholds_and_junk_fall_back_to_the_defaults():
    defaults = app_module.thresholds({})
    assert defaults == {"easy": 0.9, "hard": 0.2, "policy": "first", "minimum": 10}
    assert app_module.thresholds({"easy_threshold": 0.3, "hard_threshold": 0.4}) == defaults
    assert app_module.thresholds({"easy_threshold": "x", "hard_threshold": None, "attempt_policy": "random",
                                  "min_attempts": -3}) == defaults
    assert app_module.thresholds({"easy_threshold": 0.8, "hard_threshold": 0.3, "attempt_policy": "best",
                                  "min_attempts": 20}) == {"easy": 0.8, "hard": 0.3, "policy": "best", "minimum": 20}


async def test_the_attempt_policy_decides_which_attempt_counts(world):
    world.fake.set_setting("min_attempts", 4, world.course)
    for i in range(6):
        student = world.fake.add_user(f"S{i}", "T")
        world.fake.enroll(world.course, student)
        world.attempt({"q1": 0, "q2": 0, "q3": 0}, {"q1": ["b"]}, student=student, attempt=1, minutes=i)
        world.attempt({"q1": 1, "q2": 0, "q3": 0}, {"q1": ["a"]}, student=student, attempt=2, minutes=10 + i)
    await analyse(world)
    first = {r[0]: r for r in world.report()["data"]["display"]["table"]["rows"]}[1]
    assert first[4] == 0 and "too hard" in first[6]
    world.fake.set_setting("attempt_policy", "last", world.course)
    plugin.config.invalidate()
    await analyse(world)
    last = {r[0]: r for r in world.report()["data"]["display"]["table"]["rows"]}[1]
    assert last[4] == 1 and "too easy" in last[6]       # the setting also changed the signature: it was recomputed


# ---- the nightly job --------------------------------------------------------------------------------------------


async def test_the_nightly_job_analyses_every_quiz_that_changed_and_ignores_the_rest(world):
    world.class_of(12)
    other = world.new_quiz()
    for i in range(10):
        world.attempt({"q1": i % 2, "q2": i % 3, "q3": 1}, {"q1": ["a"]}, work=other, minutes=i)
    world.fake.add_assignment(world.course, kind="text")
    world.fake.add_assignment(world.course, kind="quiz")        # a quiz nobody took
    result = await world.fake.run_job(plugin, "nightly")
    assert result == {"quizzes": 3, "reported": 2, "empty": 1, "job": "nightly", "ok": True}
    assert world.report() and world.report(other)
    assert (await world.fake.run_job(plugin, "nightly"))["unchanged"] == 3


async def test_a_nightly_run_on_an_empty_institution_is_quiet(world):
    world.fake.assignments.clear()
    assert await world.fake.run_job(plugin, "nightly") == {"quizzes": 0, "job": "nightly", "ok": True}


async def test_the_nightly_job_picks_up_what_a_lost_event_would_have_missed(world):
    world.class_of(12)                      # no event was ever delivered
    await world.fake.run_job(plugin, "nightly")
    assert world.report() is not None


async def test_jobs_run_only_for_administrators_and_with_a_valid_signature(world):
    assert (await world.fake.call(plugin, "POST", "/jobs/nightly", user=world.teacher)).status_code == 403
    assert (await world.fake.call(plugin, "POST", "/jobs/nightly")).status_code == 401
    assert (await world.fake.call(plugin, "POST", "/jobs/nope", user=world.fake.admin)).status_code == 404
    async with world.fake._plugin_http(plugin) as http:
        assert (await http.post("/jobs/nightly")).status_code == 401
        forged = {"x-vumlo-timestamp": str(clock.timestamp()), "x-vumlo-nonce": "n", "x-vumlo-user": world.fake.admin["id"],
                  "x-vumlo-role": "admin", "x-vumlo-signature": "sha256=" + "0" * 64}
        assert (await http.post("/jobs/nightly", headers=forged)).status_code == 401
    assert world.fake.calls == []


# ---- a bad signature --------------------------------------------------------------------------------------------


async def test_events_with_a_bad_signature_are_refused_and_change_nothing(world):
    body, headers = signed_event("not-the-secret", "attempt.autograded", world.event())
    async with world.fake._plugin_http(plugin) as http:
        assert (await http.post("/events", content=body, headers=headers)).status_code == 401
        good, good_headers = signed_event(world.fake.secret, "attempt.autograded", world.event())
        assert (await http.post("/events", content=good + b" ", headers=good_headers)).status_code == 401
    assert plugin.state.items("pending") == {}


# ---- a core that fails ------------------------------------------------------------------------------------------


async def test_a_429_is_retried_after_its_retry_after(world):
    world.class_of(12)
    world.fake.fail("GET", "/attempts", 429, times=2, retry_after=2)
    assert (await analyse(world))["reported"] == 1
    assert world.fake.slept == [2.0, 2.0] and world.report() is not None


async def test_a_core_that_keeps_saying_429_leaves_the_quiz_pending_and_the_next_run_succeeds(world):
    world.class_of(12)
    world.fake.fail("GET", "/attempts", 429, times=10, retry_after=1)
    assert await analyse(world) == {"failed": 1, "job": "flush-pending", "ok": True}
    assert world.report() is None and list(plugin.state.items("pending")) == [world.work["id"]]
    world.fake._failures.clear()
    assert (await world.fake.run_job(plugin, "flush-pending"))["reported"] == 1
    assert plugin.state.items("pending") == {}


async def test_a_500_is_retried_and_a_persistent_one_is_not_a_report(world):
    world.class_of(12)
    world.fake.fail("GET", f"/assignments/{world.work['id']}/attempts", 500, times=1)
    assert (await analyse(world))["reported"] == 1
    other = world.new_quiz()
    for i in range(12):
        world.attempt({"q1": 1, "q2": 1, "q3": 1}, {}, work=other, minutes=i)
    world.fake.fail("GET", f"/assignments/{other['id']}", 500, times=10)
    result = await analyse_work(world, other)
    assert result["failed"] == 1 and world.report(other) is None


async def test_a_failing_report_write_is_not_remembered_as_done(world):
    world.class_of(12)
    world.fake.fail("PUT", "/reports/", 503, times=10)
    assert (await analyse(world))["failed"] == 1
    world.fake._failures.clear()
    assert (await world.fake.run_job(plugin, "flush-pending"))["reported"] == 1


async def test_a_quiz_that_vanished_404_is_skipped_not_retried_for_ever(world):
    world.class_of(12)
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    world.fake.delete_assignment(world.work)
    clock.advance(minutes=5)
    assert (await world.fake.run_job(plugin, "flush-pending"))["skipped"] == 1
    assert plugin.state.items("pending") == {}


async def test_a_course_outside_the_grant_403_is_skipped(world):
    world.class_of(12)
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    world.fake.grant(courses=[])
    clock.advance(minutes=5)
    assert (await world.fake.run_job(plugin, "flush-pending"))["skipped"] == 1
    assert plugin.state.items("pending") == {}


async def test_a_submission_that_is_gone_only_costs_its_options(world):
    rows = world.class_of(12)
    del world.fake.submissions[rows[0]["id"]]
    await analyse(world)
    facts = {f["label"]: f["value"] for f in world.report()["data"]["display"]["facts"]}
    assert facts["Answers read"] == "11 of 12"
    assert world.report()["data"]["display"]["table"]["rows"]


async def test_a_submission_read_that_fails_fails_the_whole_analysis(world):
    world.class_of(12)
    world.fake.fail("GET", "/submissions/", 500, times=100)
    assert (await analyse(world))["failed"] == 1
    assert world.report() is None


async def test_without_the_submissions_scope_the_scores_are_still_analysed_and_asked_for_once(world):
    world.class_of(12)
    world.fake.grant(scopes={"attempts:read", "assignments:read", "reports:write", "settings:read"})
    await analyse(world)
    facts = {f["label"]: f["value"] for f in world.report()["data"]["display"]["facts"]}
    assert facts["Answers read"] == "0 of 12"
    assert len([c for c in world.fake.calls if "/submissions/" in c.template]) <= 8   # not one per attempt


# ---- big and long ---------------------------------------------------------------------------------------------


async def test_a_large_class_is_paginated_and_analysed(world):
    world.class_of(260)                     # six pages of attempts, 260 submissions read
    await analyse(world)
    facts = {f["label"]: f["value"] for f in world.report()["data"]["display"]["facts"]}
    assert facts["Students"] == "260" and facts["Answers read"] == "260 of 260"
    assert facts["Upper and lower group"] == "70 students each (27%)"


async def test_more_students_than_the_limit_are_cut_and_the_report_says_so(world, monkeypatch):
    monkeypatch.setattr(app_module.ia, "MAX_STUDENTS", 15)
    world.class_of(20)
    await analyse(world)
    facts = {f["label"]: f["value"] for f in world.report()["data"]["display"]["facts"]}
    assert facts["Students"] == "15" and "first 15" in facts["Students not analysed"]


async def test_a_quiz_of_a_hundred_questions_fits_the_report_and_keeps_the_flagged_ones(world):
    letters = "abcdefghij"
    questions = [{"id": f"k{i}", "type": "single_choice", "points": "1", "prompt": {"text": "питання " * 30 + str(i)},
                  "options": [{"id": o} for o in letters]} for i in range(100)]
    work = world.new_quiz({"v": 1, "questions": questions})
    for s in range(30):
        right = {f"k{i}": s >= 15 if i >= 90 else (s + i) % 2 == 0 for i in range(100)}  # the last ten: the strong only
        scores = {k: int(v) for k, v in right.items()}
        answers = {k: [letters[(s + n) % 10]] for n, k in enumerate(right)}
        world.attempt({**scores, "k0": 1, "k1": 1}, answers, work=work, minutes=s)     # k0, k1: everybody is right
    await analyse_work(world, work)
    report = world.report(work)
    display = report["data"]["display"]
    assert len(json.dumps(report["data"], separators=(",", ":"), ensure_ascii=False).encode()) <= 16 * 1024  # as the core counts
    assert "More rows" in {f["label"] for f in display["facts"]}                       # the table was cut to fit
    rows = display["table"]["rows"]
    flagged = [row[6] != "-" for row in rows]
    assert any(flagged) and flagged == sorted(flagged, reverse=True)   # flagged rows first, so the cut spares them
    assert all(row[1] for row in rows) and len(rows) < 100


# ---- time -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("zone,days", [
    ("Europe/Kyiv", ["2026-03-28", "2026-03-29", "2026-03-30", "2026-10-24", "2026-10-25", "2026-10-26"]),
    ("Europe/Berlin", ["2026-03-29", "2026-10-25"]),
    ("America/New_York", ["2026-03-08", "2026-11-01"]),
    ("Australia/Sydney", ["2026-04-05", "2026-10-04"]),
])
def test_the_nightly_time_exists_exactly_once_on_the_days_the_clocks_change(zone, days):
    cron = plugin.scheduler.jobs["nightly"].cron
    trigger = CronTrigger.from_crontab(cron, timezone=ZoneInfo(zone))
    from datetime import datetime, timedelta
    for day in days:
        start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(zone))
        fires, moment = [], None
        cursor = start
        while True:
            moment = trigger.get_next_fire_time(None, cursor)
            if moment is None or moment >= start + timedelta(hours=24):
                break
            fires.append(moment)
            cursor = moment + timedelta(seconds=1)
        assert len(fires) == 1, (zone, day, fires)


async def test_the_quiet_period_counts_real_seconds_across_a_clock_change(world):
    # 2026-03-29 00:30 UTC is 02:30 in Kyiv; one hour later Kyiv's clock jumps from 03:00 to 04:00. Epoch seconds
    # do not notice: 5 minutes after the last attempt it is due, in any zone.
    clock.freeze("2026-03-29T00:58:00Z")
    world.class_of(12)
    await world.fake.deliver(plugin, "attempt.autograded", world.event())
    clock.advance(minutes=3)       # 01:01 UTC: Kyiv is now on summer time
    assert (await world.fake.run_job(plugin, "flush-pending"))["waiting"] == 1
    clock.advance(minutes=2)
    assert (await world.fake.run_job(plugin, "flush-pending"))["reported"] == 1


# ---- logs -------------------------------------------------------------------------------------------------------


async def test_the_logs_name_no_student_and_no_secret(world, capsys):
    world.class_of(12)
    world.fake.fail("GET", "/attempts", 429, times=10, retry_after=1)
    await analyse(world)
    world.fake._failures.clear()
    await world.fake.run_job(plugin, "flush-pending")
    out = capsys.readouterr().out
    assert out and world.fake.token not in out and world.fake.secret not in out
    for student in world.students:
        assert student["id"] not in out and student["name"] not in out
    assert all(json.loads(line)["plugin"] == "quiz-item-analysis" for line in out.splitlines())
    assert "quiz not analysed yet" in out
