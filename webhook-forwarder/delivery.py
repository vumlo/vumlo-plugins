"""HTTP delivery with DNS vetting and IP pinning for webhook-forwarder.

Resolving and vetting DNS *before* opening a connection, then connecting directly to the vetted IP with `Host` and TLS
SNI set to the hostname, prevents DNS-rebinding SSRF and proxy-env leaks. Neither `url` nor `signing_key` ever appears
in exception messages.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .logic import (
    Blocked,
    Config,
    build_body,
    classify,
    parse_target,
    request_headers,
    vet_addresses,
)

DEFAULT_TIMEOUT = 3.5  # fits inside the SDK's 4.0 s sync event budget (core waits 5 s)
Resolver = Callable[[str, int], Awaitable[list[str]]]


class Retryable(Exception):
    """Temporary failure (5xx, 408, 429, network error or timeout): the SDK answers 502 so the core redelivers."""

    def __init__(self, reason: str, status: int | None = None):
        super().__init__(reason)
        self.status = status


@dataclass(frozen=True)
class DeliveryResult:
    outcome: str  # "ok" or "drop"
    status: int


async def default_resolve(host: str, port: int) -> list[str]:
    """Resolve `host` to unique IP strings via the running loop; returns `[]` on DNS failure."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    seen: list[str] = []
    for family, _, _, _, sockaddr in infos:
        if family in (socket.AF_INET, socket.AF_INET6) and sockaddr:
            addr = sockaddr[0].split("%", 1)[0]
            if addr not in seen:
                seen.append(addr)
    return seen


class Forwarder:
    """Delivers signed event payloads to the configured HTTPS webhook endpoint."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self.transport = transport
        self.resolver = resolver
        self.timeout = timeout

    async def send(
        self,
        config: Config,
        *,
        event_id: str,
        event_type: str,
        occurred_at: str | None,
        data: dict[str, Any],
        timestamp: int,
    ) -> DeliveryResult:
        if not config.url:
            raise Blocked("no target URL configured")
        target = parse_target(config.url)
        resolve = self.resolver or default_resolve
        raw_addresses = [target.literal] if target.literal is not None else await resolve(target.host, target.port)
        addresses = vet_addresses(raw_addresses, config.allow_private)
        body = build_body(event_id, event_type, occurred_at, data)
        headers = {
            **request_headers(event_id, event_type, body, timestamp, config.signing_key),
            "Host": target.host_header,
        }
        extensions: dict[str, Any] = {"sni_hostname": target.host} if target.literal is None else {}

        async with httpx.AsyncClient(
            transport=self.transport,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(self.timeout),
        ) as http:
            response: httpx.Response | None = None
            for addr in addresses:
                ip_host = f"[{addr}]" if ":" in addr else addr
                pinned_url = f"https://{ip_host}:{target.port}{target.path}"
                try:
                    response = await http.post(pinned_url, content=body, headers=headers, extensions=extensions)
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    continue
                except httpx.HTTPError:
                    # Request may already have reached the receiver: do not try another IP for the same delivery.
                    raise Retryable("request failed") from None

        if response is None:
            raise Retryable("connection failed")

        outcome = classify(response.status_code)
        if outcome == "retry":
            raise Retryable(f"HTTP {response.status_code}", status=response.status_code)
        return DeliveryResult(outcome, response.status_code)
