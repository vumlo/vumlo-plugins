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
def notify():
    return importlib.import_module("new-submission-notify.notify")


@pytest.fixture
def app_module():
    return importlib.import_module("new-submission-notify.app")


@pytest.fixture
def plugin(app_module):
    return app_module.app.state.plugin


@pytest.fixture
def fake(plugin) -> FakeCore:
    core = FakeCore()
    core.attach(plugin)  # a fresh in-memory state per test
    plugin.config.invalidate()
    return core
