"""The computation: commits against a deadline, hygiene of a tree, levels, and the report. Pure."""

import importlib
import json
from datetime import timedelta

import pytest

from vumlo_plugins import clock

analysis = importlib.import_module("github-repo-check.analysis")
extract = importlib.import_module("github-repo-check.extract")
Commit, RepoCheck = analysis.Commit, analysis.RepoCheck
T = clock.parse_time
DUE = T("2026-03-01T22:00:00Z")


def commit(when, who="alice"):
    return Commit(T(when) if when else None, who)


def stats(commits, **kwargs):
    kwargs.setdefault("total", None)
    kwargs.setdefault("due_at", DUE)
    kwargs.setdefault("submitted_at", T("2026-03-01T21:00:00Z"))
    return analysis.analyze_commits(commits, **kwargs)


def check(name="alice/app", status="ok", commits=None, **kwargs):
    ref = extract.RepoRef(*name.split("/"))
    found = RepoCheck(ref, status, **{k: v for k, v in kwargs.items() if k not in ("due_at",)})
    if commits is not None:
        found.stats = stats(commits, due_at=kwargs.get("due_at", DUE))
    return found


# -- parse_commits --------------------------------------------------------------------------------------------------

def api_commit(login="alice", name="Alice A", committed="2026-02-20T10:00:00Z", authored=None, email="a@example.org"):
    return {"author": {"login": login} if login else None,
            "commit": {"author": {"name": name, "email": email, "date": authored or committed},
                       "committer": {"name": name, "email": email, "date": committed}}}


def test_parse_prefers_the_login_then_the_git_name_and_never_the_address():
    parsed = analysis.parse_commits([api_commit("alice"), api_commit(None, "Олена Шевченко"), api_commit(None, "  ")])
    assert [c.who for c in parsed] == ["alice", "Олена Шевченко", "unknown"]
    assert "example.org" not in repr(parsed)


def test_parse_uses_the_committer_date_then_the_author_date_and_reads_offsets():
    parsed = analysis.parse_commits([
        api_commit(committed="2026-03-01T23:30:00+02:00", authored="2026-01-01T00:00:00Z"),
        {"commit": {"author": {"name": "x", "date": "2026-02-02T10:00:00Z"}, "committer": {"name": "x", "date": "junk"}}},
    ])
    assert parsed[0].when == T("2026-03-01T21:30:00Z")
    assert parsed[1].when == T("2026-02-02T10:00:00Z")


@pytest.mark.parametrize("items", [None, "x", {}, [None, 3, "x", {}, {"commit": None}, {"commit": {"author": 1}}]])
def test_parse_survives_malformed_answers(items):
    parsed = analysis.parse_commits(items)
    assert all(c.when is None for c in parsed)


# -- analyze_commits ------------------------------------------------------------------------------------------------

def test_a_commit_exactly_at_the_deadline_is_on_time_and_one_second_later_is_not():
    on_time = stats([commit("2026-03-01T22:00:00Z")])
    late = stats([commit("2026-03-01T22:00:01Z"), commit("2026-03-01T21:59:59Z")])
    assert on_time.after_deadline == 0 and late.after_deadline == 1


def test_grace_moves_the_line():
    commits = [commit("2026-03-01T22:10:00Z"), commit("2026-03-01T22:31:00Z")]
    assert stats(commits).after_deadline == 2
    assert stats(commits, grace=timedelta(minutes=15)).after_deadline == 1
    assert stats(commits, grace=timedelta(minutes=30)).after_deadline == 1  # 22:31 is a minute over
    assert stats(commits, grace=timedelta(minutes=31)).after_deadline == 0


def test_the_deadline_and_the_commits_are_compared_as_instants_across_offsets():
    # 23:30+02:00 is 21:30Z, before a 22:00Z deadline although "23:30" looks later than "22:00".
    commits = analysis.parse_commits([api_commit(committed="2026-03-01T23:30:00+02:00")])
    assert stats(commits).after_deadline == 0
    assert stats(commits, due_at=T("2026-03-01T22:00:00+02:00")).after_deadline == 1  # deadline is 20:00Z


def test_the_instant_across_the_spring_forward_gap():
    # Kyiv springs forward on 2026-03-29 03:00 -> 04:00. A deadline of 23:59 local on the 28th is 21:59Z (UTC+2);
    # a commit at 00:30 local on the 29th is 22:30Z, after it, and one at 04:30 local (UTC+3) is 01:30Z.
    due = T("2026-03-28T23:59:00+02:00")
    commits = [commit("2026-03-29T00:30:00+02:00"), commit("2026-03-29T04:30:00+03:00"), commit("2026-03-28T23:00:00+02:00")]
    assert stats(commits, due_at=due).after_deadline == 2


def test_no_deadline_never_counts_late_and_no_submission_time_counts_nothing():
    result = stats([commit("2030-01-01T00:00:00Z")], due_at=None, submitted_at=None)
    assert result.after_deadline == 0 and result.after_submission == 0
    assert result.last == T("2030-01-01T00:00:00Z")


def test_commits_after_the_submission_are_counted_separately():
    result = stats([commit("2026-03-01T21:30:00Z"), commit("2026-03-01T20:59:00Z")])
    assert result.after_submission == 1 and result.after_deadline == 0


def test_first_last_total_and_dateless_commits():
    result = stats([commit("2026-02-01T00:00:00Z"), commit(None), commit("2026-01-01T00:00:00Z")])
    assert result.first == T("2026-01-01T00:00:00Z") and result.last == T("2026-02-01T00:00:00Z")
    assert result.sampled == 3 and result.total == 3


def test_total_from_the_link_header_beats_the_sample():
    assert stats([commit("2026-01-01T00:00:00Z")] * 100, total=734).total == 734


def test_no_commits_at_all():
    result = stats([])
    assert (result.sampled, result.total, result.first, result.last, result.authors) == (0, 0, None, None, ())


def test_authors_are_ranked_by_commits_then_name_ignoring_case_and_cyrillic_works():
    commits = [commit("2026-01-01T00:00:00Z", w) for w in ["bob"] * 2 + ["Олена"] * 3 + ["alice"] * 2 + ["Ярослав"]]
    result = stats(commits)
    assert result.authors == (("Олена", 3), ("alice", 2), ("bob", 2), ("Ярослав", 1)) and result.author_count == 4


# -- tree hygiene ---------------------------------------------------------------------------------------------------

def tree(*names, dirs=()):
    return [{"name": n, "type": "file"} for n in names] + [{"name": n, "type": "dir"} for n in dirs]


@pytest.mark.parametrize("names, dirs, license_known, expected", [
    (["README.md", "LICENSE"], [], False, (True, True, False, False)),
    (["readme"], [], False, (True, False, False, False)),
    (["README.rst", "LICENCE.txt"], [], False, (True, True, False, False)),
    (["COPYING"], [], False, (False, True, False, False)),
    (["UNLICENSE"], [], False, (False, True, False, False)),
    (["main.py"], [], True, (False, True, False, False)),  # GitHub recognised a license elsewhere
    (["LICENSE-notes.md"], [], False, (False, False, False, False)),  # not a license file name
    ([], ["README"], False, (False, False, False, False)),  # a folder called README is not a README
    ([".travis.yml"], [], False, (False, False, True, False)),
    (["Jenkinsfile"], [], False, (False, False, True, False)),
    ([], [".github"], False, (False, False, False, True)),
    ([], [], False, (False, False, False, False)),
])
def test_hygiene(names, dirs, license_known, expected):
    assert analysis.hygiene(tree(*names, dirs=dirs), license_known) == expected


def test_hygiene_ignores_junk_entries():
    assert analysis.hygiene([None, 3, {"name": 5}, {"type": "file"}, {"name": "README.md"}], False)[0] is True


def test_workflows():
    assert analysis.has_workflows(tree("ci.yml")) and analysis.has_workflows(tree("CD.YAML"))
    assert not analysis.has_workflows(tree("notes.md")) and not analysis.has_workflows([]) and not analysis.has_workflows(None)


# -- levels ---------------------------------------------------------------------------------------------------------

GOOD = dict(has_readme=True, has_license=True, has_ci=True)


def level(*checks):
    return analysis.level_of(list(checks))


def test_levels():
    ontime = [commit("2026-03-01T10:00:00Z")]
    late = [commit("2026-03-02T10:00:00Z")]
    assert level(check(commits=ontime, **GOOD)) == "ok"
    assert level(check(commits=ontime, has_readme=False, has_license=True, has_ci=True)) == "info"
    assert level(check(commits=ontime, has_readme=True, has_license=True, has_ci=False)) == "info"
    assert level(check(commits=ontime, has_readme=None, has_license=None, has_ci=None)) == "ok"  # unknown is not missing
    assert level(check(commits=late, **GOOD)) == "warn"
    assert level(check(status="not_found")) == "alert"
    assert level(check(status="empty"), check("b/c", status="blocked")) == "alert"
    assert level(check(status="not_found"), check("b/c", commits=ontime, **GOOD)) == "warn"
    assert level(check(commits=ontime, private=True, **GOOD)) == "warn"
    assert level(check(status="rate_limited"), check("b/c", commits=ontime, **GOOD)) == "info"
    assert level(check(status="error")) == "info"
    assert level(check(status="not_found"), check("b/c", status="rate_limited")) == "warn"


# -- the report -----------------------------------------------------------------------------------------------------

def report(checks, found=None, **kwargs):
    kwargs.setdefault("due_at", DUE)
    kwargs.setdefault("submitted_at", T("2026-03-01T21:00:00Z"))
    kwargs.setdefault("grace", timedelta(0))
    kwargs.setdefault("authenticated", True)
    return analysis.build_report(checks, found=found or len(checks), plugin_id="github-repo-check", **kwargs)


def test_the_report_of_a_good_repository():
    good = check(commits=[commit("2026-03-01T20:15:00Z", "alice"), commit("2026-02-20T10:00:00Z", "bob")], **GOOD)
    built = report([good])
    display = built.data["display"]
    assert display["level"] == "ok" and display["title"] == "GitHub repositories"
    assert display["table"]["columns"][0] == "Repository"
    assert display["table"]["rows"] == [["alice/app", "checked", 2, "alice (1), bob (1)", "2026-03-01 20:15 UTC",
                                         "on time", "yes", "yes", "yes"]]
    facts = dict((f["label"], f["value"]) for f in display["facts"])
    assert facts["Deadline"] == "2026-03-01 22:00 UTC" and facts["Submitted"] == "2026-03-01 21:00 UTC"
    assert facts["Repositories found"] == "1" and facts["GitHub"] == "with a token"
    assert built.summary == "1 repository found. alice/app: 2 commit(s), last 2026-03-01"
    assert built.data["repos"][0]["last_commit"] == "2026-03-01T20:15:00Z"


def test_the_report_of_a_late_unreadable_and_missing_set():
    late = check(commits=[commit("2026-03-02T09:00:00Z")], has_readme=False, has_license=False, has_ci=False)
    built = report([late, check("b/gone", status="not_found"), check("c/wait", status="rate_limited")], found=7,
                   authenticated=False, grace=timedelta(minutes=30))
    rows = built.data["display"]["table"]["rows"]
    assert rows[0][5] == "1 commit(s) after the deadline" and rows[0][6:] == ["no", "no", "no"]
    assert rows[1][:2] == ["b/gone", "not found, or private"] and rows[1][2] == "-"
    assert rows[2][1] == "incomplete: GitHub rate limit"
    facts = dict((f["label"], f["value"]) for f in built.data["display"]["facts"])
    assert facts["Repositories found"] == "7" and facts["Repositories checked"] == "3"
    assert facts["Deadline"] == "2026-03-01 22:00 UTC (+30 min grace)"
    assert facts["GitHub"] == "without a token (low rate limit)"
    assert built.data["display"]["level"] == "warn"
    assert built.summary.startswith("7 repositories found, 3 checked. alice/app: 1 commit(s)")
    assert "b/gone: not found, or private" in built.summary


def test_a_sample_of_a_big_history_says_so_and_commits_after_submission_are_a_fact():
    big = check(commits=[commit("2026-03-01T21:30:00Z")] * 100, **GOOD)
    big.stats = analysis.analyze_commits([commit("2026-03-01T21:30:00Z")] * 100, total=734, due_at=DUE,
                                         submitted_at=T("2026-03-01T21:00:00Z"))
    facts = dict((f["label"], f["value"]) for f in report([big]).data["display"]["facts"])
    assert facts["Note"] == "authors and dates read from the newest 100 commits"
    assert facts["Commits after submission"] == "100"
    assert report([big]).data["display"]["table"]["rows"][0][2] == 734


def test_no_deadline_is_said():
    built = report([check(commits=[commit("2026-03-01T20:00:00Z")], **GOOD)], due_at=None)
    assert built.data["display"]["table"]["rows"][0][5] == "no deadline"
    assert "Deadline" not in {f["label"] for f in built.data["display"]["facts"]}


def test_private_fork_archived_and_empty_are_said():
    built = report([check(commits=[commit("2026-03-01T20:00:00Z")], private=True, fork=True, archived=True, **GOOD),
                    check("b/e", status="empty")])
    assert built.data["display"]["table"]["rows"][0][1] == "checked (private) (fork) (archived)"
    assert built.data["display"]["table"]["rows"][1][1] == "empty repository"


def test_a_cyrillic_author_and_a_hostile_name_stay_plain_text_within_limits():
    nasty = "<script>alert(1)</script>" * 20 + "\n\x00"
    built = report([check(commits=[commit("2026-03-01T20:00:00Z", "Олена-Шевченко"), commit("2026-03-01T20:00:00Z", nasty)],
                          **GOOD)])
    cell = built.data["display"]["table"]["rows"][0][3]
    assert "Олена-Шевченко (1)" in cell and "\x00" not in cell and "\n" not in cell and len(cell) <= 200
    assert len(built.summary.encode()) <= 500
    json.dumps(built.body())  # serialisable


def test_the_report_holds_no_address_and_no_token_whatever_the_input():
    built = report([check(commits=[commit("2026-03-01T20:00:00Z", "carol")], **GOOD)])
    text = json.dumps(built.body())
    assert "@" not in text and "ghp_" not in text and "Bearer" not in text


def test_ten_repositories_fit_in_the_report_limits():
    checks = [check(f"user{i}/project-{i}", commits=[commit("2026-03-01T20:00:00Z", f"user{i}")] * 3, **GOOD)
              for i in range(10)]
    built = report(checks, found=100)
    assert len(built.data["display"]["table"]["rows"]) == 10
    assert len(json.dumps(built.data, separators=(",", ":")).encode()) <= 16 * 1024
    assert len(built.summary.encode()) <= 500


def test_the_summary_of_a_long_list_is_cut_to_500_bytes_with_cyrillic_names():
    checks = [check(f"олена/проєкт{i}", status="not_found") for i in range(10)]
    # an owner is ASCII on GitHub, but the code must not break on what a person might type into the summary path
    assert len(report(checks).summary.encode()) <= 500


def test_utc_formatting():
    assert analysis.utc(None) == "-"
    assert analysis.utc(T("2026-03-01T23:59:59.999999+02:00")) == "2026-03-01 21:59 UTC"
