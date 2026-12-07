import importlib

import pytest

from vumlo_plugins import clock
from vumlo_plugins.testing import FakeCore

NAME = "at-risk-students"


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.delenv("VUMLO_TZ", raising=False)  # the digest week is read in UTC unless a test says otherwise
    clock.freeze("2026-03-02T12:00:00Z")  # a Monday
    yield clock
    clock.unfreeze()


@pytest.fixture
def mod():
    """The modules of the plugin (the folder name has dashes, so by string)."""
    class Mods:
        app = importlib.import_module(f"{NAME}.app")
        analysis = importlib.import_module(f"{NAME}.analysis")
        reports = importlib.import_module(f"{NAME}.reports")
    return Mods


@pytest.fixture
def plugin(mod):
    return mod.app.plugin


@pytest.fixture
def fake(plugin, mod) -> FakeCore:
    core = FakeCore()
    core.attach(plugin)
    mod.app._running.clear()
    return core


@pytest.fixture
def world(fake):
    """A course with a teacher; `enrol(names)` adds students, `work(n)` adds n assignments due in February (past due
    at the frozen clock), `hand_in` and `grade` fill them."""
    class World:
        pass
    w = World()
    w.fake = fake
    w.course = fake.add_course("Algebra")
    w.teacher = fake.add_user("Tara", "Teacher", role="teacher")
    fake.enroll(w.course, w.teacher, "teacher")

    def enrol(names):
        people = []
        for first, last in names:
            person = fake.add_user(first, last)
            fake.enroll(w.course, person)
            people.append(person)
        return people

    def work(n, *, due="2026-02-%02dT23:59:00Z", max_points=100, title="Homework"):
        return [fake.add_assignment(w.course, title=f"{title} {i + 1}", max_points=max_points,
                                    due_at=None if due is None else due % (i + 1)) for i in range(n)]

    def hand_in(assignment, student, *, late=False, day=1, attempt=1):
        return fake.add_submission(assignment, student, text="x", attempt=attempt, is_late=late,
                                   submitted_at=f"2026-02-{day:02d}T10:00:00Z")

    def grade(assignment, student, score):
        return fake.publish_grade(assignment, student, score, published_at="2026-02-20T00:00:00Z")

    w.enrol, w.work, w.hand_in, w.grade = enrol, work, hand_in, grade
    return w
