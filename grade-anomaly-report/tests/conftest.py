import importlib

import pytest

from vumlo_plugins import clock
from vumlo_plugins.testing import FakeCore

NAME = "grade-anomaly-report"


@pytest.fixture(autouse=True)
def frozen_clock():
    clock.freeze("2026-03-02T12:00:00Z")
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
def fake(plugin) -> FakeCore:
    core = FakeCore()
    core.attach(plugin)
    mod_app = importlib.import_module(f"{NAME}.app")
    mod_app._queue.clear()
    return core


@pytest.fixture
def world(fake):
    """A course with a teacher and `enrol(n)` to add students; one assignment `work` due on 2026-02-01."""
    class World:
        pass
    w = World()
    w.fake = fake
    w.course = fake.add_course("Algebra")
    w.teacher = fake.add_user("Tara", "Teacher", role="teacher")
    fake.enroll(w.course, w.teacher, "teacher")
    w.work = fake.add_assignment(w.course, title="Homework 1", due_at="2026-02-01T00:00:00Z", max_points=100)

    def enrol(names):
        people = []
        for first, last in names:
            person = fake.add_user(first, last)
            fake.enroll(w.course, person)
            people.append(person)
        return people

    def grade(assignment, students, scores, *, published="2026-02-02T00:00:00Z"):
        for person, score in zip(students, scores):
            fake.publish_grade(assignment, person, score, published_at=published)

    w.enrol, w.grade = enrol, grade
    return w
