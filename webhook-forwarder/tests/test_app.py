"""End-to-end tests for webhook-forwarder against FakeCore."""

import json

import httpx

from vumlo_plugins.signing import verify_event


async def _public_dns(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


async def test_forwards_signed_event_and_skips_when_url_unset(fake, plugin, app_module):
    received: list[httpx.Request] = []
    app_module.forwarder.resolver = _public_dns
    app_module.forwarder.transport = httpx.MockTransport(lambda req: received.append(req) or httpx.Response(200))

    # Without url configured, nothing is sent
    await fake.deliver(plugin, "submission.submitted", {"submission_id": "s1"}, event_id="e0")
    assert received == []

    secret_url = "https://hooks.example.com/vumlo-secret-path"
    signing_key = "whsec_very_secret_key"
    fake.set_setting("url", secret_url)
    fake.set_setting("signing_key", signing_key)
    await fake.deliver(plugin, "plugin.settings.changed", {"keys": ["url", "signing_key"]}, event_id="cfg1")
    # plugin.settings.changed is not in BUSINESS_EVENTS by default -> not forwarded
    assert received == []

    await fake.deliver(plugin, "submission.submitted", {"submission_id": "s2"}, event_id="e1")
    assert len(received) == 1
    req = received[0]
    payload = json.loads(req.content)
    assert payload["id"] == "e1"
    assert payload["type"] == "submission.submitted"
    assert payload["data"] == {"submission_id": "s2"}
    verify_event(signing_key, req.headers, req.content)


async def test_event_filter_controls_business_and_settings_events(fake, plugin, app_module):
    received: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        received.append(json.loads(req.content)["type"])
        return httpx.Response(200)

    app_module.forwarder.resolver = _public_dns
    app_module.forwarder.transport = httpx.MockTransport(handler)
    fake.set_setting("url", "https://hooks.example.com/in")
    fake.set_setting("events", ["grade.published", "plugin.settings.changed"])
    plugin.config.invalidate()

    await fake.deliver(plugin, "submission.submitted", {"submission_id": "s1"}, event_id="e1")
    await fake.deliver(plugin, "grade.published", {"grade_id": "g1"}, event_id="e2")
    await fake.deliver(plugin, "plugin.settings.changed", {"keys": ["events"]}, event_id="e3")
    assert received == ["grade.published", "plugin.settings.changed"]

    # Empty list pauses forwarding
    fake.set_setting("events", [])
    await fake.deliver(plugin, "plugin.settings.changed", {"keys": ["events"]}, event_id="e4")
    await fake.deliver(plugin, "grade.published", {"grade_id": "g2"}, event_id="e5")
    assert received == ["grade.published", "plugin.settings.changed"]


async def test_retryable_returns_502_and_allows_redelivery_while_drop_returns_202(fake, plugin, app_module, capsys):
    statuses = [503, 200, 400]
    delivered_ids: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        delivered_ids.append(json.loads(req.content)["id"])
        return httpx.Response(statuses.pop(0))

    app_module.forwarder.resolver = _public_dns
    app_module.forwarder.transport = httpx.MockTransport(handler)
    secret_url = "https://hooks.example.com/private-endpoint-token"
    signing_key = "whsec_super_secret_signing_key"
    fake.set_setting("url", secret_url)
    fake.set_setting("signing_key", signing_key)
    plugin.config.invalidate()

    # First attempt gets 503 -> plugin answers 502 and forgets event id so redelivery succeeds
    r1 = await fake.deliver(plugin, "submission.submitted", {"id": "1"}, event_id="e-retry")
    assert r1.status_code == 502
    r2 = await fake.deliver(plugin, "submission.submitted", {"id": "1"}, event_id="e-retry")
    assert r2.status_code == 202
    # Duplicate after 202 is ignored
    r3 = await fake.deliver(plugin, "submission.submitted", {"id": "1"}, event_id="e-retry")
    assert r3.status_code == 202

    # 400 is non-retryable -> 202 (dropped)
    r4 = await fake.deliver(plugin, "submission.submitted", {"id": "2"}, event_id="e-drop")
    assert r4.status_code == 202
    assert delivered_ids == ["e-retry", "e-retry", "e-drop"]

    # Blocked private IP -> logged and answered 202 without leaking URL or signing key
    fake.set_setting("url", "https://127.0.0.1/internal-secret")
    plugin.config.invalidate()
    r5 = await fake.deliver(plugin, "submission.submitted", {"id": "3"}, event_id="e-blocked")
    assert r5.status_code == 202

    logs = capsys.readouterr().out
    assert secret_url not in logs
    assert signing_key not in logs
    assert "internal-secret" not in logs
