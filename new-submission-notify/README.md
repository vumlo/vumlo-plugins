# new-submission-notify

Emails the course's teachers when a student submits work, either right away or as an hourly digest.

Only teachers of the course are mailed, and the plugin writes no reports: the mail is the output.

## Trigger

- `submission.submitted` (records the submission in `$VUMLO_PLUGIN_DATA/state.db`, and sends right away when `mode` is `immediate`).
- A `digest` job every hour at `:05` (`5 * * * *`; `POST /jobs/digest` runs it on demand, administrators only).

Because the core gets its `202` before the handler runs and never redelivers, the plugin writes the pending entry first and deletes it only after the core accepts the mail (or says the submission is gone). The hourly job sends `hourly_digest` courses and retries any `immediate` mail that could not be sent yet.

## What the mail says

Immediate mode (`kind: new_submission`):

```
Subject: New submission: Essay 1

New submission: Essay 1
Student: Sam Student
Submitted: 2026-03-02 14:00 (Europe/Kyiv, UTC+02:00)
Deadline: 2026-03-02 12:00 (Europe/Kyiv, UTC+02:00)
Attempt: 2
Late: yes
```

Hourly digest mode (`kind: new_submission_digest`):

```
Subject: New submissions: 12

New submissions since the last digest: 12

Essay 1 (9)
- Sam Student — 2026-03-02 14:00 (Europe/Kyiv, UTC+02:00), late, attempt 2
- … and 1 more

In 1 other assignments: 3
```

- Links point to `/course/grade?id=<course>&item=<assignment>&student=<student>` for a single submission, `/course/grade?id=<course>&item=<assignment>` when a digest covers one assignment, or `/course?id=<course>` when a digest spans multiple assignments.
- Teachers can opt out per kind (`new_submission` or `new_submission_digest`) via the footer link the core adds.

## Scopes

`assignments:read` (assignment title and deadline), `roster:read` (student names), `submissions:read` (submission time and attempt), `settings:read` (course settings), `mail:send` (teacher mail).

## Settings

All per course; a course value overrides the institution one.

| setting | default | meaning |
|---|---|---|
| `mode` | `immediate` | `immediate`: one mail per submission. `hourly_digest`: one mail an hour per course |
| `timezone` | `UTC` | IANA name, e.g. `Europe/Kyiv`. An unknown or unusable name falls back to `UTC` |
| `language` | `en` | `en` or `uk` |

## Limits

- Digest layout: at most 10 assignments (`MAX_ASSIGNMENTS`) per mail, and 8 submissions (`MAX_PER_ASSIGNMENT`) listed per assignment; additional items are counted.
- Digest batch size: at most 500 pending submissions (`MAX_DIGEST`) per course per run; the rest waits for the next run.
- Pending expiry: items undelivered for more than 3 days (`MAX_AGE`) are dropped.
- Roster cache: student names are cached per course for 10 minutes (`ROSTER_TTL = 600s`); if a student is missing from a cache older than 60 seconds (`ROSTER_MISS_AFTER`), the roster is refreshed.
- Retries per run: after 3 consecutive retryable failures (`MAX_FAILURES_IN_A_ROW`), the job stops early and leaves the rest for the next hour.

## Failure behaviour

- `404` or `410` on the submission (deleted or withdrawn): dropped from pending; in a digest, if all submissions of one assignment are gone, that assignment is omitted (and if all are gone, no mail is sent).
- `404` on the assignment: mail is still sent without the assignment title.
- `403` or `404` on the roster (or core down when a cached roster exists): uses the cached names, or falls back to `"a student"` / `"невідомо"`.
- Other `CoreError` (e.g. `503`, `429`, `403` on mail/submission): logged as a warning; the entry stays pending for the hourly `digest` job.
- Repeated delivery of the same `event.id` is ignored by the SDK; a second event for an already-notified submission is skipped via `NOTIFIED` state (pruned after 45 days) and the core's 30-day `dedupe_key` (`submission_id` or `digest:<sha256>`).

## Privacy

State keeps submission/course/assignment/student ids, timestamps, and cached student names (`name surname`) for up to 24 hours; logs write ids, statuses, and counts only.
