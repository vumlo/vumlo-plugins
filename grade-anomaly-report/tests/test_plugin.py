"""The plugin against FakeCore: events in, reports out, and what happens when the core misbehaves."""

import asyncio
import json
import time

import pytest

from vumlo_plugins import validate_manifest
from vumlo_plugins.testing import signed_event

KEY = "grade-anomalies"
NORMAL = [70, 72, 68, 71, 69, 70, 73, 67, 70, 65]
CYRILLIC = [("Олена", "Ковальчук"), ("Іван", "Мельник"), ("Оксана", "Шевченко"), ("Андрій", "Бондаренко"),
            ("Марія", "Ткаченко"), ("Петро", "Кравчук"), ("Ірина", "Олійник"), ("Тарас", "Шевчук"),
            ("Наталія", "Поліщук"), ("Юрій", "Лисенко")]


def event(world, student=None, assignment=None):
    return {"course_id": world.course["id"], "assignment_id": (assignment or world.work)["id"],
            "student_id": (student or world.teacher)["id"]}


async def publish(world, plugin, student=None, assignment=None, **kw):
    return await world.fake.deliver(plugin, "grade.published", event(world, student, assignment), **kw)


def puts(fake):
    return [c for c in fake.calls if c.method == "PUT"]


def assignment_report(world, work=None):
    return world.fake.report("assignment", work or world.work, KEY)


def course_report(world):
    return world.fake.report("course", world.course, KEY)


def display(report):
    return report["data"]["display"]


# ---- the plugin as the core sees it --------------------------------------------------------------------------


def test_the_manifest_is_valid_small_and_honest(plugin):
    manifest = validate_manifest(plugin.manifest())
    assert manifest["id"] == "grade-anomaly-report"
    assert manifest["subscribes"] == ["grade.published", "plugin.settings.changed"]
    assert sorted(manifest["scopes"]) == ["assignments:read", "grades:read", "reports:write", "roster:read",
                                          "settings:read"]
    assert {(r["method"], r["path"], tuple(r["roles"])) for r in manifest["routes"]} == {
        ("POST", "/jobs/{name}", ("admin",))}
    assert all(s["scope"] == "course" and "default" in s for s in manifest["settings"].values())


async def test_the_server_starts_with_its_scheduler_and_stops(plugin, fake):
    async with plugin.app.router.lifespan_context(plugin.app):
        assert plugin.scheduler._scheduler is not None
        async with fake._plugin_http(plugin) as http:
            health = (await http.get("/health")).json()
    assert health["jobs"] == ["retry-pending"] and plugin.scheduler._scheduler is None


# ---- the happy path ------------------------------------------------------------------------------------------


async def test_a_published_grade_writes_the_assignment_and_the_course_report(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL[:9] + [5])
    response = await publish(world, plugin, people[0])
    assert response.status_code == 202
    report = assignment_report(world)
    assert report["summary"] == "Anomalies in 10 grades: 1 outlier (1 low, 0 high)."
    shown = display(report)
    assert shown["level"] == "warn" and shown["title"] == "Grade anomalies"
    assert shown["table"]["columns"] == ["Student", "Points", "Percent", "Why"]
    row = shown["table"]["rows"][0]
    assert row[0] == "Юрій Л." and row[1] == 5 and row[2] == 5.0 and row[3].startswith("low outlier")
    facts = {f["label"]: f["value"] for f in shown["facts"]}
    assert facts["Graded"] == "10" and facts["Median"] == "70.0%" and facts["Outlier rule"].endswith("3.5")
    course = course_report(world)
    assert display(course)["table"]["rows"] == [["Homework 1", 10, 63.5, 70.0, "outliers (1)"]]
    assert display(course)["level"] == "warn" and course["summary"].startswith("1 of 1 assignments")
    assert sorted(world.fake.reports_for("assignment", world.work)) == [KEY]


async def test_a_clean_class_is_ok_and_has_no_table(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, [55, 62, 70, 74, 78, 81, 85, 90, 66, 72])
    await publish(world, plugin, people[0])
    report = assignment_report(world)
    assert report["summary"] == "No anomalies in 10 grades." and display(report)["level"] == "ok"
    assert "table" not in display(report)
    assert display(course_report(world))["level"] == "ok"


async def test_identical_grades_are_an_alert(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, [70] * 10)
    await publish(world, plugin, people[0])
    report = assignment_report(world)
    assert display(report)["level"] == "alert" and "share one grade (70.0%)" in report["summary"]


async def test_piles_at_zero_and_at_the_maximum(world, plugin):
    people = world.enrol(CYRILLIC)
    other = world.fake.add_assignment(world.course, title="Квіз", max_points=10)
    world.grade(world.work, people, [0, 0, 0, 0, 60, 70, 80, 75, 65, 85])
    world.grade(other, people, [10, 10, 10, 10, 10, 6, 7, 8, 5, 9])
    await publish(world, plugin, people[0])
    await publish(world, plugin, people[0], assignment=other, event_id="second")
    assert "4 grades at zero" in assignment_report(world)["summary"]
    assert "5 grades at the maximum" in assignment_report(world, other)["summary"]
    rows = {r[0]: r for r in display(course_report(world))["table"]["rows"]}
    assert "pile-up at zero" in rows["Homework 1"][4] and "pile-up at the maximum" in rows["Квіз"][4]


async def test_late_grading_with_the_deadline_in_another_offset(world, plugin):
    people = world.enrol(CYRILLIC)
    work = world.fake.add_assignment(world.course, title="Esej", due_at="2026-03-28T23:59:00+02:00")
    world.grade(work, people[:5], [60, 62, 64, 66, 68], published="2026-04-12T00:59:00+03:00")  # exactly 14 days
    world.grade(work, people[5:], [61, 63, 65, 67, 69], published="2026-04-12T01:00:00+03:00")  # a minute more
    await publish(world, plugin, people[0], assignment=work)
    report = assignment_report(world, work)
    assert "5 graded more than 14 days after the deadline" in report["summary"]
    assert len(display(report)["table"]["rows"]) == 5
    assert all("days after the deadline" in r[3] for r in display(report)["table"]["rows"])


async def test_no_deadline_means_no_late_grading(world, plugin):
    people = world.enrol(CYRILLIC)
    work = world.fake.add_assignment(world.course, title="Open", due_at=None)
    world.grade(work, people, NORMAL, published="2027-01-01T00:00:00Z")
    await publish(world, plugin, people[0], assignment=work)
    assert assignment_report(world, work)["summary"] == "No anomalies in 10 grades."


async def test_course_level_outliers_and_ordering(world, plugin):
    people = world.enrol([(f"S{i}", "Student") for i in range(12)])
    works = [world.work] + [world.fake.add_assignment(world.course, title=f"HW {i}", due_at=None) for i in range(2, 4)]
    for w in works:
        world.grade(w, people[:11], [60 + i for i in range(11)])
        world.fake.publish_grade(w, people[11], 3, published_at="2026-02-02T00:00:00Z")
    await publish(world, plugin, people[0])
    course = course_report(world)
    assert "stands out from the course average" in course["summary"]
    facts = [(f["label"], f["value"]) for f in display(course)["facts"]]
    assert ("Low course average", "S11 S. (3.0%)") in facts
    assert display(course)["level"] == "warn"


# ---- little data and missing data ----------------------------------------------------------------------------


async def test_an_assignment_without_numeric_grades(world, plugin):
    people = world.enrol(CYRILLIC[:2])
    world.grade(world.work, people, [None, None])
    await publish(world, plugin, people[0])
    assert assignment_report(world)["summary"] == "No numeric grades are published yet. 2 published without a score."
    assert display(assignment_report(world))["level"] == "info"
    assert course_report(world)["summary"] == "No numeric grades are published in this course yet."
    assert display(course_report(world))["table"]["rows"] == []


async def test_an_empty_course_still_answers_a_stray_event(world, plugin):
    other = world.fake.add_user("Out", "Of Roster")
    await publish(world, plugin, other)
    assert assignment_report(world)["summary"] == "No numeric grades are published yet."
    assert course_report(world)["summary"].startswith("No numeric grades")


async def test_one_student_is_described_not_judged(world, plugin):
    (only,) = world.enrol([("Єва", "Яременко")])
    world.grade(world.work, [only], [100])
    await publish(world, plugin, only)
    report = assignment_report(world)
    assert report["summary"] == "1 grades: too few for the statistical checks (at least 8 are needed)."
    assert display(report)["level"] == "info" and "table" not in display(report)
    assert {f["label"]: f["value"] for f in display(report)["facts"]}["Mean"] == "100.0%"


async def test_unusable_scores_are_counted_not_fatal(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL)
    world.fake.grades[0]["score"] = "not a number"
    world.fake.grades[1]["score"] = None
    await publish(world, plugin, people[0])
    facts = {f["label"]: f["value"] for f in display(assignment_report(world))["facts"]}
    assert facts["Graded"] == "8" and facts["Unusable scores"] == "1" and facts["Published without a score"] == "1"


async def test_names_collide_or_are_missing(world, plugin):
    twins = world.enrol([("Олена", "Коваль"), ("Олена", "Ковальчук")] + [(f"X{i}", "Y") for i in range(8)])
    world.grade(world.work, twins, [5, 6] + [70, 71, 72, 70, 71, 72, 70, 71])
    gone = world.fake.add_user("Зник", "Зниклий")  # graded but never on the roster
    world.fake.publish_grade(world.work, gone, 99, published_at="2026-02-02T00:00:00Z")
    await publish(world, plugin, twins[0])
    names = [r[0] for r in display(assignment_report(world))["table"]["rows"]]
    assert any(n.startswith("Олена К. [") for n in names)  # two "Олена К.": the end of the id tells them apart
    world.fake.unenroll(world.course, twins[1])
    await publish(world, plugin, twins[0], event_id="again")
    names = [r[0] for r in display(assignment_report(world))["table"]["rows"]]
    assert f"Student {twins[1]['id'][-4:]}" in names and "Олена К." in names


async def test_without_the_roster_scope_the_reports_still_come(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL[:9] + [5])
    world.fake.grant(scopes=["grades:read", "assignments:read", "reports:write", "settings:read"])
    await publish(world, plugin, people[0])
    row = display(assignment_report(world))["table"]["rows"][0]
    assert row[0] == f"Student {people[9]['id'][-4:]}"


# ---- settings ------------------------------------------------------------------------------------------------


async def test_course_settings_change_the_rules_and_the_change_event_drops_the_cache(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, [50, 60, 70, 80, 90, 55, 65, 75, 85, 95])
    await publish(world, plugin, people[0])
    assert assignment_report(world)["summary"] == "No anomalies in 10 grades."
    world.fake.set_setting("z_threshold", 1, world.course)
    await publish(world, plugin, people[0], event_id="same-rules")  # still cached
    assert assignment_report(world)["summary"] == "No anomalies in 10 grades."
    await world.fake.deliver(plugin, "plugin.settings.changed", {"keys": ["z_threshold"]})
    await publish(world, plugin, people[0], event_id="new-rules")
    assert "outlier" in assignment_report(world)["summary"]
    world.fake.set_setting("min_grades", 20, world.course)
    await world.fake.deliver(plugin, "plugin.settings.changed", {"keys": ["min_grades"]})
    await publish(world, plugin, people[0], event_id="min")
    assert "too few" in assignment_report(world)["summary"]


# ---- duplicates and bursts -----------------------------------------------------------------------------------


async def test_the_same_event_twice_does_the_work_once_and_a_new_event_changes_nothing(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL[:9] + [5])
    await publish(world, plugin, people[0], event_id="e1")
    first = (assignment_report(world), course_report(world))
    count = len(puts(world.fake))
    await publish(world, plugin, people[0], event_id="e1")  # redelivery
    assert len(puts(world.fake)) == count
    await publish(world, plugin, people[1], event_id="e2")  # another event, same grades
    assert (assignment_report(world), course_report(world)) == first
    assert len(world.fake.reports_for("assignment", world.work)) == 1  # replaced, not piled up


async def test_a_burst_of_events_for_one_course_reads_the_course_a_few_times_not_once_each(world, plugin, monkeypatch):
    people = world.enrol([(f"Студент{i}", "Тест") for i in range(30)])
    world.grade(world.work, people, [60 + i % 20 for i in range(30)])
    read = plugin.client.grades

    async def slow(*args, **kwargs):  # a real core takes time; the in-process fake never lets another task run
        await asyncio.sleep(0.02)
        return await read(*args, **kwargs)

    monkeypatch.setattr(plugin.client, "grades", slow)
    await asyncio.gather(*[publish(world, plugin, person, event_id=f"burst-{i}", wait=False)
                           for i, person in enumerate(people)])
    await plugin.drain()
    grade_reads = [c for c in world.fake.calls if c.method == "GET" and c.template.endswith("/grades")]
    assert 1 <= len(grade_reads) <= 4  # the first pass, then one more for what arrived while it ran
    assert assignment_report(world) is not None and course_report(world) is not None


async def test_events_for_two_courses_do_not_mix(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL)
    second = world.fake.add_course("Geometry")
    pupil = world.fake.add_user("Інша", "Особа")
    world.fake.enroll(second, pupil)
    work2 = world.fake.add_assignment(second, title="Test", max_points=10)
    world.fake.publish_grade(work2, pupil, 10)
    await publish(world, plugin, people[0], event_id="a", wait=False)
    await world.fake.deliver(plugin, "grade.published", {"course_id": second["id"], "assignment_id": work2["id"],
                                                         "student_id": pupil["id"]}, event_id="b")
    assert assignment_report(world)["summary"] == "No anomalies in 10 grades."
    assert world.fake.report("assignment", work2, KEY)["summary"].startswith("1 grades: too few")
    assert world.fake.report("course", second, KEY) is not None


# ---- the core misbehaves -------------------------------------------------------------------------------------


async def test_a_429_is_waited_out_and_the_report_still_comes(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL[:9] + [5])
    world.fake.fail("GET", "/grades", 429, times=2, retry_after=3)
    await publish(world, plugin, people[0])
    assert world.fake.slept == [3.0, 3.0]
    assert assignment_report(world) is not None and not plugin.state.items("pending")


async def test_a_core_that_stays_down_leaves_the_job_to_try_again(world, plugin, capsys):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL[:9] + [5])
    world.fake.fail("GET", "/grades", 500, times=100)
    await publish(world, plugin, people[0])
    assert assignment_report(world) is None and course_report(world) is None
    assert list(plugin.state.items("pending").values())[0]["attempts"] == 1
    logged = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(line["msg"] == "the core did not answer, will retry" and line["status"] == 500 for line in logged)
    world.fake._failures.clear()  # the core is back
    result = await world.fake.run_job(plugin, "retry-pending")
    assert result == {"job": "retry-pending", "ok": True, "retried": 1, "still_pending": 0}
    assert assignment_report(world) is not None and course_report(world) is not None
    assert (await world.fake.run_job(plugin, "retry-pending"))["retried"] == 0  # nothing left: harmless to rerun


async def test_a_failure_while_writing_is_retried_too(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL)
    world.fake.fail("PUT", "/reports/", 503, times=100)
    await publish(world, plugin, people[0])
    assert len(plugin.state.items("pending")) == 1
    world.fake._failures.clear()
    await world.fake.run_job(plugin, "retry-pending")
    assert assignment_report(world) is not None and not plugin.state.items("pending")


async def test_retries_stop_after_a_while_and_a_new_grade_starts_again(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL)
    world.fake.fail("GET", "/grades", 500, times=10_000)
    await publish(world, plugin, people[0])
    for _ in range(12):
        await world.fake.run_job(plugin, "retry-pending")
    assert plugin.state.items("pending") == {}  # given up
    world.fake._failures.clear()
    await publish(world, plugin, people[0], event_id="later")
    assert assignment_report(world) is not None


async def test_a_vanished_course_or_a_scope_that_was_withdrawn_is_not_retried(world, plugin, capsys):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL)
    await world.fake.deliver(plugin, "grade.published", {"course_id": "00000000-0000-4000-8000-0000000fffff",
                                                         "assignment_id": world.work["id"],
                                                         "student_id": people[0]["id"]}, force=True)
    assert plugin.state.items("pending") == {} and not puts(world.fake)  # 404
    world.fake.grant(scopes=["assignments:read", "reports:write", "settings:read", "roster:read"])
    await publish(world, plugin, people[0], event_id="no-grades-scope")
    assert plugin.state.items("pending") == {} and not puts(world.fake)  # 403
    out = capsys.readouterr().out
    assert out.count("cannot write the reports") == 2


async def test_a_report_the_core_refuses_is_dropped_without_a_loop(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL)
    world.fake.fail("PUT", "/reports/", 422, times=100)
    await publish(world, plugin, people[0])
    assert plugin.state.items("pending") == {}


async def test_an_assignment_deleted_meanwhile_is_skipped(world, plugin):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL)
    world.fake.delete_assignment(world.work)
    await publish(world, plugin, people[0])
    assert course_report(world)["summary"].startswith("No numeric grades")


# ---- trust ---------------------------------------------------------------------------------------------------


async def test_an_event_with_a_bad_signature_is_refused_and_nothing_is_read(world, plugin):
    body, headers = signed_event(world.fake.secret, "grade.published", event(world, world.teacher))
    async with world.fake._plugin_http(plugin) as http:
        bad = await http.post("/events", content=body, headers={**headers, "x-vumlo-signature": "sha256=" + "0" * 64})
        unsigned = await http.post("/events", content=body)
        other_secret = signed_event("someone-else", "grade.published", event(world, world.teacher))
        forged = await http.post("/events", content=other_secret[0], headers=other_secret[1])
    assert (bad.status_code, unsigned.status_code, forged.status_code) == (401, 401, 401)
    await plugin.drain()
    assert world.fake.calls == []


async def test_events_with_junk_ids_are_accepted_and_ignored(world, plugin, capsys):
    for data in ({}, {"course_id": "../x", "assignment_id": "y"}, {"course_id": world.course["id"]},
                 {"course_id": 5, "assignment_id": None}):
        assert (await world.fake.deliver(plugin, "grade.published", data)).status_code == 202
    assert world.fake.calls == []
    assert capsys.readouterr().out.count("grade event without a course or an assignment") == 4


async def test_jobs_are_for_administrators(world, plugin):
    assert (await world.fake.call(plugin, "POST", "/jobs/retry-pending", user=world.teacher)).status_code == 403
    assert (await world.fake.call(plugin, "POST", "/jobs/retry-pending", user=world.fake.admin)).status_code == 200
    assert (await world.fake.call(plugin, "POST", "/jobs/nope", user=world.fake.admin)).status_code == 404


# ---- privacy -------------------------------------------------------------------------------------------------


async def test_reports_and_logs_carry_no_address_and_no_id(world, plugin, capsys):
    people = world.enrol(CYRILLIC)
    world.grade(world.work, people, NORMAL[:9] + [5])
    await publish(world, plugin, people[0])
    text = json.dumps([assignment_report(world), course_report(world)], ensure_ascii=False)
    assert "@" not in text and "address" not in text
    assert not any(p["id"] in text for p in people)
    logs = capsys.readouterr().out
    assert "Юрій" not in logs and "Лисенко" not in logs and not any(p["id"] in logs for p in people)
    assert world.fake.mails == []  # this plugin writes reports only


# ---- huge input ----------------------------------------------------------------------------------------------


async def test_a_class_of_three_thousand_with_many_outliers_fits_the_report(world, plugin):
    n = 3000
    fake = world.fake
    for i in range(n):
        person = fake.add_user(f"Ім'я{i}", f"Прізвище{i}")
        fake.enroll(world.course, person)
        score = 1 if i % 10 == 0 else (99 if i % 10 == 1 else 60 + i % 11)  # 600 outliers
        fake.publish_grade(world.work, person, score, published_at="2026-02-02T00:00:00Z")
    start = time.perf_counter()
    await publish(world, plugin, next(iter(fake.users.values())))
    assert time.perf_counter() - start < 20
    report = assignment_report(world)
    shown = display(report)
    assert len(shown["table"]["rows"]) <= 200
    assert any(f["label"] == "More rows" and int(f["value"]) > 0 for f in shown["facts"])
    assert len(json.dumps(report["data"]).encode()) <= 16 * 1024
    assert len(report["summary"].encode()) <= 500
    assert display(course_report(world))["table"]["rows"][0][1] == n
