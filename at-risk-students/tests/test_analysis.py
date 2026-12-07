"""The risk rule on its own: rows in, levels out. No core, no plugin."""

import math
import time
from datetime import UTC, datetime

import pytest

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
def a(mod):
    return mod.analysis


def work(i, due="2026-02-01T00:00:00Z", max_points="100"):
    return {"id": f"w{i}", "due_at": due, "max_points": max_points}


def sub(student, at="2026-01-30T10:00:00Z", late=False):
    return {"student_id": student, "submitted_at": at, "is_late": late}


def grade(student, assignment, score, at="2026-02-10T00:00:00Z", maximum="100"):
    return {"student_id": student, "assignment_id": assignment, "score": score, "max_points": maximum,
            "published_at": at}


def run(a, roster, works, grades=(), subs=None, rules=None, now=NOW):
    subs = {w["id"]: [] for w in works} if subs is None else subs
    return a.assess(roster, works, list(grades), subs, now, rules or a.Rules())


def one(course, student="s1"):
    return next(r for r in course.risks if r.student_id == student)


# ---- empty and tiny inputs ---------------------------------------------------------------------------------------


def test_an_empty_course_has_nobody(a):
    course = run(a, {}, [])
    assert course.risks == [] and course.assignments_due == 0 and course.count("high") == 0


def test_students_without_any_assignment_are_low(a):
    course = run(a, {"s1": "Олена К."}, [])
    risk = one(course)
    assert (risk.level, risk.missing, risk.late, risk.graded, risk.average, risk.trend, risk.reasons) == (
        "low", 0, 0, 0, None, None, [])


def test_one_student_who_did_everything_is_low(a):
    works = [work(1), work(2)]
    course = run(a, {"s1": "A"}, works, [grade("s1", "w1", "90"), grade("s1", "w2", "80")],
                 {"w1": [sub("s1")], "w2": [sub("s1")]})
    risk = one(course)
    assert risk.level == "low" and risk.average == 85.0 and risk.missing == 0 and risk.graded == 2


# ---- missing -----------------------------------------------------------------------------------------------------


def test_missing_is_past_due_and_nothing_handed_in_or_graded(a):
    works = [work(i) for i in range(1, 6)]
    subs = {"w1": [sub("s1")], "w2": [], "w3": [], "w4": [], "w5": []}
    course = run(a, {"s1": "A"}, works, [grade("s1", "w2", "70")], subs)
    assert one(course).missing == 3  # w1 handed in, w2 graded by hand, w3..w5 nothing


def test_an_assignment_not_yet_due_or_without_deadline_is_never_missing(a):
    works = [work(1, due="2026-03-02T12:00:01Z"), work(2, due=None), work(3, due="garbage")]
    course = run(a, {"s1": "A"}, works, subs={"w1": [], "w2": [], "w3": []})
    assert one(course).missing == 0 and course.assignments_due == 0


def test_the_deadline_itself_counts_as_past(a):
    course = run(a, {"s1": "A"}, [work(1, due="2026-03-02T12:00:00Z")], subs={"w1": []})
    assert one(course).missing == 1 and course.assignments_due == 1


def test_an_assignment_whose_submissions_were_not_read_is_not_counted(a):
    course = run(a, {"s1": "A"}, [work(1), work(2)], subs={"w1": []})  # w2 vanished while reading
    assert one(course).missing == 1 and course.assignments_due == 1


def test_deadlines_in_other_offsets_compare_as_instants(a):
    # 13:00+02:00 is 11:00Z, before the 12:00Z clock; 13:00-02:00 is 15:00Z, after it.
    works = [work(1, due="2026-03-02T13:00:00+02:00"), work(2, due="2026-03-02T13:00:00-02:00")]
    course = run(a, {"s1": "A"}, works, subs={"w1": [], "w2": []})
    assert one(course).missing == 1


def test_submissions_and_grades_of_strangers_are_ignored(a):
    course = run(a, {"s1": "A"}, [work(1)], [grade("ghost", "w1", "10"), grade("s1", "nope", "10")],
                 {"w1": [sub("ghost")]})
    risk = one(course)
    assert risk.missing == 1 and risk.graded == 0 and len(course.risks) == 1


# ---- late --------------------------------------------------------------------------------------------------------


def test_late_follows_the_first_submitted_attempt(a):
    works = [work(1), work(2), work(3)]
    subs = {
        "w1": [sub("s1", "2026-02-05T00:00:00Z", True), sub("s1", "2026-02-06T00:00:00Z", False)],  # first was late
        "w2": [sub("s1", "2026-01-30T00:00:00Z", False), sub("s1", "2026-02-06T00:00:00Z", True)],  # resubmitted late
        "w3": [sub("s1", "2026-02-09T00:00:00Z", True)],
    }
    course = run(a, {"s1": "A"}, works, subs=subs)
    assert one(course).late == 2 and one(course).missing == 0


def test_a_submission_without_a_usable_time_is_not_counted(a):
    course = run(a, {"s1": "A"}, [work(1)], subs={"w1": [sub("s1", at=None, late=True)]})
    assert one(course).late == 0 and one(course).missing == 1


# ---- grades, percent, average ---------------------------------------------------------------------------------


@pytest.mark.parametrize("score, maximum, fallback, expected", [
    ("50", "100", None, 50.0), ("7.5", "10", None, 75.0), ("0", "10", None, 0.0), ("12", "10", None, 120.0),
    (None, "10", None, None), ("abc", "10", None, None), ("NaN", "10", None, None), ("Infinity", "10", None, None),
    ("5", "0", None, None), ("5", "-3", None, None), ("5", None, "10", 50.0), ("5", "0", "20", 25.0),
    (5, 10, None, 50.0), (True, 10, None, None), ("5", "bad", None, None),
])
def test_percent(a, score, maximum, fallback, expected):
    got = a.percent({"score": score, "max_points": maximum}, fallback)
    assert got == expected if expected is None else math.isclose(got, expected)


def test_a_grade_without_a_number_counts_as_handled_but_not_in_the_average(a):
    course = run(a, {"s1": "A"}, [work(1), work(2)], [grade("s1", "w1", None), grade("s1", "w2", "80")],
                 {"w1": [], "w2": []})
    risk = one(course)
    assert risk.missing == 0 and risk.graded == 1 and risk.average == 80.0


def test_the_average_signal_needs_min_graded(a):
    rules = a.Rules(min_graded=2)
    one_grade = run(a, {"s1": "A"}, [work(1)], [grade("s1", "w1", "10")], {"w1": [sub("s1")]}, rules)
    assert one(one_grade).level == "low" and one(one_grade).average == 10.0
    two = run(a, {"s1": "A"}, [work(1), work(2)], [grade("s1", "w1", "10"), grade("s1", "w2", "20")],
              {"w1": [sub("s1")], "w2": [sub("s1")]}, rules)
    assert one(two).level == "high" and one(two).reasons == ["average 15%"]


@pytest.mark.parametrize("score, level", [(70, "low"), (69.9, "medium"), (50, "medium"), (49.9, "high"), (0, "high")])
def test_average_boundaries(a, score, level):
    works = [work(1), work(2)]
    course = run(a, {"s1": "A"}, works, [grade("s1", "w1", score), grade("s1", "w2", score)],
                 {"w1": [sub("s1")], "w2": [sub("s1")]})
    assert one(course).level == level


@pytest.mark.parametrize("count, level", [(1, "low"), (2, "medium"), (3, "medium"), (4, "high"), (9, "high")])
def test_missing_boundaries(a, count, level):
    works = [work(i) for i in range(1, count + 1)]
    course = run(a, {"s1": "A"}, works)
    assert one(course).level == level


@pytest.mark.parametrize("count, level", [(2, "low"), (3, "medium"), (5, "medium"), (6, "high")])
def test_late_boundaries(a, count, level):
    works = [work(i) for i in range(1, count + 1)]
    subs = {w["id"]: [sub("s1", late=True)] for w in works}
    assert one(run(a, {"s1": "A"}, works, subs=subs)).level == level


def test_a_second_grade_for_the_same_work_replaces_the_first(a):
    course = run(a, {"s1": "A"}, [work(1), work(2)],
                 [grade("s1", "w1", "10"), grade("s1", "w1", "90"), grade("s1", "w2", "90")],
                 {"w1": [sub("s1")], "w2": [sub("s1")]})
    assert one(course).average == 90.0 and one(course).graded == 2


def test_the_reasons_name_every_signal_and_the_level_is_the_strongest(a):
    works = [work(i) for i in range(1, 8)]
    subs = {w["id"]: [] for w in works}
    subs["w1"] = [sub("s1", late=True)]
    risk = one(run(a, {"s1": "A"}, works, subs=subs))
    assert risk.level == "high" and risk.reasons == ["6 missing"]
    subs.update({"w2": [sub("s1", late=True)], "w3": [sub("s1", late=True)]})
    risk = one(run(a, {"s1": "A"}, works, subs=subs))
    assert risk.missing == 4 and risk.late == 3 and risk.reasons == ["4 missing", "3 late"] and risk.level == "high"


# ---- trend ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("series, expected", [
    ([], None), ([50], None), ([50, 60, 70], None), ([80, 80, 60, 60], -20.0), ([60, 60, 80, 80], 20.0),
    ([90, 90, 90, 30, 30, 30], -60.0), ([10, 90, 90, 90, 30, 30, 30], -60.0), ([70, 70, 70, 70], 0.0),
    ([100, 100, 100, 100, 70], -15.0),
])
def test_trend(a, series, expected):
    got = a.trend(series)
    assert got == expected if expected is None else math.isclose(got, expected)


def test_a_falling_student_is_medium_even_with_a_good_average(a):
    works = [work(i) for i in range(1, 5)]
    scores = [100, 100, 80, 80]
    grades = [grade("s1", w["id"], s, at=f"2026-02-{10 + i}T00:00:00Z") for i, (w, s) in enumerate(zip(works, scores))]
    course = run(a, {"s1": "A"}, works, grades, {w["id"]: [sub("s1")] for w in works})
    risk = one(course)
    assert risk.average == 90.0 and risk.trend == -20.0 and risk.level == "medium"
    assert risk.reasons == ["falling 20 points"]


def test_a_rising_student_is_low(a):
    works = [work(i) for i in range(1, 5)]
    grades = [grade("s1", w["id"], s, at=f"2026-02-{10 + i}T00:00:00Z") for i, (w, s) in enumerate(zip(works, [75, 75, 100, 100]))]
    assert one(run(a, {"s1": "A"}, works, grades, {w["id"]: [sub("s1")] for w in works})).level == "low"


def test_the_trend_follows_publication_time_not_row_order(a):
    works = [work(i) for i in range(1, 5)]
    rows = [grade("s1", "w3", 60, at="2026-02-13T00:00:00Z"), grade("s1", "w1", 100, at="2026-02-10T00:00:00Z"),
            grade("s1", "w4", 60, at="2026-02-14T00:00:00Z"), grade("s1", "w2", 100, at="2026-02-11T00:00:00Z")]
    risk = one(run(a, {"s1": "A"}, works, rows, {w["id"]: [sub("s1")] for w in works}))
    assert risk.trend == -40.0


def test_a_grade_without_a_publication_time_is_the_oldest(a):
    works = [work(i) for i in range(1, 5)]
    rows = [grade("s1", "w1", 100, at="broken"), grade("s1", "w2", 100, at="2026-02-11T00:00:00Z"),
            grade("s1", "w3", 60, at="2026-02-12T00:00:00Z"), grade("s1", "w4", 60, at="2026-02-13T00:00:00Z")]
    assert one(run(a, {"s1": "A"}, works, rows, {w["id"]: [sub("s1")] for w in works})).trend == -40.0


# ---- ordering and ties ---------------------------------------------------------------------------------------------


def test_the_list_is_sorted_by_level_then_missing_then_average_then_name(a):
    works = [work(i) for i in range(1, 5)]
    roster = {"s1": "Юлія", "s2": "Андрій", "s3": "андрій", "s4": "Богдан", "s5": "Ігор"}
    subs = {w["id"]: [sub(s) for s in ("s4", "s5")] for w in works}
    grades = [grade("s5", w["id"], 10) for w in works]
    course = run(a, roster, works, grades, subs)
    # s1, s2, s3 miss all four (high); s5 averages 10% (high, none missing); s4 is fine.
    assert [r.student_id for r in course.risks] == ["s2", "s3", "s1", "s5", "s4"]


def test_identical_students_are_ordered_by_id(a):
    works = [work(1), work(2)]
    roster = {"b": "Марія П.", "a": "Марія П."}
    assert [r.student_id for r in run(a, roster, works).risks] == ["a", "b"]


# ---- settings ------------------------------------------------------------------------------------------------------


def test_default_rules_from_nothing(a):
    assert a.Rules.from_settings({}) == a.Rules()


def test_rules_from_settings_take_numbers_and_ignore_junk(a):
    rules = a.Rules.from_settings({"missing_high": 9, "missing_medium": 3, "late_high": "x", "average_medium": True,
                                   "trend_drop": float("nan"), "min_graded": 0, "digest_enabled": "yes"})
    assert (rules.missing_high, rules.missing_medium, rules.late_high, rules.average_medium) == (9, 3, 6, 70.0)
    assert rules.trend_drop == 15.0 and rules.min_graded == 1 and rules.digest_enabled is True


def test_contradicting_thresholds_are_pulled_together(a):
    rules = a.Rules.from_settings({"missing_medium": 8, "missing_high": 3, "late_medium": 9, "late_high": 2,
                                   "average_medium": 40, "average_high": 60})
    assert (rules.missing_medium, rules.missing_high) == (3, 3)
    assert (rules.late_medium, rules.late_high) == (2, 2)
    assert (rules.average_high, rules.average_medium) == (40.0, 40.0)


def test_the_rule_is_described_in_words(a):
    high, medium = a.Rules().describe()
    assert "4 or more missing" in high and "6 or more late" in high and "below 50%" in high
    assert "2 or more missing" in medium and "below 70%" in medium and "falling by 15 points" in medium


def test_custom_rules_change_the_outcome(a):
    works = [work(1)]
    assert one(run(a, {"s1": "A"}, works)).level == "low"
    assert one(run(a, {"s1": "A"}, works, rules=a.Rules(missing_medium=1, missing_high=1))).level == "high"


# ---- huge input -----------------------------------------------------------------------------------------------------


def test_two_thousand_students_and_sixty_assignments_are_quick(a):
    roster = {f"s{i:04d}": f"Студент {i}" for i in range(2000)}
    works = [work(i) for i in range(60)]
    subs = {w["id"]: [sub(f"s{i:04d}") for i in range(0, 2000, 2)] for w in works}
    grades = [grade(f"s{i:04d}", w["id"], 40 + i % 50) for w in works for i in range(0, 2000, 2)]
    started = time.perf_counter()
    course = run(a, roster, works, grades, subs)
    assert time.perf_counter() - started < 10
    assert len(course.risks) == 2000 and course.count("high") >= 1000  # the odd half handed in nothing
    assert all(r.missing == 60 for r in course.risks if int(r.student_id[1:]) % 2)
