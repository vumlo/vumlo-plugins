"""Tests for webhook-forwarder's HTTP delivery, IP pinning, SNI, redirects, and retry handling."""

import httpx
import pytest

from vumlo_plugins.signing import verify_event


async def test_send_pins_ip_sets_host_and_sni_and_signs(logic, delivery):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    async def resolve(host: str, port: int) -> list[str]:
        assert host == "hooks.example.com" and port == 8443
        return ["93.184.216.34"]

    fwd = delivery.Forwarder(transport=httpx.MockTransport(handler), resolver=resolve)
    cfg = logic.Config("https://hooks.example.com:8443/hook?v=1", "my-secret-key", frozenset(logic.BUSINESS_EVENTS), False)
    res = await fwd.send(cfg, event_id="e1", event_type="submission.submitted",
                         occurred_at="2026-03-02T12:00:00Z", data={"id": "1"}, timestamp=1772452800)
    assert res == delivery.DeliveryResult("ok", 204)
    assert len(seen) == 1
    req = seen[0]
    assert str(req.url) == "https://93.184.216.34:8443/hook?v=1"
    assert req.headers["host"] == "hooks.example.com:8443"
    assert req.extensions["sni_hostname"] == "hooks.example.com"
    verify_event("my-secret-key", req.headers, req.content)


async def test_send_literal_ipv6_skips_dns_and_brackets_url(logic, delivery):
    seen: list[httpx.Request] = []

    async def fail_if_called(host: str, port: int) -> list[str]:
        raise AssertionError("resolver must not be called for IP literals")

    fwd = delivery.Forwarder(
        transport=httpx.MockTransport(lambda req: seen.append(req) or httpx.Response(200)),
        resolver=fail_if_called,
    )
    cfg = logic.Config("https://[2001:4860:4860::8888]/in", None, frozenset(logic.BUSINESS_EVENTS), False)
    res = await fwd.send(cfg, event_id="e1", event_type="grade.published",
                         occurred_at=None, data={}, timestamp=1772452800)
    assert res.outcome == "ok"
    assert str(seen[0].url) == "https://[2001:4860:4860::8888]/in"
    assert seen[0].url.host == "2001:4860:4860::8888"
    assert seen[0].headers["host"] == "[2001:4860:4860::8888]"
    assert "sni_hostname" not in seen[0].extensions


async def test_send_blocks_private_ip_and_empty_dns_before_http(logic, delivery):
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    async def private_dns(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    fwd = delivery.Forwarder(transport=httpx.MockTransport(handler), resolver=private_dns)
    cfg = logic.Config("https://secret-internal.example/hook", None, frozenset(logic.BUSINESS_EVENTS), False)
    with pytest.raises(logic.Blocked) as exc:
        await fwd.send(cfg, event_id="e1", event_type="grade.published", occurred_at=None, data={}, timestamp=1772452800)
    assert "secret-internal.example" not in str(exc.value)
    assert not called

    fwd_empty = delivery.Forwarder(transport=httpx.MockTransport(handler), resolver=lambda h, p: _empty())
    with pytest.raises(logic.Blocked, match="does not resolve"):
        await fwd_empty.send(cfg, event_id="e1", event_type="grade.published", occurred_at=None, data={}, timestamp=1772452800)
    assert not called


async def _empty():
    return []


async def test_send_does_not_follow_redirects_and_drops_4xx(logic, delivery):
    calls = 0

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(302, headers={"Location": "https://127.0.0.1/steal"})

    async def public_dns(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    fwd = delivery.Forwarder(transport=httpx.MockTransport(redirect_handler), resolver=public_dns)
    cfg = logic.Config("https://hooks.example.com/hook", None, frozenset(logic.BUSINESS_EVENTS), False)
    res = await fwd.send(cfg, event_id="e1", event_type="grade.published", occurred_at=None, data={}, timestamp=1772452800)
    assert res == delivery.DeliveryResult("drop", 302)
    assert calls == 1


async def test_send_retries_and_falls_back_only_on_connect_errors(logic, delivery):
    attempts: list[str] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.host)
        if request.url.host == "93.184.216.34":
            raise httpx.ConnectError("refused")
        return httpx.Response(202)

    async def two_ips(host: str, port: int) -> list[str]:
        return ["93.184.216.34", "93.184.216.35"]

    fwd = delivery.Forwarder(transport=httpx.MockTransport(fallback_handler), resolver=two_ips)
    cfg = logic.Config("https://hooks.example.com/hook", None, frozenset(logic.BUSINESS_EVENTS), False)
    res = await fwd.send(cfg, event_id="e1", event_type="grade.published", occurred_at=None, data={}, timestamp=1772452800)
    assert res == delivery.DeliveryResult("ok", 202)
    assert attempts == ["93.184.216.34", "93.184.216.35"]

    # ReadTimeout happens after connect: must raise Retryable without trying the second IP
    timeout_attempts: list[str] = []

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        timeout_attempts.append(request.url.host)
        raise httpx.ReadTimeout("slow")

    fwd_to = delivery.Forwarder(transport=httpx.MockTransport(timeout_handler), resolver=two_ips)
    with pytest.raises(delivery.Retryable):
        await fwd_to.send(cfg, event_id="e1", event_type="grade.published", occurred_at=None, data={}, timestamp=1772452800)
    assert timeout_attempts == ["93.184.216.34"]

    # 500 / 429 raise Retryable
    for code in (408, 429, 502):
        fwd_err = delivery.Forwarder(
            transport=httpx.MockTransport(lambda req, c=code: httpx.Response(c)),
            resolver=two_ips,
        )
        with pytest.raises(delivery.Retryable) as exc:
            await fwd_err.send(cfg, event_id="e1", event_type="grade.published", occurred_at=None, data={}, timestamp=1772452800)
        assert exc.value.status == code
