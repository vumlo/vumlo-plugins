# deadline-change-alert

Tells the students when a deadline moves. When a teacher sets, moves or removes the deadline of a published
assignment, every student of the course gets one email with the old and the new deadline, written in the course's
timezone, and a link to the assignment.

Nobody else is mailed (not teachers, not other courses) and the plugin writes no report: the mail is the output.

## Trigger

- `assignment.deadline_changed` (a change of the deadline of a published assignment; a draft emits nothing).
- A sweep every 5 minutes and once at start (`POST /jobs/sync` runs it on demand, administrators only).

The event carries only the ids, never the old deadline. So the plugin remembers each assignment's deadline in its own
small SQLite file (`$VUMLO_PLUGIN_DATA`, default `./data`) and compares. Whoever sees the change first, the event or the
sweep, queues the notice; the other finds nothing new. The sweep also catches a change whose event was lost.

## What the mail says

```
Subject: Deadline changed: Essay 1

The deadline for "Essay 1" has changed.

Was: Friday, 6 March 2026, 23:59 (Europe/Kyiv, UTC+02:00)
Now: Monday, 9 March 2026, 23:59 (Europe/Kyiv, UTC+02:00)
```

- A deadline that was set says `A deadline was set` and `New deadline: ...`; one that was removed says so and
  `Now: no deadline`.
- If the plugin never saw the assignment before the change (just installed, or the first sweep has not run), the mail
  gives only the new deadline.
- The UTC offset printed is the one in force at that moment, so a deadline after a clock change reads right, and the two
  03:30 of the night the clocks go back are told apart.
- The link is built by the core from the path `/course/item?id=<course>&item=<assignment>`.
- Mail kind `deadline_changed`: a student can opt out of exactly this kind, from the link in the footer the core adds.

## Scopes

`assignments:read` (the assignment and the sweep), `mail:send` (the mail), `settings:read` (timezone and language).
No roster scope: the core resolves "the course's students" itself and the plugin never sees an address.

## Settings

All per course; a course value overrides the institution one.

| setting | default | meaning |
|---|---|---|
| `enabled` | true | switch the alert off for a course. A change made while it is off is never sent afterwards |
| `timezone` | `UTC` | IANA name, e.g. `Europe/Kyiv`. An unknown or unusable name means UTC |
| `language` | `en` | `en`, `uk`, or `both` (English first, Ukrainian below a line) |

## Limits

- A change smaller than a minute (seconds only) updates the memory but sends no mail: it would read the same.
- Several changes before the mail left (the core was down) are sent as one mail, from the first old deadline to the
  last new one; if the deadline came back to where it started, nothing is sent.
- The core limits plugin mail: 20 mails per person per day (the rest of an audience is skipped, not retried), and
  2000 recipients per call. A course larger than the core's audience limit is refused with a `422`; the plugin logs it and
  drops the notice.
- The sweep reads assignments changed since its cursor, which is inclusive: assignments edited in the same second as the
  newest one are read again each time. Harmless, as everything is idempotent.
- Deleted assignments are not removed from the memory (a few bytes each); no event can come for them.
- Only the title of the assignment and the course id are kept with a waiting notice.

## Failure behaviour

The core has its `202` before the plugin starts, and does not send an event again. The notice is therefore written down
first and removed only after the core accepted the mail.

- `429`: the SDK waits `Retry-After` (up to a minute) and retries; a longer wait, a `5xx`, `503` (mail not configured),
  `403` (the administrator has not granted `mail:send`) or a core that does not answer keep the notice, and the next
  sweep sends it. A notice that stays undelivered for two days is dropped as stale.
- `404` or `422` on the mail (the course is gone, the audience is too large): the notice is dropped, logged as an error.
- `404`/`410`/`403` on reading the assignment for an event (deleted, withdrawn, outside the grant): nothing to announce.
- The core down while handling an event: logged; the sweep finds the change later.
- Core settings unreachable: the last known values, else the defaults.
- A `due_at` that is not a time is ignored and the memory keeps the last good value.
- A repeated delivery of one event id is handled once. A different event id for the same change finds the memory already
  updated and sends nothing. If the plugin crashes between sending and forgetting, the mail goes again with the same
  dedupe key (`dc:<assignment>:<revision>:<new deadline>`), which the core accepts once per person in 30 days; a
  deadline that returns to an earlier value is a new revision, so it mails again.
- Events with a bad signature or a stale timestamp are refused with `401` and nothing is read.

## Privacy

The plugin sees no email address, name or grade. Its memory holds assignment ids, deadlines, course ids and titles; its
logs hold ids and counts only. Mails contain the assignment title and the dates, nothing about any student.
