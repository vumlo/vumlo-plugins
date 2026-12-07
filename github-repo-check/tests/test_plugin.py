"""github-repo-check end to end: the real plugin, FakeCore as the Vumlo core and FakeGitHub as api.github.com."""

import importlib
import json
from types import SimpleNamespace

import httpx
import pytest

from vumlo_plugins import clock, validate_manifest
from vumlo_plugins.testing import signed_call_headers, signed_event

app = importlib.import_module("github-repo-check.app")
plugin = app.plugin
KEY = "github-repo-check"
TOKEN = "ghp_" + "a1B2" * 9
DUE = "2026-03-01T22:00:00Z"


def doc(text):
    return {"v": 1, "blocks": [{"type": "paragraph", "id": "p1", "content": [{"type": "text", "text": text}]}]}


@pytest.fixture
def world(fake, gh):
    fake.attach(plugin)
    original = (app.github.transport, app.github._sleep)
    naps = []

    async def nap(seconds):
        naps.append(seconds)

    app.github.transport, app.github._sleep = gh.transport, nap
    course = fake.add_course("Програмування")
    student = fake.add_user("Олена", "Шевченко")
    fake.enroll(course, student)
    work = fake.add_assignment(course, due_at=DUE)
    yield SimpleNamespace(fake=fake, gh=gh, course=course, student=student, work=work, naps=naps)
    app.github.transport, app.github._sleep = original


async def send(w, text="", *, content=None, event_id=None, work=None, submitted_at="2026-03-01T21:00:00Z"):
    sub = w.fake.add_submission(work or w.work, w.student, content=content or doc(text), submitted_at=submitted_at)
    response = await w.fake.deliver(plugin, "submission.submitted", w.fake.submission_event(sub), event_id=event_id)
    assert response.status_code == 202
    return sub


def report_of(w, sub):
    return w.fake.report("submission", sub, KEY)


def rows_of(w, sub):
    return report_of(w, sub)["data"]["display"]["table"]["rows"]


def put_count(w):
    return sum(c.method == "PUT" for c in w.fake.calls)


# -- the manifest ---------------------------------------------------------------------------------------------------

def test_the_manifest_asks_for_what_it_uses_and_nothing_more():
    manifest = validate_manifest(plugin.manifest())
    assert manifest["id"] == KEY
    assert sorted(manifest["scopes"]) == ["assignments:read", "reports:write", "settings:read", "submissions:read"]
    assert manifest["subscribes"] == ["submission.submitted", "plugin.settings.changed"]
    assert [(r["method"], r["path"], r["roles"]) for r in manifest["routes"]] == [("POST", "/jobs/{name}", ["admin"])]
    assert manifest["settings"]["github_token"]["secret"] is True and "default" not in manifest["settings"]["github_token"]
    assert manifest["settings"]["max_repos"]["scope"] == "course" and manifest["settings"]["max_repos"]["default"] == 5


async def test_app_serves_its_manifest_and_a_health_without_secrets(world):
    async with world.fake._plugin_http(plugin) as http:
        assert (await http.get("/manifest")).json() == plugin.manifest()
        health = (await http.get("/health")).json()
    assert health["jobs"] == ["recheck"] and TOKEN not in json.dumps(health)


# -- the happy path -------------------------------------------------------------------------------------------------

async def test_a_repository_is_checked_and_reported_under_a_stable_key(world):
    world.gh.add("olena-s/todo", commits=[("2026-03-01T20:15:00Z", "olena-s"), ("2026-02-20T10:00:00Z", "olena-s"),
                                          ("2026-02-19T10:00:00Z", "friend")])
    sub = await send(world, "Мій репозиторій: https://github.com/olena-s/todo, дякую!")
    report = report_of(world, sub)
    assert report["summary"] == "1 repository found. olena-s/todo: 3 commit(s), last 2026-03-01"
    display = report["data"]["display"]
    assert display["level"] == "ok" and display["title"] == "GitHub repositories"
    assert rows_of(world, sub) == [["olena-s/todo", "checked", 3, "olena-s (2), friend (1)", "2026-03-01 20:15 UTC",
                                    "on time", "yes", "yes", "yes"]]
    assert list(world.fake.reports_for("submission", sub)) == [KEY]
    # repo, commits, top of the tree, workflow folder: and no token sent
    assert [path.removeprefix("/repos/olena-s/todo") for path, _, _ in world.gh.calls] == [
        "", "/commits", "/contents/", "/contents/.github/workflows"]
    assert not any(token for _, _, token in world.gh.calls)
    assert dict((f["label"], f["value"]) for f in display["facts"])["GitHub"] == "without a token (low rate limit)"


async def test_the_deadline_is_read_from_the_assignment_and_late_commits_warn(world):
    world.gh.add("olena-s/todo", commits=[("2026-03-01T22:00:01Z", "olena-s"), ("2026-03-01T21:00:00Z", "olena-s")])
    sub = await send(world, "github.com/olena-s/todo")
    assert report_of(world, sub)["data"]["display"]["level"] == "warn"
    assert rows_of(world, sub)[0][5] == "1 commit(s) after the deadline"
    assert "1 after the deadline" in report_of(world, sub)["summary"]


async def test_a_grace_period_set_for_the_course_moves_the_line(world):
    world.fake.set_setting("grace_minutes", 5, world.course)
    world.gh.add("olena-s/todo", commits=[("2026-03-01T22:04:00Z", "olena-s")])
    sub = await send(world, "github.com/olena-s/todo")
    assert report_of(world, sub)["data"]["display"]["level"] == "ok"
    facts = dict((f["label"], f["value"]) for f in report_of(world, sub)["data"]["display"]["facts"])
    assert facts["Deadline"] == "2026-03-01 22:00 UTC (+5 min grace)"


async def test_no_deadline_on_the_assignment_is_reported_as_such(world):
    free = world.fake.add_assignment(world.course, due_at=None)
    world.gh.add("olena-s/todo")
    sub = await send(world, "github.com/olena-s/todo", work=free)
    assert rows_of(world, sub)[0][5] == "no deadline"


async def test_an_assignment_that_vanished_is_checked_without_a_deadline(world):
    world.fake.fail("GET", "/assignments/", 404)
    world.gh.add("olena-s/todo")
    sub = await send(world, "github.com/olena-s/todo")
    assert rows_of(world, sub)[0][5] == "no deadline"


async def test_the_repository_name_in_the_report_keeps_its_case_and_a_renamed_repository_is_followed(world):
    world.gh.add("olena-s/new-name")
    world.gh.renamed["olena-s/old-name"] = "olena-s/new-name"
    sub = await send(world, "github.com/Olena-S/Old-Name")
    assert rows_of(world, sub)[0][:2] == ["Olena-S/Old-Name", "checked"]


async def test_hygiene_is_read_from_the_tree(world):
    world.gh.add("a/bare", root=("main.py",), license_meta=False, workflows=None)
    world.gh.add("a/travis", root=("README", ".travis.yml", "COPYING"), workflows=None, license_meta=False)
    world.gh.add("a/emptyci", workflows=[])
    sub = await send(world, "github.com/a/bare github.com/a/travis github.com/a/emptyci")
    assert [r[6:] for r in rows_of(world, sub)] == [["no", "no", "no"], ["yes", "yes", "yes"], ["yes", "yes", "no"]]
    assert report_of(world, sub)["data"]["display"]["level"] == "info"
    # `a/travis` has a CI file in the root, so the workflow folder is not asked for
    assert not any(path == "/repos/a/travis/contents/.github/workflows" for path, _, _ in world.gh.calls)


async def test_a_long_history_is_counted_from_the_link_and_the_sample_says_so(world):
    history = [(f"2026-02-{(i % 27) + 1:02d}T10:00:00Z", "olena-s") for i in range(230)]
    world.gh.add("olena-s/big", commits=history)
    sub = await send(world, "github.com/olena-s/big")
    assert rows_of(world, sub)[0][2] == 230
    facts = dict((f["label"], f["value"]) for f in report_of(world, sub)["data"]["display"]["facts"])
    assert facts["Note"] == "authors and dates read from the newest 100 commits"
    assert ("/repos/olena-s/big/commits", {"per_page": "1"}, False) in world.gh.calls


async def test_exactly_one_hundred_commits_need_no_count_call(world):
    world.gh.add("olena-s/hundred", commits=[("2026-02-01T10:00:00Z", "o")] * 100)
    sub = await send(world, "github.com/olena-s/hundred")
    assert rows_of(world, sub)[0][2] == 100
    assert not any(q.get("per_page") == "1" for _, q, _ in world.gh.calls)


async def test_cyrillic_git_names_without_an_account_are_shown_and_addresses_never(world, capsys):
    world.gh.add("olena-s/kursova", commits=[("2026-02-10T10:00:00Z", None)], names={None: "Олена Шевченко"})
    sub = await send(world, "github.com/olena-s/kursova")
    assert rows_of(world, sub)[0][3] == "Олена Шевченко (1)"  # no GitHub account: the name in git, not the address
    assert "secret@example.org" not in json.dumps(report_of(world, sub)) + capsys.readouterr().out


# -- what is not a report -------------------------------------------------------------------------------------------

async def test_a_work_without_a_repository_gets_no_report_and_no_github_call(world):
    sub = await send(world, "Здаю роботу без посилань. https://gitlab.com/a/b і github.com/alice")
    assert report_of(world, sub) is None and put_count(world) == 0 and world.gh.calls == []
    assert plugin.state.get("pending", sub["id"]) is None and plugin.state.get("done", sub["id"]) is None


async def test_an_event_without_a_usable_submission_id_is_ignored(world):
    for data in ({}, {"submission_id": "not-a-uuid"}, {"submission_id": 5}, {"submission_id": "../../x"}):
        assert (await world.fake.deliver(plugin, "submission.submitted", data)).status_code == 202
    assert world.fake.calls == [] and world.gh.calls == []


# -- the repository's own state -------------------------------------------------------------------------------------

async def test_a_missing_repository_is_an_alert(world):
    sub = await send(world, "github.com/olena-s/nothing-here")
    assert report_of(world, sub)["data"]["display"]["level"] == "alert"
    assert rows_of(world, sub)[0][1] == "not found, or private"
    assert len(world.gh.calls) == 1  # nothing more is asked about a repository that is not there


async def test_a_private_repository_is_not_found_without_a_token_and_a_warning_with_one(world):
    world.gh.add("olena-s/secret-project", private=True)
    without = await send(world, "github.com/olena-s/secret-project")
    assert rows_of(world, without)[0][1] == "not found, or private" and report_of(world, without)["data"]["display"]["level"] == "alert"
    world.fake.set_setting("github_token", TOKEN)
    await world.fake.deliver(plugin, "plugin.settings.changed", {"keys": ["github_token"]})
    with_token = await send(world, "github.com/olena-s/secret-project")
    assert rows_of(world, with_token)[0][1] == "checked (private)"
    assert report_of(world, with_token)["data"]["display"]["level"] == "warn"


async def test_an_empty_repository(world):
    world.gh.add("olena-s/empty", empty=True)
    sub = await send(world, "github.com/olena-s/empty")
    assert rows_of(world, sub)[0][1] == "empty repository" and report_of(world, sub)["data"]["display"]["level"] == "alert"


async def test_a_blocked_repository_403_and_451(world):
    world.gh.add("a/dmca")
    world.gh.add("a/tos")
    world.gh.fail("/repos/a/dmca", 451, body={"message": "Repository access blocked"})
    world.gh.fail("/repos/a/tos", 403, body={"message": "Repository access blocked"})
    sub = await send(world, "github.com/a/dmca github.com/a/tos")
    assert [r[1] for r in rows_of(world, sub)] == ["not available (blocked by GitHub)"] * 2


async def test_a_fork_and_an_archived_repository_are_marked(world):
    world.gh.add("a/forked", fork=True, archived=True)
    sub = await send(world, "github.com/a/forked")
    assert rows_of(world, sub)[0][1] == "checked (fork) (archived)"


async def test_one_missing_among_good_ones_is_a_warning_and_each_is_in_the_table(world):
    world.gh.add("a/good")
    sub = await send(world, "github.com/a/good github.com/a/gone")
    assert report_of(world, sub)["data"]["display"]["level"] == "warn"
    assert [r[0] for r in rows_of(world, sub)] == ["a/good", "a/gone"]


async def test_max_repos_limits_the_checks_and_the_report_says_how_many_were_found(world):
    world.fake.set_setting("max_repos", 2, world.course)
    for name in "abc":
        world.gh.add(f"u/{name}")
    sub = await send(world, "github.com/u/a github.com/u/b github.com/u/c")
    assert [r[0] for r in rows_of(world, sub)] == ["u/a", "u/b"]
    facts = dict((f["label"], f["value"]) for f in report_of(world, sub)["data"]["display"]["facts"])
    assert (facts["Repositories found"], facts["Repositories checked"]) == ("3", "2")
    assert report_of(world, sub)["summary"].startswith("3 repositories found, 2 checked.")


async def test_a_huge_submission_costs_a_bounded_number_of_github_calls(world):
    text = " ".join(f"github.com/u{i}/r{i}" for i in range(3000))
    sub = await send(world, text)
    assert len(rows_of(world, sub)) == 5  # the default max_repos
    assert len(world.gh.calls) == 5  # none of them exists: one call each
    assert report_of(world, sub)["summary"].startswith("100 repositories found, 5 checked.")


async def test_the_report_fits_the_core_limits_with_ten_repositories(world):
    for i in range(10):
        world.gh.add(f"u/repo-{i}", commits=[(f"2026-02-{i + 1:02d}T10:00:00Z", f"user{i}")] * 5)
    world.fake.set_setting("max_repos", 10, world.course)
    sub = await send(world, " ".join(f"github.com/u/repo-{i}" for i in range(10)))
    assert len(rows_of(world, sub)) == 10  # FakeCore refuses a report the core would refuse


# -- the token ------------------------------------------------------------------------------------------------------

async def test_the_token_is_sent_to_github_and_appears_nowhere_else(world, capsys):
    world.fake.set_setting("github_token", TOKEN)
    world.gh.add("olena-s/todo")
    world.gh.fail("/repos/olena-s/todo/commits", 500, times=1)  # an error path logs too
    sub = await send(world, "github.com/olena-s/todo")
    assert world.gh.calls and all(token for _, _, token in world.gh.calls)
    everything = json.dumps(report_of(world, sub)) + capsys.readouterr().out + json.dumps(world.fake.mails)
    assert TOKEN not in everything and "ghp_" not in everything
    assert dict((f["label"], f["value"]) for f in report_of(world, sub)["data"]["display"]["facts"])["GitHub"] == "with a token"


async def test_a_rejected_token_is_an_incomplete_report_and_a_retry(world):
    world.fake.set_setting("github_token", TOKEN)
    world.gh.add("olena-s/todo")
    world.gh.fail("/repos/olena-s/todo", 401, times=1)
    sub = await send(world, "github.com/olena-s/todo")
    assert rows_of(world, sub)[0][1] == "incomplete: GitHub refused the configured token"
    assert plugin.state.get("pending", sub["id"])["tries"] == 1


async def test_the_logs_name_no_repository_no_person_no_address(world, capsys):
    world.gh.add("olena-s/todo", commits=[("2026-02-10T10:00:00Z", "olena-s")])
    await send(world, "github.com/olena-s/todo")
    out = capsys.readouterr().out
    assert '"msg": "checked"' in out
    for private in ("olena-s", "todo", "Олена", "Шевченко", "example.org"):
        assert private not in out


# -- delivering twice -----------------------------------------------------------------------------------------------

async def test_the_same_event_twice_is_one_report(world):
    world.gh.add("olena-s/todo")
    sub = world.fake.add_submission(world.work, world.student, content=doc("github.com/olena-s/todo"))
    for _ in range(2):
        await world.fake.deliver(plugin, "submission.submitted", world.fake.submission_event(sub), event_id="e1")
    assert put_count(world) == 1 and len(world.gh.calls) == 4


async def test_another_event_for_a_finished_submission_asks_nothing_again(world):
    world.gh.add("olena-s/todo")
    sub = world.fake.add_submission(world.work, world.student, content=doc("github.com/olena-s/todo"))
    for event_id in ("e1", "e2", "e3"):
        await world.fake.deliver(plugin, "submission.submitted", world.fake.submission_event(sub), event_id=event_id)
    assert put_count(world) == 1 and len(world.gh.calls) == 4
    assert plugin.state.get("done", sub["id"]) is not None and plugin.state.get("pending", sub["id"]) is None


async def test_a_new_attempt_is_a_new_submission_with_its_own_report(world):
    world.gh.add("a/one")
    world.gh.add("a/two")
    first = await send(world, "github.com/a/one")
    second = await send(world, "github.com/a/two")
    assert rows_of(world, first)[0][0] == "a/one" and rows_of(world, second)[0][0] == "a/two"


# -- an event that is not trusted -----------------------------------------------------------------------------------

async def test_an_event_with_a_bad_signature_does_nothing(world):
    world.gh.add("olena-s/todo")
    sub = world.fake.add_submission(world.work, world.student, content=doc("github.com/olena-s/todo"))
    body, headers = signed_event(world.fake.secret, "submission.submitted", world.fake.submission_event(sub))
    other, _ = signed_event("another-secret", "submission.submitted", {})
    async with world.fake._plugin_http(plugin) as http:
        assert (await http.post("/events", content=body, headers={**headers, "x-vumlo-signature": "sha256=" + "0" * 64})).status_code == 401
        assert (await http.post("/events", content=body.replace(b"submission", b"submissioN"), headers=headers)).status_code == 401
        assert (await http.post("/events", content=body)).status_code == 401
        stale, stale_headers = signed_event(world.fake.secret, "submission.submitted", {}, timestamp=clock.timestamp() - 3600)
        assert (await http.post("/events", content=stale, headers=stale_headers)).status_code == 401
    await plugin.drain()
    assert world.gh.calls == [] and world.fake.calls == []


async def test_the_job_route_is_for_administrators_with_a_valid_signature(world):
    assert (await world.fake.call(plugin, "POST", "/jobs/recheck", user=world.student)).status_code == 403
    assert (await world.fake.call(plugin, "POST", "/jobs/recheck")).status_code == 401
    assert (await world.fake.call(plugin, "POST", "/jobs/nothing", user=world.fake.admin)).status_code == 404
    async with world.fake._plugin_http(plugin) as http:
        forged = signed_call_headers("wrong-secret", "POST", "/jobs/recheck", user=world.fake.admin["id"], role="admin")
        assert (await http.post("/jobs/recheck", headers=forged)).status_code == 401


# -- GitHub in trouble ----------------------------------------------------------------------------------------------

async def test_a_rate_limit_is_reported_remembered_and_the_job_completes_it_later(world):
    world.gh.add("olena-s/todo", commits=[("2026-03-01T20:00:00Z", "olena-s")])
    reset = clock.timestamp() + 1800
    world.gh.rate_limit(reset)
    sub = await send(world, "github.com/olena-s/todo github.com/olena-s/other")
    assert [r[1] for r in rows_of(world, sub)] == ["incomplete: GitHub rate limit"] * 2
    assert report_of(world, sub)["data"]["display"]["level"] == "info"
    assert len(world.gh.calls) == 1  # the second repository was not even asked: the limit is remembered
    assert plugin.state.get("pending", sub["id"]) == {"tries": 1, "not_before": reset}

    early = await world.fake.run_job(plugin, "recheck")  # before the reset: waits, asks nothing
    assert early["ok"] and early["checked"] == 0 and early["waiting_until"] == clock.iso(clock.now().fromtimestamp(reset, clock.now().tzinfo))
    assert len(world.gh.calls) == 1

    clock.advance(minutes=31)
    world.gh.limited_until = None
    done = await world.fake.run_job(plugin, "recheck")
    assert done["checked"] == 1 and done["outcomes"] == {"done": 1} and done["pending"] == 0
    assert [r[1] for r in rows_of(world, sub)] == ["checked", "not found, or private"]
    assert report_of(world, sub)["data"]["display"]["level"] == "warn"
    assert plugin.state.get("done", sub["id"]) is not None
    again = await world.fake.run_job(plugin, "recheck")  # idempotent: nothing left
    assert again["checked"] == 0 and put_count(world) == 2


async def test_a_rate_limit_that_comes_in_the_middle_keeps_what_was_learned(world):
    world.gh.add("olena-s/todo", commits=[("2026-03-01T20:00:00Z", "olena-s")])
    world.gh.fail("/contents/", 403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(clock.timestamp() + 600)})
    sub = await send(world, "github.com/olena-s/todo")
    row = rows_of(world, sub)[0]
    assert row[1] == "incomplete: GitHub rate limit" and row[2] == 1 and row[5] == "on time" and row[6:] == ["?", "?", "?"]


@pytest.mark.parametrize("headers, body", [
    ({"retry-after": "120"}, {"message": "You have exceeded a secondary rate limit"}),
    ({"x-ratelimit-remaining": "0"}, {"message": "Forbidden"}),
    ({}, {"message": "API rate limit exceeded for 203.0.113.9"}),
])
async def test_the_signs_of_a_rate_limit(world, headers, body):
    world.gh.add("a/b")
    world.gh.fail("/repos/a/b", 403, headers=headers, body=body)
    sub = await send(world, "github.com/a/b")
    assert rows_of(world, sub)[0][1] == "incomplete: GitHub rate limit"
    assert plugin.state.get("github", "reset") > clock.timestamp()
    assert "203.0.113.9" not in json.dumps(report_of(world, sub))


async def test_a_429_is_a_rate_limit_too_and_a_far_away_reset_is_capped(world):
    world.gh.add("a/b")
    world.gh.fail("/repos/a/b", 429, headers={"x-ratelimit-reset": str(clock.timestamp() + 10**9)})
    await send(world, "github.com/a/b")
    assert plugin.state.get("github", "reset") == clock.timestamp() + 3700


async def test_a_new_token_forgets_the_old_rate_limit(world):
    plugin.state.set("github", "reset", clock.timestamp() + 1000)
    await world.fake.deliver(plugin, "plugin.settings.changed", {"keys": ["github_token"]})
    assert plugin.state.get("github", "reset", 0) == 0


async def test_a_github_outage_is_retried_then_reported_and_rechecked(world):
    world.gh.add("olena-s/todo")
    world.gh.fail("/commits", 502, times=2)
    sub = await send(world, "github.com/olena-s/todo")
    assert rows_of(world, sub)[0][1] == "checked" and world.naps == [0.5, 1.0]  # recovered inside the request
    world.gh.add("olena-s/down")
    world.gh.fail("/repos/olena-s/down", 500, times=99)
    down = await send(world, "github.com/olena-s/down")
    assert rows_of(world, down)[0][1] == "incomplete: GitHub did not answer"
    assert plugin.state.get("pending", down["id"])["tries"] == 1
    world.gh.failures.clear()
    clock.advance(minutes=11)
    assert (await world.fake.run_job(plugin, "recheck"))["outcomes"] == {"done": 1}
    assert rows_of(world, down)[0][1] == "checked"


async def test_no_answer_from_github_at_all(world):
    def boom(request):
        raise httpx.ConnectError("no route", request=request)

    app.github.transport = httpx.MockTransport(boom)
    sub = await send(world, "github.com/olena-s/todo")
    assert rows_of(world, sub)[0][1] == "incomplete: GitHub did not answer"
    assert world.naps == [0.5, 1.0]


async def test_an_answer_that_is_not_json_is_an_incomplete_report_not_a_crash(world):
    app.github.transport = httpx.MockTransport(lambda request: httpx.Response(200, text="<html>captive portal</html>"))
    sub = await send(world, "github.com/olena-s/todo")
    assert rows_of(world, sub)[0][1] == "incomplete: GitHub did not answer"


async def test_after_six_attempts_it_gives_up_and_leaves_the_last_report(world):
    world.gh.add("a/b")
    world.gh.fail("/repos/", 500, times=10**6)
    sub = await send(world, "github.com/a/b")
    outcomes = []
    for _ in range(7):
        clock.advance(minutes=11)
        outcomes.append((await world.fake.run_job(plugin, "recheck")).get("outcomes"))
    # the first run was the event's; five rechecks follow, and the sixth finds the allowance used up
    assert outcomes == [{"incomplete": 1}] * 5 + [{"gave_up": 1}, {}]
    assert plugin.state.get("pending", sub["id"]) is None
    assert rows_of(world, sub)[0][1] == "incomplete: GitHub did not answer"


# -- the core in trouble --------------------------------------------------------------------------------------------

async def test_the_core_down_while_reading_leaves_the_work_for_the_job(world):
    world.gh.add("olena-s/todo")
    world.fake.fail("GET", "/submissions/", 500, times=4)  # the client retries three times, then gives up
    sub = world.fake.add_submission(world.work, world.student, content=doc("github.com/olena-s/todo"))
    await world.fake.deliver(plugin, "submission.submitted", world.fake.submission_event(sub))
    assert report_of(world, sub) is None and plugin.state.get("pending", sub["id"])["tries"] == 1
    clock.advance(minutes=11)
    assert (await world.fake.run_job(plugin, "recheck"))["outcomes"] == {"done": 1}
    assert rows_of(world, sub)[0][0] == "olena-s/todo"


async def test_the_core_answering_429_to_the_report_is_waited_for(world):
    world.gh.add("olena-s/todo")
    world.fake.fail("PUT", "/reports/", 429, times=2, retry_after=3)
    sub = await send(world, "github.com/olena-s/todo")
    assert report_of(world, sub) is not None and world.fake.slept[:2] == [3.0, 3.0]


async def test_a_submission_that_is_gone_or_outside_the_grant_is_dropped_quietly(world, capsys):
    world.fake.fail("GET", "/submissions/", 404)
    sub = await send(world, "github.com/olena-s/todo")
    assert report_of(world, sub) is None and plugin.state.get("pending", sub["id"]) is None
    world.fake.fail("GET", "/submissions/", 403)
    other = await send(world, "github.com/olena-s/todo")
    assert plugin.state.get("pending", other["id"]) is None
    assert capsys.readouterr().out.count("submission skipped") == 2 and world.gh.calls == []


async def test_a_report_the_core_refuses_is_logged_and_not_retried_for_ever(world):
    world.gh.add("olena-s/todo")
    world.fake.fail("PUT", "/reports/", 422)
    sub = await send(world, "github.com/olena-s/todo")
    assert report_of(world, sub) is None and plugin.state.get("pending", sub["id"]) is None


async def test_without_the_scope_to_write_reports_nothing_is_stored(world):
    world.fake.grant(scopes={"submissions:read", "assignments:read", "settings:read"})
    world.gh.add("olena-s/todo")
    sub = await send(world, "github.com/olena-s/todo")
    assert report_of(world, sub) is None and plugin.state.get("pending", sub["id"]) is None


async def test_settings_unreadable_fall_back_to_the_defaults(world):
    world.fake.fail("GET", "/settings", 500, times=10)
    world.gh.add("olena-s/todo")
    sub = await send(world, "github.com/olena-s/todo")
    assert rows_of(world, sub)[0][1] == "checked" and not any(token for _, _, token in world.gh.calls)
