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
def logic():
    return importlib.import_module("webhook-forwarder.logic")


@pytest.fixture
def delivery():
    return importlib.import_module("webhook-forwarder.delivery")


@pytest.fixture
def app_module():
    mod = importlib.import_module("webhook-forwarder.app")
    prev_transport, prev_resolver = mod.forwarder.transport, mod.forwarder.resolver
    yield mod
    mod.forwarder.transport = prev_transport
    mod.forwarder.resolver = prev_resolver


@pytest.fixture
def plugin(app_module):
    return app_module.app.state.plugin


@pytest.fixture
def fake(plugin) -> FakeCore:
    core = FakeCore()
    core.attach(plugin)
    plugin.config.invalidate()
    return core
