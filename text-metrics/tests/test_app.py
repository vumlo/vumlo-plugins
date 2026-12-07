"""text-metrics end to end against FakeCore: events in, reports out, and what happens when the core misbehaves."""

import json

import httpx
import pytest

from vumlo_plugins import validate_manifest
from vumlo_plugins.testing.signed import signed_event

KEY = "text-metrics"


def text_doc(*paragraphs):
    return {"v": 1, "blocks": [
        {"id": f"p{i}", "type": "paragraph", "content": [{"type": "text", "text": t}]} for i, t in enumerate(paragraphs)]}


@pytest.fixture
def world(fake):
    course = fake.add_course()
    student = fake.add_user("Олена", "Шевченко")
    fake.enroll(course, student)
    work = fake.add_assignment(course)
    return fake, course, student, work


def submit(fake, work, student, *paragraphs, content=None):
    return fake.add_submission(work, student, content=content or text_doc(*paragraphs))


async def deliver(fake, plugin, sub, **kw):
    return await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub), **kw)


# ---- manifest -----------------------------------------------------------------------------------------------------


def test_manifest_is_valid_and_asks_only_for_what_it_uses(plugin):
    manifest = validate_manifest(plugin.manifest())
    assert manifest["id"] == "text-metrics"
    assert sorted(manifest["scopes"]) == ["reports:write", "settings:read", "submissions:read"]
    assert "submission.submitted" in manifest["subscribes"]
    assert not manifest["routes"]  # no scheduled work, so no /jobs route
    assert set(manifest["settings"]) == {"min_words", "max_words", "words_per_minute"}
    assert all(spec["scope"] == "course" and "default" in spec for spec in manifest["settings"].values())


def test_no_job_is_registered(plugin):
    assert not plugin.scheduler.jobs


# ---- the happy path -----------------------------------------------------------------------------------------------


async def test_a_submission_gets_a_report(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, "Привіт, світе! Це перший абзац.", "Другий абзац тут.")
    response = await deliver(fake, plugin, sub)
    assert response.status_code == 202
    report = fake.report("submission", sub, KEY)
    assert report["summary"] == "8 words, 48 characters (about 1 min to read)"
    display = report["data"]["display"]
    assert display["level"] == "info"  # the course set no limits
    assert display["title"] == "Text metrics"
    assert {"label": "Words", "value": "8"} in display["facts"]
    assert report["data"]["words"] == 8 and report["data"]["characters_no_spaces"] == 42
    assert [c.method for c in fake.calls if c.method != "GET"] == ["PUT"]


async def test_the_report_holds_numbers_and_never_the_text_or_the_student(plugin, world, capsys):
    fake, _, student, work = world
    sub = submit(fake, work, student, "секретна фраза про Олену Шевченко")
    await deliver(fake, plugin, sub)
    out = json.dumps(fake.report("submission", sub, KEY), ensure_ascii=False) + capsys.readouterr().out
    for private in ("секретна", "Олену", "Шевченко", student["id"], "@"):
        assert private not in out


async def test_within_limits_is_ok_and_outside_warns(plugin, world):
    fake, course, student, work = world
    fake.set_setting("min_words", 3, course)
    fake.set_setting("max_words", 5, course)
    for text, level in (("a b", "warn"), ("a b c", "ok"), ("a b c d e", "ok"), ("a b c d e f", "warn")):
        sub = submit(fake, work, student, text)
        await deliver(fake, plugin, sub)
        assert fake.report("submission", sub, KEY)["data"]["display"]["level"] == level, text
    short = submit(fake, work, student, "one")
    await deliver(fake, plugin, short)
    assert fake.report("submission", short, KEY)["summary"].startswith("1 word, 2 below the minimum of 3")


async def test_course_settings_override_the_institution_and_apply_per_course(plugin, fake):
    first, second = fake.add_course("A"), fake.add_course("B")
    student = fake.add_user()
    fake.enroll(first, student), fake.enroll(second, student)
    fake.set_setting("max_words", 2, first)
    a = submit(fake, fake.add_assignment(first), student, "one two three")
    b = submit(fake, fake.add_assignment(second), student, "one two three")
    await deliver(fake, plugin, a)
    await deliver(fake, plugin, b)
    assert fake.report("submission", a, KEY)["data"]["display"]["level"] == "warn"
    assert fake.report("submission", b, KEY)["data"]["display"]["level"] == "info"


async def test_reading_speed_setting(plugin, world):
    fake, course, student, work = world
    fake.set_setting("words_per_minute", 50, course)
    sub = submit(fake, work, student, " ".join(["слово"] * 101))
    await deliver(fake, plugin, sub)
    assert fake.report("submission", sub, KEY)["data"]["reading_seconds"] == 122
    assert "about 3 min" in fake.report("submission", sub, KEY)["summary"]


# ---- edge cases of the input --------------------------------------------------------------------------------------


async def test_an_empty_text_is_a_warning_not_a_crash(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, content={"v": 1, "blocks": []})
    await deliver(fake, plugin, sub)
    report = fake.report("submission", sub, KEY)
    assert report["summary"] == "No text found in this submission"
    assert report["data"]["display"]["level"] == "warn"


async def test_a_one_word_text(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, "Привіт")
    await deliver(fake, plugin, sub)
    assert fake.report("submission", sub, KEY)["data"]["words"] == 1


async def test_a_huge_text_is_measured_and_the_report_stays_small(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, *["слово " * 5000] * 20)  # 100 000 words in 20 blocks
    await deliver(fake, plugin, sub)
    report = fake.report("submission", sub, KEY)
    assert report["data"]["words"] == 100_000
    assert len(json.dumps(report, ensure_ascii=False).encode()) < 2000


@pytest.mark.parametrize("content", [
    {"answers": {"q": "a"}},
    {"files": [{"id": "x"}], "comment": "see attachment"},
])
async def test_a_submission_without_text_gets_no_report(plugin, world, content):
    fake, _, student, work = world
    sub = fake.add_submission(work, student, content=content)
    response = await deliver(fake, plugin, sub)
    assert response.status_code == 202
    assert fake.reports_for("submission", sub) == {}


async def test_a_deleted_submission_is_dropped_quietly(plugin, world, capsys):
    fake, _, student, work = world
    sub = submit(fake, work, student, "gone soon")
    event = fake.submission_event(sub)
    del fake.submissions[sub["id"]]
    await fake.deliver(plugin, "submission.submitted", event)
    assert fake.report("submission", sub, KEY) is None
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x]
    assert lines and not any(line["level"] == "error" for line in lines)


@pytest.mark.parametrize("data", [{}, {"submission_id": 7}, {"submission_id": "../etc"}, {"submission_id": None}])
async def test_an_event_without_a_usable_id_is_ignored(plugin, world, data):
    fake, *_ = world
    response = await fake.deliver(plugin, "submission.submitted", data)
    assert response.status_code == 202
    assert not [c for c in fake.calls if "submissions" in c.template]


# ---- idempotency and duplicates -----------------------------------------------------------------------------------


async def test_the_same_event_delivered_twice_is_handled_once(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, "one two")
    await deliver(fake, plugin, sub, event_id="evt-1")
    await deliver(fake, plugin, sub, event_id="evt-1")
    assert [c.method for c in fake.calls].count("PUT") == 1


async def test_the_same_submission_under_a_new_event_id_replaces_the_report(plugin, world):
    fake, course, student, work = world
    sub = submit(fake, work, student, "one two three")
    await deliver(fake, plugin, sub)
    first = fake.report("submission", sub, KEY)
    await deliver(fake, plugin, sub)
    assert fake.report("submission", sub, KEY) == first
    assert list(fake.reports_for("submission", sub)) == [KEY]  # replaced, not piled up


async def test_a_new_attempt_has_its_own_report(plugin, world):
    fake, _, student, work = world
    one = fake.add_submission(work, student, content=text_doc("one"), attempt=1)
    two = fake.add_submission(work, student, content=text_doc("one two"), attempt=2)
    await deliver(fake, plugin, one)
    await deliver(fake, plugin, two)
    assert fake.report("submission", one, KEY)["data"]["words"] == 1
    assert fake.report("submission", two, KEY)["data"]["words"] == 2


# ---- the core misbehaving -----------------------------------------------------------------------------------------


async def test_429_is_waited_out_and_the_report_still_arrives(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, "one two")
    fake.fail("GET", "/submissions/", 429, retry_after=2)
    fake.fail("PUT", "/reports/", 429, retry_after=1)
    await deliver(fake, plugin, sub)
    assert fake.report("submission", sub, KEY) is not None
    assert fake.slept == [2.0, 1.0]


async def test_a_5xx_is_retried_with_back_off(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, "one two")
    fake.fail("GET", "/submissions/", 500, times=2)
    await deliver(fake, plugin, sub)
    assert fake.report("submission", sub, KEY) is not None
    assert len(fake.slept) == 2


async def test_a_core_that_stays_down_logs_the_failure_and_a_redelivery_recovers(plugin, world, capsys):
    fake, _, student, work = world
    sub = submit(fake, work, student, "one two")
    fake.fail("GET", "/submissions/", 500, times=99)
    response = await deliver(fake, plugin, sub, event_id="evt-down")
    assert response.status_code == 202  # the core has its answer; the failure is ours to log
    assert fake.report("submission", sub, KEY) is None
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x]
    assert [line["msg"] for line in lines if line["level"] == "error"] == ["event handler failed"]

    fake._failures.clear()
    await deliver(fake, plugin, sub, event_id="evt-down")  # same id: the failed one was forgotten
    assert fake.report("submission", sub, KEY) is not None


async def test_the_report_put_failing_is_logged_and_leaves_no_half_report(plugin, world, capsys):
    fake, _, student, work = world
    sub = submit(fake, work, student, "one two")
    fake.fail("PUT", "/reports/", 500, times=99)
    await deliver(fake, plugin, sub)
    assert fake.report("submission", sub, KEY) is None
    assert "event handler failed" in capsys.readouterr().out


async def test_a_settings_outage_falls_back_to_the_defaults(plugin, world):
    fake, course, student, work = world
    fake.set_setting("max_words", 1, course)
    sub = submit(fake, work, student, "one two three")
    fake.fail("GET", "/settings", 503, times=99)
    await deliver(fake, plugin, sub)
    assert fake.report("submission", sub, KEY)["data"]["display"]["level"] == "info"  # defaults: no limits


async def test_a_missing_scope_is_logged_not_swallowed(plugin, world, capsys):
    fake, _, student, work = world
    sub = submit(fake, work, student, "one two")
    fake.grant(scopes={"submissions:read", "settings:read"})  # an administrator withheld reports:write
    await deliver(fake, plugin, sub)
    assert fake.report("submission", sub, KEY) is None
    assert "core answered 403" in capsys.readouterr().out


# ---- signatures ---------------------------------------------------------------------------------------------------


async def post_raw(plugin, body, headers):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=plugin.app), base_url="http://plugin.test") as http:
        return await http.post("/events", content=body, headers=headers)


async def test_an_event_signed_with_another_secret_is_refused_and_does_nothing(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, "one two")
    body, headers = signed_event("not-the-secret", "submission.submitted", fake.submission_event(sub))
    response = await post_raw(plugin, body, headers)
    await plugin.drain()
    assert response.status_code == 401
    assert fake.report("submission", sub, KEY) is None and not fake.calls


async def test_a_tampered_body_and_a_stale_timestamp_are_refused(plugin, world):
    fake, _, student, work = world
    sub = submit(fake, work, student, "one two")
    body, headers = signed_event(fake.secret, "submission.submitted", fake.submission_event(sub))
    assert (await post_raw(plugin, body.replace(b"submission.submitted", b"submission.submittee"), headers)).status_code == 401
    old, old_headers = signed_event(fake.secret, "submission.submitted", fake.submission_event(sub), timestamp=1)
    assert (await post_raw(plugin, old, old_headers)).status_code == 401
    assert (await post_raw(plugin, body, {})).status_code == 401
    assert fake.report("submission", sub, KEY) is None


async def test_health_and_manifest_are_served_without_secrets(plugin, fake):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=plugin.app), base_url="http://plugin.test") as http:
        health = (await http.get("/health")).json()
        manifest = (await http.get("/manifest")).json()
    assert health["status"] == "ok" and fake.secret not in json.dumps(health) and fake.token not in json.dumps(health)
    assert manifest["id"] == "text-metrics"
