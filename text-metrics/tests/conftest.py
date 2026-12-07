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
def metrics():
    return importlib.import_module("text-metrics.metrics")


@pytest.fixture
def plugin():
    return importlib.import_module("text-metrics.app").app.state.plugin


@pytest.fixture
def fake(plugin) -> FakeCore:
    core = FakeCore()
    core.attach(plugin)
    plugin.config.invalidate()
    return core
