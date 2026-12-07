"""webhook-forwarder: forwards Vumlo events to an administrator-configured HTTPS webhook.

Every subscription uses `sync=True` so transient receiver failures (`5xx`, `408`, `429`, timeouts, network errors)
answer `502` and let the core redeliver with backoff. Blocked targets (`Blocked`) and non-retryable receiver answers
(`3xx`, other `4xx`) are logged without the secret URL/key and accepted (`202`) so the core stops retrying.
"""

from __future__ import annotations

from vumlo_plugins import Event, Plugin, clock, setting

from .delivery import Forwarder, Retryable
from .logic import ALL_EVENTS, Blocked, read_config

plugin = Plugin(
    "webhook-forwarder",
    "1.0.0",
    scopes=["settings:read"],
    settings={
        "url": setting(
            "string",
            secret=True,
            description="HTTPS URL to POST events to. Leave unset to disable forwarding.",
        ),
        "signing_key": setting(
            "string",
            secret=True,
            description="Optional HMAC-SHA256 secret used for X-Vumlo-Signature.",
        ),
        "events": setting(
            "array",
            items="string",
            description="Event types to forward. Unset forwards all business events; an empty list pauses forwarding.",
        ),
        "allow_private": setting(
            "boolean",
            default=False,
            description="Allow private, loopback or local receiver addresses (off by default to prevent SSRF).",
        ),
    },
)

forwarder = Forwarder()


async def handle_event(event: Event) -> None:
    config = read_config(await plugin.config.get(), plugin.setting_specs)
    if event.type not in config.events:
        return
    if not config.url:
        plugin.log.warning("webhook url not configured", event_type=event.type, event_id=event.id)
        return
    occurred_at = clock.iso(event.occurred_at) if event.occurred_at is not None else None
    try:
        result = await forwarder.send(
            config,
            event_id=event.id,
            event_type=event.type,
            occurred_at=occurred_at,
            data=event.data,
            timestamp=clock.timestamp(),
        )
    except Blocked as error:
        plugin.log.warning("target blocked", event_type=event.type, event_id=event.id, reason=error.reason)
        return
    except Retryable as error:
        plugin.log.warning("delivery retryable", event_type=event.type, event_id=event.id, status=error.status)
        raise
    if result.outcome == "ok":
        plugin.log.info("forwarded", event_type=event.type, event_id=event.id, status=result.status)
    else:
        plugin.log.warning("delivery dropped", event_type=event.type, event_id=event.id, status=result.status)


for _event_type in ALL_EVENTS:
    plugin.on(_event_type, sync=True)(handle_event)


app = plugin.app  # uvicorn webhook-forwarder.app:app
