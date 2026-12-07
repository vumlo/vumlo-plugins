# webhook-forwarder

Forwards Vumlo events to an external HTTPS webhook endpoint with SSRF protection and optional HMAC-SHA256 signing.

The plugin writes no reports and sends no emails: forwarding is the output.

## Trigger

- Subscribes synchronously (`sync=True`) to all 12 protocol events:
  `submission.submitted`, `grade.published`, `assignment.created`, `assignment.updated`, `assignment.deadline_changed`,
  `enrollment.changed`, `attempt.autograded`, `announcement.published`, `activity.completed`, `course.completed`,
  `final_grade.published`, and `plugin.settings.changed`.
- Because handlers are synchronous, transient delivery failures answer `502` and the SDK forgets the event id so the
  core retries with its outbox backoff.

## Payload and headers

Body (compact UTF-8 JSON):

```json
{"id":"...","type":"submission.submitted","occurred_at":"2026-03-02T12:00:00Z","data":{...}}
```

Headers:

- `Content-Type: application/json`
- `User-Agent: vumlo-webhook-forwarder/1`
- `X-Vumlo-Event`: event type
- `X-Vumlo-Delivery`: event id
- `X-Vumlo-Timestamp`: Unix timestamp in seconds
- `X-Vumlo-Signature`: `sha256=<hex>` over `timestamp "." body` using `signing_key` (omitted when `signing_key` is unset)

## Scopes

`settings:read` (reads institution settings `url`, `signing_key`, `events`, `allow_private`).

## Settings

All institution-scoped.

| setting | default | meaning |
|---|---|---|
| `url` | unset (secret) | HTTPS target URL. When unset, events are skipped |
| `signing_key` | unset (secret) | Optional HMAC-SHA256 key for `X-Vumlo-Signature` |
| `events` | unset (all 11 business events) | List of event names to forward; `[]` pauses forwarding; include `plugin.settings.changed` explicitly to forward it |
| `allow_private` | `false` | Allow private, loopback, link-local, or reserved destination IPs |

## Security and SSRF guard

- Only `https://` URLs without embedded credentials (`user:pass@`) are accepted.
- Hostnames are resolved before connecting and every returned IP (including IPv4-mapped, 6to4, and NAT64 IPv6) must be
  public unless `allow_private` is `true`.
- Requests connect directly to the vetted IP with `Host` and TLS SNI set to the original hostname, redirects are disabled
  (`follow_redirects=False`), and environment proxies are ignored (`trust_env=False`).
- `url` and `signing_key` are secret settings: the SDK masks them in logs and error messages never include them.

## Failure behaviour

- `2xx`: logged as `forwarded` and acknowledged (`202`).
- `5xx`, `408`, `429`, connection failures, or timeouts (`> 3.5s`): logged as `delivery retryable` and answered `502` so
  the core retries.
- `3xx` redirects, other `4xx`, or `Blocked` targets (invalid URL, non-HTTPS, private IP, unresolvable host): logged
  with a fixed reason/status and acknowledged (`202`) so the core stops retrying.

## Privacy

Events carry IDs and timestamps only; `url` and `signing_key` are never written to logs or state.
