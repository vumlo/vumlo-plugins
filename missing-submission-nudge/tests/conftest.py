import importlib

import pytest

from vumlo_plugins import clock
from vumlo_plugins.testing import FakeCore


@pytest.fixture(autouse=True)
def frozen_clock():
    clock.freeze("2026-03-02T12:00:00Z")
    yield clock
    clock.unfreeze()


@pytest.fixture
def nudge():
    return importlib.import_module("missing-submission-nudge.nudge")


@pytest.fixture
def module():
    return importlib.import_module("missing-submission-nudge.app")


@pytest.fixture
def plugin(module):
    return module.app.state.plugin


@pytest.fixture
def fake(plugin) -> FakeCore:
    core = FakeCore()
    core.attach(plugin)
    plugin.config.invalidate()
    return core
