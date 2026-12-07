"""Fixtures and builders for the quiz-item-analysis tests: a frozen clock, a FakeCore the plugin is attached to,
and quizzes with attempts whose submissions carry the picked options (FakeCore's `add_attempt` has no submission)."""

import importlib
from datetime import timedelta

import pytest

from vumlo_plugins import clock
from vumlo_plugins.testing import FakeCore

app_module = importlib.import_module("quiz-item-analysis.app")
analysis = importlib.import_module("quiz-item-analysis.analysis")
plugin = app_module.plugin


def doc(text):
    return {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


def quiz_config():
    """q1 single choice (a..d, 1 pt), q2 multiple choice (2 pts, partial), q3 number (1 pt), q4 essay (5 pts, by hand)."""
    options = [{"id": o, "content": doc(o)} for o in "abcd"]
    return {"v": 1, "shuffle_questions": False, "show_correct": False, "questions": [
        {"id": "q1", "type": "single_choice", "points": "1", "prompt": doc("Яка столиця України?"), "options": options},
        {"id": "q2", "type": "multiple_choice", "points": "2", "prompt": doc("Pick the primes"), "options": options},
        {"id": "q3", "type": "number", "points": "1", "prompt": doc("2 + 2")},
        {"id": "q4", "type": "long_text", "points": "5", "prompt": doc("Explain")},
    ]}


@pytest.fixture(autouse=True)
def frozen_clock():
    clock.freeze("2026-03-02T12:00:00Z")
    yield clock
    clock.unfreeze()


class World:
    def __init__(self, fake: FakeCore):
        self.fake = fake
        self.course = fake.add_course("Алгебра")
        self.teacher = fake.add_user("Тарас", "Вчитель", role="teacher")
        fake.enroll(self.course, self.teacher, "teacher")
        self.work = self.new_quiz()
        self.students = []

    def new_quiz(self, config=None, course=None):
        work = self.fake.add_assignment(course or self.course, kind="quiz", title="Quiz", max_points="9")
        self.fake.add_quiz(work, config or quiz_config())
        return work

    def attempt(self, scores, answers=None, *, work=None, student=None, attempt=1, minutes=0):
        """One submitted attempt: scores per question and the submission with the picked options (same id)."""
        fake = self.fake
        work = work or self.work
        if student is None:
            student = fake.add_user(f"Студент{len(self.students)}", "Тестовий")
            fake.enroll(self.course, student)
            self.students.append(student)
        submitted = clock.iso(clock.now().replace(microsecond=0) + timedelta(minutes=minutes))
        row = fake.add_attempt(work, student, scores, attempt=attempt, submitted_at=submitted)
        fake.submissions[row["id"]] = {
            "id": row["id"], "course_id": work["course_id"], "assignment_id": work["id"], "student_id": student["id"],
            "attempt": attempt, "content": {"answers": answers or {}}, "submitted_at": row["submitted_at"],
            "is_late": False}
        return row

    def class_of(self, n, *, work=None):
        """n students; the better a student, the more they get right. q1 'a' is the key, q2 'b','c' are the keys,
        q3 is the number 4. Student i (0 = weakest) knows q1 when i >= n/3, q2 fully when i >= n/2, q3 when i >= n/4."""
        rows = []
        for i in range(n):
            q1 = i >= n / 3
            q2 = 2 if i >= n / 2 else (1 if i >= n / 3 else 0)
            q3 = i >= n / 4
            answers = {"q1": ["a"] if q1 else ["d" if i % 2 else "b"],
                       "q2": ["b", "c"] if q2 == 2 else (["b"] if q2 == 1 else ["a"]), "q3": "4" if q3 else "5"}
            rows.append(self.attempt({"q1": int(q1), "q2": q2, "q3": int(q3)}, answers, work=work, minutes=i))
        return rows

    def report(self, work=None):
        return self.fake.report("assignment", work or self.work, "item-analysis")

    def event(self, work=None):
        work = work or self.work
        return {"assignment_id": work["id"], "course_id": work["course_id"], "student_id": self.fake.admin["id"],
                "submission_id": self.fake.admin["id"]}


@pytest.fixture
def fake():
    return FakeCore()


@pytest.fixture
def world(fake):
    fake.attach(plugin)
    return World(fake)
