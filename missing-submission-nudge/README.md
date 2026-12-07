# missing-submission-nudge

Reminds students who have not handed in their work. Every hour it looks at the assignments whose deadline is close
and mails each student of that course who has no submitted attempt yet. Nothing is written back to the core.

## What it does

1. Every hour (minute 7) the job `nudge` reads all assignments the plugin reaches.
2. An assignment is nudged when it has a deadline, the deadline is still ahead and it is within `hours_before`
   hours (default 24). An assignment without a deadline, or whose deadline has passed, is closed and never nudged.
   Drafts and unpublished assignments are not visible to plugins, so they are never nudged.
3. For each such assignment it reads the course's students and the assignment's submitted attempts (any attempt
   number counts) and mails the students with none. Teachers and assistants on the roster are never mailed.
4. Each mail is a plain-text message of kind `missing_submission` with the assignment title, the deadline in the
   course's timezone, the student's first name and a link to the assignment (`link_path`, turned into an absolute
   link by the core).

An operator can run the job at once: `POST /api/v1/plugins/missing-submission-nudge/jobs/nudge` as an administrator
(answers a small JSON: `assignments`, `accepted`, `skipped`, `errors`, `stopped`).

## Trigger

Time only: no event is subscribed (the settings-changed event is added by the SDK so settings are never stale).

## Scopes

`assignments:read` (assignments and deadlines), `roster:read` (the students), `submissions:read` (who submitted),
`settings:read`, `mail:send`.

Submitted attempts of every assignment kind, quizzes included, come from the submissions list, so `attempts:read` is
not needed.

## Settings (all per course; a course value overrides the default)

| key | default | meaning |
|---|---|---|
| `enabled` | `true` | switch the reminders off for a course |
| `hours_before` | `24` (1 to 336) | remind when the deadline is this many hours away or less |
| `timezone` | `UTC` | IANA zone (`Europe/Kyiv`) the deadline is shown in; a name that is not a zone shows UTC |
| `language` | `en` | `en` or `uk`, the language of the mail |

## Idempotence and moved deadlines

The core's `dedupe_key` is `<assignment id>:<deadline in UTC>`. The same student is mailed once per assignment and
deadline, however often the job runs, even if the plugin's own memory is lost (the core accepts a key once per person
in 30 days). When a teacher moves the deadline the key changes and the students without a submission are reminded
again once the new deadline is inside the window.

The plugin also remembers in its state (`$VUMLO_PLUGIN_DATA/state.db`, kept 45 days) whom it has already handled, so a
run for an assignment that is already done costs no mail call. That memory is only a saving; the core's dedupe is
the guarantee.

## Limits and failure behaviour

- The core limits plugin mail (500 calls per plugin per hour by default). There is one call per student. When the core
  answers `429` or `5xx`, that student is left unmarked and tried again in the next run; after three failures in a row
  the run stops (`stopped: "core_refusing"`) and continues next hour. A group over the hourly limit therefore
  finishes within a few hours.
- Mail not configured in the core (`503`): the run stops (`stopped: "mail_unavailable"`), nothing is lost, later runs
  send as soon as mail works.
- A course that is gone or outside the plugin's grant (`404`, `403`) is skipped and counted in `errors`; the other
  courses go on.
- If the assignment list itself cannot be read, the job fails (`ok: false`) and nothing is sent. A failed submissions
  read never causes mail: nobody is mailed on a guess that nobody submitted.
- Settings unreadable: the defaults are used.
- Students who opted out of kind `missing_submission`, have no verified address or are disabled are skipped by the
  core and not asked again for the same deadline.
- A deadline just after a clock change is shown with the offset that holds on that day.

## Privacy

The plugin never sees an address. It reads names (first name goes in the greeting) and ids only. Logs carry ids,
counts and statuses: no names, no addresses, no tokens. It writes no reports. Every mail carries the core's footer
with a one-click opt-out for this kind.

## Layout

`nudge.py` is the pure computation (window, who is missing, keys, deadline text, wording); `app.py` reads the core
and sends. Tests: `uv run pytest missing-submission-nudge`.
