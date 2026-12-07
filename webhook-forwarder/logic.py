"""webhook-forwarder, the pure part: what is configured, which target is allowed, what is sent, what an answer means.
No network and no clock here (the caller passes the time); `delivery.py` does the I/O."""

from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass
from urllib.parse import urlsplit

from vumlo_plugins.manifest import check_setting_value
from vumlo_plugins.signing import sign

# The events a plugin may subscribe to, minus `plugin.settings.changed`, which is about the forwarder itself and is
# forwarded only when an administrator asks for it in `events`.
BUSINESS_EVENTS = (
    "submission.submitted", "grade.published", "assignment.created", "assignment.updated",
    "assignment.deadline_changed", "enrollment.changed", "attempt.autograded", "announcement.published",
    "activity.completed", "course.completed", "final_grade.published",
)
ALL_EVENTS = (*BUSINESS_EVENTS, "plugin.settings.changed")
MAX_PORT = 65535


class Blocked(Exception):
    """The target is not allowed or not usable. `reason` is a fixed phrase: it never holds the URL."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Config:
    url: str | None
    signing_key: str | None
    events: frozenset[str]
    allow_private: bool


def read_config(values: dict, specs: dict) -> Config:
    """The settings as the forwarder uses them. A value that does not meet its spec counts as unset (the core
    already refuses such values; this is the second lock), and the event filter keeps only names it knows."""
    def valid(name: str):
        value = values.get(name)
        return value if name in values and check_setting_value(specs[name], value) is None else None

    events = valid("events")
    chosen = BUSINESS_EVENTS if events is None else tuple(e for e in events if e in ALL_EVENTS)
    return Config(url=valid("url") or None, signing_key=valid("signing_key") or None, events=frozenset(chosen),
                  allow_private=valid("allow_private") is True)


@dataclass(frozen=True)
class Target:
    host: str  # ASCII (IDNA) host name or a literal address, no brackets
    port: int
    path: str  # path and query, always starting with "/"
    literal: str | None  # the address when `host` is one

    @property
    def host_header(self) -> str:
        shown = f"[{self.host}]" if ":" in self.host else self.host
        return shown if self.port == 443 else f"{shown}:{self.port}"


def parse_target(url: str) -> Target:
    """https only, no credentials in the URL, a host. Raises `Blocked`."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise Blocked("the URL is not valid") from None
    if parts.scheme.lower() != "https":
        raise Blocked("only https is allowed")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise Blocked("credentials in the URL are not allowed")
    if not host:
        raise Blocked("the URL has no host")
    if any(c.isspace() or ord(c) < 0x20 or c in "\\" for c in url):
        raise Blocked("the URL is not valid")
    literal = None
    try:
        literal = str(ipaddress.ip_address(host))
        host = literal
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise Blocked("the host name is not valid") from None
    if port is not None and not 0 < port <= MAX_PORT:
        raise Blocked("the port is not valid")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return Target(host.lower(), port or 443, path, literal)


def _embedded(ip):
    """The IPv4 address hidden in an IPv6 one (mapped, 6to4, NAT64), else the address itself."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip.sixtofour:
            return ip.sixtofour
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def is_public(address: str) -> bool:
    ip = _embedded(ipaddress.ip_address(address))
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local
                                 or ip.is_unspecified)


def vet_addresses(addresses: list[str], allow_private: bool) -> list[str]:
    """The addresses the forwarder may connect to. One bad answer among the good ones blocks the target: a name that
    also points inside is exactly what the guard is for."""
    unique = list(dict.fromkeys(addresses))
    if not unique:
        raise Blocked("the host name does not resolve")
    if not allow_private and not all(is_public(a) for a in unique):
        raise Blocked("the target is a private, local or reserved address")
    return unique


def build_body(event_id: str, event_type: str, occurred_at: str | None, data: dict) -> bytes:
    """The event as the core sent it to the forwarder: `{id, type, occurred_at, data}`, ids only, compact UTF-8."""
    return json.dumps({"id": event_id, "type": event_type, "occurred_at": occurred_at, "data": data},
                      separators=(",", ":"), ensure_ascii=False).encode()


def request_headers(event_id: str, event_type: str, body: bytes, timestamp: int, signing_key: str | None) -> dict:
    """The signature is the core's own scheme (`sha256=` + HMAC-SHA256 of `timestamp "." body`), so a receiver that
    already checks events from the core checks these. Without a key the request carries no signature."""
    headers = {"Content-Type": "application/json", "User-Agent": "vumlo-webhook-forwarder/1",
               "X-Vumlo-Event": event_type, "X-Vumlo-Delivery": event_id, "X-Vumlo-Timestamp": str(timestamp)}
    if signing_key:
        headers["X-Vumlo-Signature"] = sign(signing_key, timestamp, body)
    return headers


def classify(status: int) -> str:
    """`ok`, `retry` (the core should deliver again: 5xx, 429, 408) or `drop` (the receiver said no, or sent us
    elsewhere: sending the same thing again changes nothing)."""
    if 200 <= status < 300:
        return "ok"
    if status >= 500 or status in (408, 429):
        return "retry"
    return "drop"
