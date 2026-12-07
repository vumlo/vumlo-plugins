"""The texts: names, the report and the digest, built from a `Course` without any core."""

import pytest


@pytest.fixture
def r(mod):
    return mod.reports


def risk(mod, n, level="high", reasons=("4 missing",), name=None):
    return mod.analysis.StudentRisk(f"id{n:04d}", name or f"Студент {n}", 4, 0, 0, None, None, level, list(reasons))


@pytest.mark.parametrize("name, surname, expected", [
    ("Олена", "Ковальчук", "Олена К."), ("олена", "ковальчук", "олена К."), ("Ann", "", "Ann"), ("", "Smith", "Smith"),
    ("", "", ""), ("  Іван  ", " мельник ", "Іван М."), ("Олена\x07\n", "Ков\x00альчук", "Олена К."),
    (None, None, ""), ("Zoë", "Émile", "Zoë É."),
])
def test_short_name(r, name, surname, expected):
    assert r.short_name({"name": name, "surname": surname}) == expected


def test_roster_names_tell_apart_equal_names_and_name_the_nameless(r):
    names = r.roster_names([
        {"user_id": "aaaa1111", "name": "Марія", "surname": "Петренко"},
        {"user_id": "bbbb2222", "name": "Марія", "surname": "Пилипенко"},
        {"user_id": "cccc3333", "name": "Іван", "surname": "Мельник"},
        {"user_id": "dddd4444", "name": "", "surname": ""},
        {"name": "No", "surname": "Id"},
    ])
    assert names == {"aaaa1111": "Марія П. [1111]", "bbbb2222": "Марія П. [2222]", "cccc3333": "Іван М.",
                     "dddd4444": "Student 4444"}


def test_the_digest_is_nothing_when_no_one_is_at_risk(mod, r):
    course = mod.analysis.Course([risk(mod, 1, "low", ())], 3, 3)
    assert r.digest(course, mod.analysis.Rules()) is None
    assert r.digest(mod.analysis.Course([], 0, 0), mod.analysis.Rules()) is None


def test_the_digest_caps_each_list_and_stays_under_the_mail_limit(mod, r):
    people = [risk(mod, i, "high") for i in range(400)] + [risk(mod, 1000 + i, "medium", ("2 late",)) for i in range(30)]
    subject, text = r.digest(mod.analysis.Course(people, 5, 5), mod.analysis.Rules())
    assert subject == "Weekly digest: 400 high and 30 medium risk students" and len(subject) <= 200
    assert "High risk (400)" in text and "- and 375 more, see the course page" in text
    assert "Medium risk (30)" in text and "- and 5 more, see the course page" in text
    assert text.count("\n- Студент") == 25 + 25 and len(text) < 20000


def test_the_digest_with_only_one_level(mod, r):
    _, text = r.digest(mod.analysis.Course([risk(mod, 1, "medium", ("3 late",))], 2, 2), mod.analysis.Rules())
    assert "Medium risk (1)" in text and "High risk (" not in text and "- Студент 1: 3 late" in text


def test_the_report_of_a_huge_class_keeps_to_the_limits(mod, r):
    people = [risk(mod, i, "high", ("4 missing; average 12%; falling 40 points",)) for i in range(2000)]
    report = r.course_report(mod.analysis.Course(people, 8, 8), mod.analysis.Rules())
    assert len(report.summary.encode()) <= 500
    assert len(report.data["display"]["table"]["rows"]) <= 200
    assert report.summary == "2000 at high risk out of 2000 students."


def test_a_cell_with_control_characters_is_cleaned_by_the_sdk(mod, r):
    person = risk(mod, 1, "high", ("4 missing",), name="A\x07B")
    report = r.course_report(mod.analysis.Course([person], 4, 0), mod.analysis.Rules())
    assert report.data["display"]["table"]["rows"][0][0] == "A B"
