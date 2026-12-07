import importlib
from datetime import timedelta

import pytest

from vumlo_plugins import clock
from vumlo_plugins.testing import FakeCore

NAME = "ungraded-sla-alert"
NOW = "2026-03-02T08:00:00Z"  # a Monday


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setenv("VUMLO_TZ", "UTC")
    clock.freeze(NOW)
    yield clock
    clock.unfreeze()


@pytest.fixture
def mod():
    class Mods:
        app = importlib.import_module(f"{NAME}.app")
        sla = importlib.import_module(f"{NAME}.sla")
    return Mods


@pytest.fixture
def plugin(mod):
    return mod.app.plugin


@pytest.fixture
def fake(plugin) -> FakeCore:
    core = FakeCore()
    core.attach(plugin)
    return core


def days_ago(n: float) -> str:
    return clock.iso(clock.now() - timedelta(days=n))


@pytest.fixture
def world(fake):
    """A course with one teacher, `enrol(names)` for students, `work(title)` for an assignment and
    `submit(work, student, days)` for a submission that many days old."""
    class World:
        pass
    w = World()
    w.fake = fake
    w.course = fake.add_course("Algebra")
    w.teacher = fake.add_user("Тарас", "Teacher", role="teacher")
    fake.enroll(w.course, w.teacher, "teacher")

    def enrol(names):
        people = []
        for first, last in names:
            person = fake.add_user(first, last)
            fake.enroll(w.course, person)
            people.append(person)
        return people

    def work(title="Homework 1", course=None, **kw):
        return fake.add_assignment(course or w.course, title=title, **kw)

    def submit(assignment, student, days, **kw):
        return fake.add_submission(assignment, student, text="answer", submitted_at=days_ago(days), **kw)

    w.enrol, w.work, w.submit = enrol, work, submit
    return w
