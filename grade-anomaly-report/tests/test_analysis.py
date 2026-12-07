"""The arithmetic: every branch, with the edges that make a statistic lie."""

import math
import time
from datetime import UTC, datetime, timedelta, timezone

import pytest


def entries(mod, scores, *, top=100, published=None):
    return [mod.analysis.Entry(f"s{i:05d}", float(s), float(top), published) for i, s in enumerate(scores)]


def run(mod, scores, rules=None, **kw):
    rules = rules or mod.analysis.Rules()
    return mod.analysis.analyse(entries(mod, scores, top=kw.pop("top", 100)), rules, **kw)


# ---- reading numbers and rows -------------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("7.50", 7.5), (7, 7.0), (0, 0.0), ("  12 ", 12.0), (2.25, 2.25), ("0.00", 0.0),
    (None, None), ("", None), ("abc", None), ("NaN", None), ("Infinity", None), ("-1", None), (-0.5, None),
    (True, None), ("1e999999", None), ([], None), ({}, None), ("١٢", 12.0),  # Arabic-Indic digits are digits
])
def test_parse_number(mod, raw, expected):
    assert mod.analysis.parse_number(raw) == expected


def test_collect_separates_scores_missing_scores_and_junk(mod):
    rows = [
        {"student_id": "a", "score": "80.00", "max_points": "100.00", "published_at": "2026-02-02T10:00:00Z"},
        {"student_id": "b", "score": None, "max_points": "100.00", "published_at": "2026-02-02T10:00:00Z"},
        {"student_id": "c", "score": "oops", "max_points": "100.00", "published_at": "2026-02-02T10:00:00Z"},
        {"student_id": "d", "score": "5", "max_points": "0", "published_at": "2026-02-02T10:00:00Z"},
        {"student_id": "e", "score": "5", "max_points": None, "published_at": "garbage"},
        {"score": "5", "max_points": "10"}, "not a row", None,
    ]
    found, ungraded, invalid = mod.analysis.collect(rows, fallback_max="20")
    assert [(e.student_id, e.score, e.max_points) for e in found] == [("a", 80.0, 100.0), ("e", 5.0, 20.0)]
    assert found[1].published_at is None  # an unreadable time is "unknown", not a crash
    assert (ungraded, invalid) == (1, 5)  # c, d, no id, "not a row", None


def test_collect_without_any_maximum_cannot_make_a_percent(mod):
    found, ungraded, invalid = mod.analysis.collect([{"student_id": "a", "score": "5"}], fallback_max=None)
    assert (found, ungraded, invalid) == ([], 0, 1)


def test_collect_keeps_the_latest_grade_of_a_student(mod):
    rows = [
        {"student_id": "a", "score": "10", "max_points": "100", "published_at": "2026-02-02T10:00:00Z"},
        {"student_id": "a", "score": "90", "max_points": "100", "published_at": "2026-02-03T10:00:00Z"},
        {"student_id": "a", "score": "50", "max_points": "100", "published_at": "2026-02-01T10:00:00Z"},
    ]
    found, _, _ = mod.analysis.collect(rows)
    assert [e.score for e in found] == [90.0]


def test_a_later_grade_without_a_score_replaces_an_earlier_score(mod):
    rows = [
        {"student_id": "a", "score": "90", "max_points": "100", "published_at": "2026-02-02T10:00:00Z"},
        {"student_id": "a", "score": None, "max_points": "100", "published_at": "2026-02-03T10:00:00Z"},
    ]
    assert mod.analysis.collect(rows) == ([], 1, 0)


def test_rules_ignore_senseless_settings(mod):
    d = mod.analysis.Rules()
    assert mod.analysis.Rules.from_settings({}) == d
    junk = {"z_threshold": "x", "min_grades": 1, "pile_up_percent": float("nan"), "identical_percent": 5000,
            "late_grading_days": None}
    assert mod.analysis.Rules.from_settings(junk) == d
    good = mod.analysis.Rules.from_settings({"z_threshold": 2, "min_grades": 5.9, "pile_up_percent": 50,
                                             "identical_percent": 60, "late_grading_days": 7})
    assert good == mod.analysis.Rules(2, 5, 50, 60, 7)


# ---- the statistics ------------------------------------------------------------------------------------------


def test_modified_z_flags_the_far_value_and_not_the_crowd(mod):
    z = mod.analysis.modified_z([70, 71, 69, 72, 68, 70, 71, 5])
    assert z[-1] < -3.5 and all(abs(x) < 3.5 for x in z[:-1])


def test_modified_z_with_small_or_flat_input_is_zero(mod):
    f = mod.analysis.modified_z
    assert f([]) == [] and f([5]) == [0.0] and f([1, 100]) == [0.0, 0.0]
    assert f([7, 7, 7, 7]) == [0.0] * 4


def test_modified_z_falls_back_to_the_mean_deviation_when_the_mad_is_zero(mod):
    values = [70] * 9 + [100]  # MAD is 0: more than half are equal
    z = mod.analysis.modified_z(values)
    assert z[-1] > 3.5 and z[0] == 0.0
    assert z[-1] == pytest.approx(30 / (1.253314 * 3))


def test_a_huge_value_does_not_hide_itself_in_the_mean(mod):
    z = mod.analysis.modified_z([50, 52, 51, 49, 50, 51, 48, 1_000_000])
    assert z[-1] > 100 and all(abs(x) < 3.5 for x in z[:-1])


def test_iqr_fences(mod):
    f = mod.analysis.iqr_fences
    assert f([1, 2, 3]) is None  # under four values
    assert f([5, 5, 5, 5, 9]) is None  # no spread between the quartiles: everything else would be an "outlier"
    low, high = f([10, 20, 30, 40, 50, 60, 70, 80])
    assert low < 10 and high > 80


def test_describe(mod):
    assert mod.analysis.describe([]) is None
    one = mod.analysis.describe([42.0])
    assert (one.n, one.mean, one.median, one.stdev) == (1, 42.0, 42.0, 0.0)
    s = mod.analysis.describe([1.0, 2.0, 3.0, 4.0])
    assert (s.mean, s.median, s.minimum, s.maximum) == (2.5, 2.5, 1.0, 4.0)
    assert s.stdev == pytest.approx(math.sqrt(5 / 3))


# ---- one assignment ------------------------------------------------------------------------------------------


def test_an_empty_assignment_is_info_and_does_not_crash(mod):
    a = run(mod, [])
    assert (a.graded, a.stats, a.flags, a.level, a.analysed) == (0, None, (), "info", False)


def test_one_student_is_described_but_never_judged(mod):
    a = run(mod, [100])
    assert a.stats.mean == 100 and not a.analysed and a.flags == () and a.level == "info"
    assert a.ceiling == 1 and not a.ceiling_flag  # one full mark is not a pile-up


def test_below_the_minimum_no_statistical_flag_is_raised(mod):
    a = run(mod, [0, 0, 0, 100, 100, 100, 5])  # 7 grades, the minimum is 8
    assert not a.analysed and a.flags == () and (a.floor, a.ceiling) == (3, 3)


def test_a_normal_class_is_ok(mod):
    a = run(mod, [55, 62, 70, 74, 78, 81, 85, 90, 66, 72])
    assert a.flags == () and a.level == "ok" and a.analysed and a.outliers == ()


def test_an_outlier_is_found_with_its_direction(mod):
    a = run(mod, [70, 72, 68, 71, 69, 70, 73, 67, 70, 5, 100])
    assert [(o.student_id, o.direction) for o in a.outliers] == [("s00009", "low"), ("s00010", "high")]
    assert a.flags == ("outliers",) and a.level == "warn"


def test_a_high_outlier(mod):
    a = run(mod, [20, 22, 18, 21, 19, 20, 23, 17, 20, 99])
    assert [o.direction for o in a.outliers] == ["high"] and a.outliers[0].student_id == "s00009"


def test_the_threshold_is_strict_and_a_setting(mod):
    scores = [50, 60, 70, 80, 90, 55, 65, 75, 85, 95]
    assert run(mod, scores).outliers == ()
    strict = mod.analysis.Rules(z_threshold=1.0)
    assert run(mod, scores, strict).outliers


def test_ties_everywhere_make_identical_grades_not_outliers(mod):
    a = run(mod, [70] * 10)
    assert a.outliers == () and a.identical == (70.0, 10) and a.flags == ("identical",) and a.level == "alert"


def test_almost_identical_grades(mod):
    a = run(mod, [70] * 9 + [71])
    assert a.identical == (70.0, 9)


def test_identical_needs_the_share_and_three_students(mod):
    assert run(mod, [70] * 7 + [60, 80, 90]).identical is None  # 70 % < 80 %
    loose = mod.analysis.Rules(min_grades=3, identical_percent=50)
    assert run(mod, [70, 70, 90], loose).identical is None  # two is not three
    assert run(mod, [70, 70, 70, 90], loose).identical == (70.0, 3)


def test_when_two_values_tie_for_the_most_common_the_lower_one_is_named(mod):
    rules = mod.analysis.Rules(identical_percent=30)
    assert run(mod, [60] * 3 + [80] * 3 + [10, 20, 30, 40], rules).identical == (60.0, 3)


def test_a_pile_at_zero(mod):
    a = run(mod, [0, 0, 0, 0, 60, 70, 80, 75, 65, 85])
    assert a.floor == 4 and a.floor_flag and not a.ceiling_flag and "floor" in a.flags


def test_a_pile_at_the_maximum_is_not_also_reported_as_identical(mod):
    a = run(mod, [100] * 10)
    assert a.ceiling_flag and a.identical is None and a.flags == ("ceiling",) and a.level == "warn"
    assert a.outliers == ()


def test_a_few_zeros_are_not_a_pile(mod):
    assert not run(mod, [0, 0, 60, 70, 80, 75, 65, 85, 90, 88]).floor_flag  # 20 %, and only two


def test_pile_up_share_is_a_setting(mod):
    scores = [0, 0, 0, 60, 70, 80, 75, 65, 85, 90]  # 30 %
    assert run(mod, scores).floor_flag
    assert not run(mod, scores, mod.analysis.Rules(pile_up_percent=40)).floor_flag


def test_scores_above_the_maximum_count_as_the_maximum(mod):
    a = run(mod, [105, 100, 110, 60, 70, 65, 75, 68, 72, 71])
    assert a.ceiling == 3 and a.ceiling_flag


def test_different_scales_are_compared_as_percent(mod):
    a = mod.analysis.analyse(entries(mod, [8, 7, 9, 8, 7, 8, 9, 8, 0.5, 8], top=10), mod.analysis.Rules())
    assert a.stats.maximum == 90.0 and [o.direction for o in a.outliers] == ["low"]


def test_cyrillic_ids_and_unicode_do_not_matter_to_the_arithmetic(mod):
    es = [mod.analysis.Entry(f"студент-{i}", float(s), 100.0, None) for i, s in
          enumerate([70, 72, 68, 71, 69, 70, 73, 67, 70, 5])]
    a = mod.analysis.analyse(es, mod.analysis.Rules())
    assert a.outliers[0].student_id == "студент-9"


# ---- late grading --------------------------------------------------------------------------------------------


def dated(mod, published):
    return [mod.analysis.Entry(f"s{i}", 70.0, 100.0, p) for i, p in enumerate(published)]


def test_late_grading_is_strictly_more_than_the_days(mod):
    due = datetime(2026, 2, 1, tzinfo=UTC)
    edge = due + timedelta(days=14)
    es = dated(mod, [edge, edge + timedelta(seconds=1), due - timedelta(days=3), None])
    a = mod.analysis.analyse(es, mod.analysis.Rules(), due_at=due)
    assert [x.student_id for x in a.late] == ["s1"] and a.flags == ("late",) and a.level == "warn"
    assert a.late[0].days == pytest.approx(14 + 1 / 86400)


def test_late_grading_works_with_one_grade_and_without_a_deadline(mod):
    due = datetime(2026, 2, 1, tzinfo=UTC)
    es = dated(mod, [due + timedelta(days=30)])
    assert mod.analysis.analyse(es, mod.analysis.Rules(), due_at=due).late
    assert mod.analysis.analyse(es, mod.analysis.Rules(), due_at=None).late == ()


def test_late_grading_compares_instants_across_time_zones_and_dst(mod):
    # Kyiv: the clocks go forward on 2026-03-29 (UTC+2 -> UTC+3). A deadline at 23:59 local on Mar 28 is
    # 21:59Z; 14 days later is Apr 11 21:59Z, which is Apr 12 00:59 local (UTC+3): the day count is of real time.
    kyiv_before = timezone(timedelta(hours=2))
    kyiv_after = timezone(timedelta(hours=3))
    due = datetime(2026, 3, 28, 23, 59, tzinfo=kyiv_before)
    exactly = datetime(2026, 4, 12, 0, 59, tzinfo=kyiv_after)  # = due + 14 days of real time
    later = exactly + timedelta(minutes=1)
    a = mod.analysis.analyse(dated(mod, [exactly, later]), mod.analysis.Rules(), due_at=due)
    assert [x.student_id for x in a.late] == ["s1"]
    # The same wall-clock time a calendar fortnight later is an hour earlier in real time: not late.
    wall = datetime(2026, 4, 11, 23, 59, tzinfo=kyiv_after)  # 14 calendar days on the wall, 14 days - 1 h of time
    assert not mod.analysis.analyse(dated(mod, [wall]), mod.analysis.Rules(), due_at=due).late


def test_the_core_times_are_read_with_their_offsets(mod):
    parse = mod.analysis.parse_time
    assert parse("2026-03-29T01:30:00+02:00") == parse("2026-03-28T23:30:00Z")
    assert parse("2026-03-28T23:30:00") == parse("2026-03-28T23:30:00Z")  # naive means UTC
    assert parse("nonsense") is None and parse(None) is None and parse(5) is None


# ---- the course ----------------------------------------------------------------------------------------------


def test_student_means_pool_assignments(mod):
    a = entries(mod, [100, 50])
    b = entries(mod, [60])
    means = mod.analysis.student_means({"x": a, "y": b})
    assert means == {"s00000": 80.0, "s00001": 50.0}


def test_course_outliers_need_a_crowd_and_a_spread(mod):
    rules = mod.analysis.Rules()
    few = {f"s{i}": 70.0 + i for i in range(5)}
    assert mod.analysis.course_outliers(few, rules) == []  # under min_grades students
    flat = {f"s{i}": 70.0 for i in range(12)}
    assert mod.analysis.course_outliers(flat, rules) == []  # no spread: nothing stands out
    crowd = {f"s{i}": 60.0 + i for i in range(12)}
    crowd["low"], crowd["high"] = 5.0, 150.0
    found = mod.analysis.course_outliers(crowd, rules)
    assert {(o.student_id, o.direction) for o in found} == {("low", "low"), ("high", "high")}
    assert found[0].student_id == "high"  # the farthest from the middle first


def test_worst_level(mod):
    assert mod.analysis.worst([]) == "info"
    assert mod.analysis.worst(["ok", "warn", "info"]) == "warn"
    assert mod.analysis.worst(["alert", "warn"]) == "alert"


# ---- huge input ----------------------------------------------------------------------------------------------


def test_fifty_thousand_grades_take_well_under_a_few_seconds(mod):
    import random
    rnd = random.Random(7)
    scores = [min(100, max(0, rnd.gauss(70, 12))) for _ in range(50_000)]
    start = time.perf_counter()
    a = run(mod, scores)
    assert a.graded == 50_000 and a.analysed
    assert time.perf_counter() - start < 5
