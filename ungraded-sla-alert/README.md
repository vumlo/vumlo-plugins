# ungraded-sla-alert

Work that waits too long for a grade makes students anxious and teachers late. Every morning this plugin finds the
submissions that have waited `days` (default 3) without a published grade and tells the people who can fix it:

- a **report on each assignment** with the students waiting, since when and how many attempts (staff only, in the
  "Plugin reports" panel of the assignment page);
- one **email digest per course** to its teachers (counts per assignment, no student names).

It has no page of its own and changes nothing in the course.

## What "waiting" means

A student waits on an assignment while they have an attempt submitted after their latest published grade (or no
published grade at all). They wait **since** the first such attempt, so a resubmission after a grade starts a new wait,
and a student with three ungraded attempts is one row with `Attempts = 3`. A student counts when the wait is at least
`days` of real elapsed time (a daylight-saving change does not make a day shorter or longer). Levels of the report:
`ok` nothing waits, `warn` something waits, `alert` something has waited twice the limit.

The data is the core's list of submitted attempts of an assignment (`graded_at` says when the student's grade was
published). A grade published with feedback only still counts as graded. Quizzes are included: a quiz attempt waits
until its grade is published.

## Trigger

| Job | When | What |
|---|---|---|
| `digest` | every day at 08:00 in `VUMLO_TZ` (default UTC) | scans every course the plugin reaches, writes the reports, mails the digests |
| `retry` | every 30 minutes | runs again, the same local day, the courses the core could not serve (or everything, if the list of assignments failed) |

Both run on demand as `POST /jobs/digest` and `POST /jobs/retry` (administrators, through
`/api/v1/plugins/ungraded-sla-alert/jobs/<name>`), and answer a small JSON such as
`{"job": "digest", "ok": true, "courses": 2, "waiting": 14, "mails": 3, "mails_skipped": 0}`. Running a job twice is
harmless: reports replace themselves and the digest has a dedupe key per course and local day, so the second run sends
nothing. There are no event handlers.

## Scopes

`assignments:read`, `submissions:read`, `roster:read` (names in the report), `reports:write`, `settings:read`,
`mail:send`. Without `roster:read` the reports show "Student 1a2b" and nobody is filtered by roster; without
`settings:read` the defaults apply.

## Settings (course scope, with defaults)

| Key | Default | Meaning |
|---|---|---|
| `days` | 3 | days without a published grade before work is reported (1 to 60, fractions allowed) |
| `send_digest` | true | mail the daily digest to the course's teachers; the reports are written either way |

A missing or invalid value falls back to the default. Settings are cached and dropped on `plugin.settings.changed`.

## Output

- **Report** under the key `ungraded-sla` on each assignment where something waits (display convention v1): level, a
  table `Student | Submitted | Waiting (days) | Attempts` oldest first (200 rows at most, "More rows" says how many
  were cut), facts (limit, waiting, oldest). When the work is graded the report is deleted on the next run.
  The `Submitted` date is in the plugin's timezone.
- **Mail** of kind `ungraded_digest` to the course's teachers (`audience: teachers`, so the core chooses the people and
  the plugin never sees an address), linking to `/courses/<id>`. Subject "Ungraded work: N waiting 3 days or more", body
  one line per assignment (title, number waiting, age of the oldest), the 30 oldest assignments and a count of the
  rest. A teacher can opt out of this kind with the link the core adds to every mail. Dedupe key
  `sla-<course id>-<local date>`: one digest per course per day however often the job runs.

## Limits

- The digest is sent every day while work waits; there is no "only when it gets worse" mode.
- A student who is no longer on the roster is left out of the report (counted in a fact), when the roster is readable.
- The "report removed once graded" bookkeeping lives in the plugin's SQLite state (`$VUMLO_PLUGIN_DATA`). If that
  volume is lost, a report that no longer applies stays until the assignment has waiting work again; it is staff-only
  and replaced by the next real one.
- An assignment that was deleted or unpublished keeps its last report (the core removes reports with the assignment).
- Every run reads all submissions of all assignments of the courses: no incremental sync. A course with 200
  assignments and 50 000 submissions is about 700 requests a day.
- Mail text is English.

## Failure behaviour

| What happens | Result |
|---|---|
| a core call answers `429` | waited for `Retry-After` up to a minute, then the course goes on the retry list |
| `5xx`, timeout, no connection | retried with a back-off; if still failing the course is retried every 30 minutes until local midnight, the other courses are not held back |
| the list of assignments fails | the job answers `500` `{"ok": false, "error": "..."}` (a 502 through the core) and the retry job runs everything |
| `403` for a course or `404` for an assignment | that course or assignment is skipped, nothing is retried |
| mail is not configured (`503`) | the reports are written, the digest is skipped with a warning |
| a row with an unusable field | left out and counted (a warning in the log, a fact in the report) |

## Privacy

Student names appear only in the staff-only report, as first name and the initial of the surname ("Олена К.", two
people alike get the end of their id added). The mail carries only counts and assignment titles. Reports, mails and
logs hold no email addresses, ids of students or tokens; the log lines carry course and assignment ids and counts.
