"""The pure computation: no core, no clock. Every branch of the statistics, with the edges."""

import importlib
import random
import time
from decimal import Decimal

import pytest

ia = importlib.import_module("quiz-item-analysis.analysis")
D = Decimal


def q(id="q1", kind="number", points=1, options=(), label=None):
    return ia.Question(id, kind, D(points), tuple(options), label or id)


def sheet(student, scores, answers=None):
    return ia.Sheet(student, {k: D(str(v)) for k, v in scores.items()}, answers)


def spread(n, one_point_for):
    """n students s0..s(n-1); student i scores 1 on q1 when one_point_for(i), and has i correct answers elsewhere
    (so the total orders them by i)."""
    return [sheet(f"s{i}", {"q1": int(one_point_for(i)), "q2": i}) for i in range(n)]


# ---- reading the core --------------------------------------------------------------------------------------------


def test_scores_are_decimal_text_and_junk_is_none():
    assert ia.to_decimal("1.50") == D("1.50") and ia.to_decimal(2) == D(2)
    for junk in (None, True, "", "abc", "NaN", "Infinity", "-inf", [], {}):
        assert ia.to_decimal(junk) is None


def test_the_label_is_the_prompt_text_cyrillic_and_shortened():
    prompt = {"type": "doc", "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "Яка  столиця"}, {"type": "text", "text": "України?"}]}]}
    assert ia.text_of(prompt) == "Яка столиця України?"
    long = {"type": "text", "text": "ж" * 200}
    assert ia.text_of(long) == "ж" * 49 + "…" and len(ia.text_of(long)) == 50
    assert ia.text_of(None) == ia.text_of("text") == ia.text_of(5) == ""


def test_a_prompt_nested_to_the_stack_limit_does_not_recurse():
    node = {"type": "text", "text": "deep"}
    for _ in range(5000):
        node = {"type": "x", "content": [node]}
    assert ia.text_of(node) == ""  # cut at the node budget, no RecursionError
    wide = {"content": [{"text": "w"} for _ in range(100000)]}
    assert len(ia.text_of(wide)) <= 50


def test_questions_are_read_leniently_in_order():
    config = {"questions": [
        {"id": "a", "type": "single_choice", "points": "2", "prompt": {"text": "Alpha"},
         "options": [{"id": "x"}, {"id": "y"}, {"id": "x"}, "junk", {"nope": 1}]},
        {"id": "a", "type": "number", "points": "1"},                    # repeated id
        {"id": "b", "type": "number", "points": "0"},                    # no points to earn
        {"id": "c", "type": "number", "points": "many"},
        {"id": 7, "type": "number", "points": "1"},
        {"type": "number", "points": "1"},
        "not a question",
        {"id": "d", "type": "long_text", "points": "5"},
    ]}
    found = ia.questions_of(config)
    assert [x.id for x in found] == ["a", "d"]
    assert found[0].options == ("x", "y") and found[0].label == "Alpha" and found[1].label == "d"
    for junk in (None, [], "x", {}, {"questions": "x"}):
        assert ia.questions_of(junk) == []


def test_sheet_scores_drop_what_is_not_a_number():
    assert ia.sheet_scores({"q1": "1", "q2": None, "q3": "x", 4: "1"}) == {"q1": D(1)}
    assert ia.sheet_scores(None) == ia.sheet_scores([]) == {}


# ---- one attempt per student -------------------------------------------------------------------------------------


def attempt(id, student, number, submitted, **scores):
    return {"id": id, "student_id": student, "attempt": number, "submitted_at": submitted,
            "scores": {k: str(v) for k, v in scores.items()}}


ATTEMPTS = [
    attempt("a1", "s1", 1, "2026-03-01T10:00:00Z", q1=0),
    attempt("a2", "s1", 2, "2026-03-01T11:00:00Z", q1=1),
    attempt("a3", "s1", 3, "2026-03-01T12:00:00Z", q1=1),
    attempt("b1", "s2", 1, "2026-03-01T10:30:00Z", q1=1),
]


@pytest.mark.parametrize("policy,expected", [("first", ["a1", "b1"]), ("last", ["b1", "a3"]), ("best", ["b1", "a2"])])
def test_one_attempt_per_student_by_policy(policy, expected):
    picked = ia.pick_attempts(ATTEMPTS, policy, [q("q1")])
    assert [a["id"] for a in picked] == expected  # in the order they were submitted; best ties go to the earlier


def test_attempts_that_are_not_attempts_are_dropped_and_order_does_not_matter():
    shuffled = [*ATTEMPTS, "x", {"id": 1}, {"student_id": "s"}, {"id": "z"}]
    random.Random(1).shuffle(shuffled)
    assert [a["id"] for a in ia.pick_attempts(shuffled, "first", [q("q1")])] == ["a1", "b1"]
    assert ia.pick_attempts([], "first", []) == []


# ---- groups ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("n,k", [(0, 0), (1, 0), (2, 1), (3, 1), (4, 1), (5, 1), (10, 3), (11, 3), (100, 27), (1000, 270)])
def test_group_size_is_27_percent_rounded_half_up_and_at_least_one(n, k):
    assert ia.group_size(n) == k


def test_groups_are_the_extremes_and_weights_add_up_to_the_size():
    totals = {f"s{i}": D(i) for i in range(10)}
    assert ia.group_weights(totals, True) == {"s9": 1.0, "s8": 1.0, "s7": 1.0}
    assert ia.group_weights(totals, False) == {"s0": 1.0, "s1": 1.0, "s2": 1.0}
    assert ia.group_weights({"a": D(1)}, True) == {}


def test_ties_on_the_cut_are_shared_so_the_groups_do_not_depend_on_the_order():
    totals = {"a": D(9), "b": D(5), "c": D(5), "d": D(5), "e": D(5), "f": D(1), "g": D(0), "h": D(0), "i": D(0), "j": D(0)}
    upper = ia.group_weights(totals, True)           # k = 3: "a" fully, the four tied on 5 share two places
    assert upper["a"] == 1.0 and {upper[s] for s in "bcde"} == {0.5} and sum(upper.values()) == pytest.approx(3)
    reversed_totals = dict(reversed(list(totals.items())))
    assert ia.group_weights(reversed_totals, True) == upper
    lower = ia.group_weights(totals, False)          # the four zeros share three places
    assert {lower[s] for s in "ghij"} == {0.75} and sum(lower.values()) == pytest.approx(3)


def test_a_class_that_all_scored_alike_has_equal_groups_and_no_discrimination():
    sheets = [sheet(f"s{i}", {"q1": 1}) for i in range(10)]
    stat = ia.analyze([q("q1")], sheets).stats[0]
    assert stat.discrimination == 0 and stat.difficulty == 1.0 and stat.flags == [ia.TOO_EASY]


# ---- difficulty, discrimination, flags ---------------------------------------------------------------------------


def stat_of(result, qid="q1"):
    return next(s for s in result.stats if s.question.id == qid)


def test_a_question_only_the_strong_get_right_discriminates_fully():
    questions = [q("q1"), q("q2", points=100)]
    result = ia.analyze(questions, spread(10, lambda i: i >= 5))
    stat = stat_of(result)
    assert stat.difficulty == pytest.approx(0.5) and stat.discrimination == pytest.approx(1.0) and stat.flags == []
    assert result.group_size == 3 and result.students == 10 and stat.scored == 10 and stat.number == 1


def test_a_question_only_the_weak_get_right_has_negative_discrimination_and_is_flagged():
    stat = stat_of(ia.analyze([q("q1"), q("q2", points=100)], spread(10, lambda i: i < 5)))
    assert stat.discrimination == pytest.approx(-1.0) and stat.flags == [ia.NEGATIVE]


def test_a_barely_negative_discrimination_that_rounds_to_zero_is_not_flagged():
    # 1000 students, groups of 270: one more weak than strong student got it right -> -1/270 = -0.0037, which shows
    # as -0.00 in the table, so it is not called negative; two more (-0.0074 -> -0.01) is
    def sheets(extra):
        right = set(range(0, 135 + extra)) | set(range(1000 - 135, 1000))
        return [sheet(f"s{i}", {"q1": int(i in right), "q2": i}) for i in range(1000)]
    questions = [q("q1"), q("q2", points=1000)]
    one = stat_of(ia.analyze(questions, sheets(1)))
    assert -0.005 < one.discrimination < 0 and ia.NEGATIVE not in one.flags
    two = stat_of(ia.analyze(questions, sheets(2)))
    assert two.discrimination < -0.005 and ia.NEGATIVE in two.flags


@pytest.mark.parametrize("right,flags", [
    (10, [ia.TOO_EASY]), (9, [ia.TOO_EASY]), (8, []), (3, []), (2, [ia.TOO_HARD]), (0, [ia.TOO_HARD])])
def test_difficulty_thresholds_are_inclusive(right, flags):
    # right of 10 students got it: 0.9 is 'too easy' at the default 0.9, 0.2 is 'too hard' at the default 0.2
    sheets = [sheet(f"s{i}", {"q1": 1 if i < right else 0}) for i in range(10)]
    stat = stat_of(ia.analyze([q("q1")], sheets))
    assert [f for f in stat.flags if f != ia.NEGATIVE] == flags


def test_thresholds_are_parameters():
    sheets = [sheet(f"s{i}", {"q1": 1 if i < 6 else 0}) for i in range(10)]
    assert stat_of(ia.analyze([q("q1")], sheets, easy=0.6, hard=0.1)).flags[:1] == [ia.TOO_EASY]
    assert stat_of(ia.analyze([q("q1")], sheets, easy=0.99, hard=0.6)).flags[:1] == [ia.TOO_HARD]


def test_partial_points_count_as_a_share_and_are_clamped():
    sheets = [sheet("a", {"q1": "1.5"}), sheet("b", {"q1": "0.5"}), sheet("c", {"q1": "-1"}), sheet("d", {"q1": "9"})]
    stat = stat_of(ia.analyze([q("q1", points=2)], sheets))
    assert stat.difficulty == pytest.approx((0.75 + 0.25 + 0 + 1) / 4)


def test_one_student_has_a_difficulty_and_no_discrimination():
    result = ia.analyze([q("q1")], [sheet("only", {"q1": 1})])
    stat = result.stats[0]
    assert result.students == 1 and result.group_size == 0
    assert stat.difficulty == 1.0 and stat.discrimination is None
    assert result.mean_percent == 1.0


def test_an_empty_class_has_nothing_to_say_but_does_not_fail():
    result = ia.analyze([q("q1")], [])
    assert result.students == 0 and result.mean_percent is None
    assert result.stats[0].difficulty is None and result.stats[0].discrimination is None and result.stats[0].flags == []
    assert ia.analyze([], []).stats == []


def test_a_question_nobody_has_a_score_for_is_not_flagged():
    result = ia.analyze([q("q1"), q("q9")], [sheet(f"s{i}", {"q1": i % 2}) for i in range(10)])
    stat = stat_of(result, "q9")
    assert stat.scored == 0 and stat.difficulty is None and stat.discrimination is None and stat.flags == []


def test_a_missing_score_leaves_that_student_out_of_that_question_only():
    sheets = [sheet(f"s{i}", {"q1": 1, "q2": i} if i != 3 else {"q2": i}) for i in range(10)]
    result = ia.analyze([q("q1"), q("q2", points=100)], sheets)
    assert stat_of(result).scored == 9 and stat_of(result, "q2").scored == 10


def test_manual_questions_are_counted_and_not_analysed_nor_in_the_totals():
    questions = [q("q1"), q("q2", "long_text", points=50), q("q3")]
    sheets = [sheet(f"s{i}", {"q1": i % 2, "q2": 50 - i, "q3": i % 2}) for i in range(10)]
    result = ia.analyze(questions, sheets)
    assert [s.question.id for s in result.stats] == ["q1", "q3"] and result.manual_questions == 1
    assert [s.number for s in result.stats] == [1, 3]       # numbered as in the quiz
    assert result.mean_percent == pytest.approx(0.5)        # the essay is not in the average


def test_the_same_student_twice_is_one_student():
    result = ia.analyze([q("q1")], [sheet("a", {"q1": 0}), sheet("a", {"q1": 1})])
    assert result.students == 1 and result.stats[0].difficulty == 1.0


def test_the_input_order_does_not_change_the_result():
    sheets = spread(25, lambda i: i % 3 == 0)
    questions = [q("q1"), q("q2", points=100)]
    one = ia.analyze(questions, sheets)
    shuffled = list(sheets)
    random.Random(7).shuffle(shuffled)
    two = ia.analyze(questions, shuffled)
    assert [(s.difficulty, s.discrimination) for s in one.stats] == [(s.difficulty, s.discrimination) for s in two.stats]


# ---- distractors -------------------------------------------------------------------------------------------------


def answers_sheets(picks, scores):
    return [sheet(f"s{i}", {"q1": scores[i]}, {"q1": tuple(p)}) for i, p in enumerate(picks)]


def test_option_frequencies_blank_share_and_the_inferred_key():
    choice = q("q1", "single_choice", options="abcd")
    picks = [["a"]] * 5 + [["b"]] * 3 + [["c"]] + []
    sheets = answers_sheets(picks + [[]], [1] * 5 + [0] * 4 + [0])
    stat = ia.analyze([choice], sheets).stats[0]
    by = {o.id: o for o in stat.options}
    assert [by[x].picked for x in "abcd"] == [5, 3, 1, 0]
    assert by["a"].share == pytest.approx(0.5) and by["d"].share == 0
    assert [o.id for o in stat.options if o.is_key] == ["a"]   # only 'a' pickers all earned the points
    assert stat.blank_share == pytest.approx(0.1)


def test_no_key_is_guessed_for_a_multiple_choice_or_when_pickers_differ():
    multi = q("q1", "multiple_choice", points=2, options="abc")
    sheets = answers_sheets([["a", "b"], ["a"], ["a", "b"]], [2, 1, 2])
    stat = ia.analyze([multi], sheets).stats[0]
    assert {o.id: o.picked for o in stat.options} == {"a": 3, "b": 2, "c": 0}   # a pick of two counts for both
    assert not any(o.is_key for o in stat.options)
    single = q("q1", "single_choice", options="ab")
    stat = ia.analyze([single], answers_sheets([["a"], ["a"]], [1, 0])).stats[0]
    assert not any(o.is_key for o in stat.options)  # one 'a' picker was wrong: 'a' is not the key


def test_unknown_options_and_repeated_picks_are_ignored():
    single = q("q1", "single_choice", options="ab")
    stat = ia.analyze([single], answers_sheets([["a", "a"], ["zzz"]], [1, 0])).stats[0]
    assert {o.id: o.picked for o in stat.options} == {"a": 1, "b": 0} and stat.blank_share == pytest.approx(0.5)


def test_without_answers_there_are_no_options_and_nothing_fails():
    single = q("q1", "single_choice", options="ab")
    result = ia.analyze([single], [sheet(f"s{i}", {"q1": i % 2}) for i in range(10)])
    assert result.stats[0].options == [] and result.stats[0].blank_share is None and result.answers_known == 0
    mixed = [sheet("s0", {"q1": 1}, {"q1": ("a",)}), sheet("s1", {"q1": 0})]
    result = ia.analyze([single], mixed)
    assert result.answers_known == 1 and result.stats[0].options[0].share == 1.0  # shares of the answers that are known


def test_a_choice_question_without_options_in_the_config_has_no_distractors():
    stat = ia.analyze([q("q1", "single_choice")], answers_sheets([["a"]], [1])).stats[0]
    assert stat.options == []


# ---- a big class ---------------------------------------------------------------------------------------------------


def test_twenty_thousand_students_and_a_hundred_questions_are_quick():
    rng = random.Random(3)
    questions = [q(f"q{i}", "single_choice", options="abcd") for i in range(100)]
    sheets = []
    for s in range(ia.MAX_STUDENTS):
        ability = rng.random()
        scores = {f"q{i}": int(rng.random() < ability) for i in range(100)}
        sheets.append(ia.Sheet(f"s{s}", {k: D(v) for k, v in scores.items()},
                               {k: (rng.choice("abcd"),) for k in scores}))
    started = time.perf_counter()
    result = ia.analyze(questions, sheets)
    assert time.perf_counter() - started < 20
    assert result.students == 20000 and len(result.stats) == 100 and result.group_size == 5400
    assert all(s.discrimination > 0 for s in result.stats)  # an ability-driven class: every item discriminates
