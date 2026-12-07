"""Unit tests for webhook-forwarder's pure config, URL/IP vetting, signing, and status classification."""

import json

import pytest

from vumlo_plugins.signing import verify_event


def test_read_config_defaults_and_validation(logic, plugin):
    specs = plugin.setting_specs
    cfg = logic.read_config({}, specs)
    assert cfg.url is None
    assert cfg.signing_key is None
    assert cfg.events == frozenset(logic.BUSINESS_EVENTS)
    assert cfg.allow_private is False

    # Empty url/signing_key or invalid types fall back safely; events=[] disables forwarding
    cfg2 = logic.read_config({"url": "", "signing_key": "k", "events": [], "allow_private": "yes"}, specs)
    assert cfg2.url is None
    assert cfg2.signing_key == "k"
    assert cfg2.events == frozenset()
    assert cfg2.allow_private is False

    # Unknown events are filtered; plugin.settings.changed is forwarded only if asked
    cfg3 = logic.read_config({"events": ["submission.submitted", "bogus.event", "plugin.settings.changed"]}, specs)
    assert cfg3.events == frozenset({"submission.submitted", "plugin.settings.changed"})


def test_parse_target_valid_and_blocked(logic):
    t = logic.parse_target("HTTPS://Hooks.Example.com:8443/v1/in?a=1")
    assert t.host == "hooks.example.com"
    assert t.port == 8443
    assert t.path == "/v1/in?a=1"
    assert t.literal is None
    assert t.host_header == "hooks.example.com:8443"

    t_default = logic.parse_target("https://hooks.example.com")
    assert t_default.port == 443
    assert t_default.path == "/"
    assert t_default.host_header == "hooks.example.com"

    t_v6 = logic.parse_target("https://[2001:4860:4860::8888]:8443/hook")
    assert t_v6.literal == "2001:4860:4860::8888"
    assert t_v6.host_header == "[2001:4860:4860::8888]:8443"

    for bad in (
        "http://hooks.example.com/hook",
        "https://user:pass@hooks.example.com/hook",
        "https://hooks.example.com/a\\b",
        "https://hooks.example.com/a b",
        "https:///hook",
        "https://hooks.example.com:99999/hook",
    ):
        with pytest.raises(logic.Blocked) as exc:
            logic.parse_target(bad)
        assert bad not in exc.value.reason


def test_is_public_and_vet_addresses(logic):
    assert logic.is_public("93.184.216.34")
    assert logic.is_public("2001:4860:4860::8888")
    for private_ip in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "2002:0a00:0001::1",
        "64:ff9b::192.168.1.1",
    ):
        assert not logic.is_public(private_ip), private_ip

    with pytest.raises(logic.Blocked, match="does not resolve"):
        logic.vet_addresses([], allow_private=False)
    # Mixed good + private address must still be blocked
    with pytest.raises(logic.Blocked, match="private"):
        logic.vet_addresses(["93.184.216.34", "10.0.0.5"], allow_private=False)
    assert logic.vet_addresses(["10.0.0.5", "10.0.0.5"], allow_private=True) == ["10.0.0.5"]


def test_build_body_request_headers_and_classify(logic):
    body = logic.build_body("e1", "submission.submitted", "2026-03-02T12:00:00Z", {"submission_id": "s1"})
    assert json.loads(body) == {
        "id": "e1", "type": "submission.submitted", "occurred_at": "2026-03-02T12:00:00Z",
        "data": {"submission_id": "s1"},
    }
    assert b" " not in body

    unsigned = logic.request_headers("e1", "submission.submitted", body, 1772452800, None)
    assert "X-Vumlo-Signature" not in unsigned
    assert unsigned["X-Vumlo-Event"] == "submission.submitted"
    assert unsigned["X-Vumlo-Delivery"] == "e1"

    signed = logic.request_headers("e1", "submission.submitted", body, 1772452800, "secret-key")
    verify_event("secret-key", signed, body)

    assert logic.classify(200) == "ok"
    assert logic.classify(204) == "ok"
    assert logic.classify(302) == "drop"
    assert logic.classify(400) == "drop"
    assert logic.classify(404) == "drop"
    assert logic.classify(408) == "retry"
    assert logic.classify(429) == "retry"
    assert logic.classify(500) == "retry"
    assert logic.classify(503) == "retry"
