# at-risk-students

Finds the students of a course who are missing deadlines, handing in late or falling behind, and tells the staff in two
places:

- a **course report** in the "Plugin reports" panel (staff only): who is at risk, how much, and why, with the rule in
  plain words next to the table;
- a **weekly digest email** to the course's teachers (kind `at_risk_digest`).

It has no page of its own and no routes for people. Nothing is shown to students.

## The rule

Per student, over the published assignments of the course. Everything is shown in the report, so a teacher can check
why a name is on the list.

| Measure | How it is counted |
|---|---|
| missing | the assignment is past its deadline and the student has neither a submitted attempt nor a published grade (work a teacher graded by hand counts as handled). No deadline, or a deadline in the future: never missing |
| late | the student's first submitted attempt at an assignment was late (the core's `is_late`); a later resubmission does not change it |
| average | mean percent (score / maximum points * 100) of the published grades that have a number; a grade without a number is "handled" but not in the average |
| trend | mean of the latest `k` grades minus the mean of the `k` before them, `k = min(3, n / 2)`, in order of publication; needs four grades |

Level = the strongest signal:

- **high**: `missing_high` or more missing, or `late_high` or more late, or an average below `average_high`;
- **medium**: `missing_medium` or more missing, or `late_medium` or more late, or an average below `average_medium`, or a
  trend of `-trend_drop` points or worse;
- **low**: none of these.

The average signal counts only from `min_graded` graded assignments (one bad grade is not a verdict). Thresholds that
contradict each other (medium above high) are pulled together, so "high" is never gentler than "medium".

## Triggers

- `submission.submitted`, `grade.published`, `enrollment.changed`: recompute the course and replace the report. Only
  the course id is read from the event.
- Daily 06:00 (`VUMLO_TZ`, default UTC), job `daily-refresh`: every course again, because lateness comes with the
  clock and not with an event.
- Monday 06:30, job `weekly-digest`: the digest mail.
- Every five minutes, job `flush`: retries what failed because the core was busy.

A bulk publication sends one event per student. While a pass runs for a course, further events only ask for one more
pass, so a class of 500 costs a couple of reads of the course, not 500. Handlers are idempotent: the report is written
under the key `at-risk` on the course and a repeated or redelivered event replaces it. An operator can run any job now:
`POST /api/v1/plugins/at-risk-students/jobs/<name>` as an administrator (`daily-refresh`, `weekly-digest`, `flush`).

## Report

`PUT /plugin-api/courses/{id}/reports/at-risk` (display convention v1): level `alert` (someone at high risk), `warn`
(medium only), `ok` or `info`; a table of the students who are not low (student, risk, missing, late, average %, trend,
why), sorted by risk, then missing, then average; facts with the counts, how many assignments were past their deadline
and graded, and the rule. The table is cut to 200 rows and 16 KiB, and a fact "More rows" says how many were left out.

## The weekly digest

Mail `kind` `at_risk_digest` to the course's teachers through `client.mail.send`, only if at least one student is at
medium or high risk: counts, then up to 25 names per level with their reasons, the rule, and a link to the course page
(`link_path` `/courses/<id>`). The dedupe key is `at-risk-digest:<course>:<ISO week>` (the week of the local date in
`VUMLO_TZ`), so running the job twice, or a retry, sends it once per teacher per week. A teacher opts out per kind
through the footer of the mail. If the core answers 429 or 5xx, the job notes it and `flush` sends the digest again
within the same week.

## Scopes

`assignments:read`, `roster:read` (the students and their names), `grades:read`, `submissions:read` (who handed in what,
and whether it was late), `reports:write`, `settings:read`, `mail:send`.

## Settings (course scope, with defaults; a course value overrides the institution's)

| Key | Default | Meaning |
|---|---|---|
| `missing_medium` / `missing_high` | 2 / 4 | missing submissions for medium / high risk |
| `late_medium` / `late_high` | 3 / 6 | late submissions for medium / high risk |
| `average_medium` / `average_high` | 70 / 50 | average percent below which the risk is medium / high |
| `trend_drop` | 15 | points of fall in recent grades that make a student medium |
| `min_graded` | 2 | graded assignments needed before the average counts |
| `digest_enabled` | true | send the weekly digest for this course |

A value that is missing or breaks its limits falls back to the default. Settings are cached and dropped on
`plugin.settings.changed`; if the core cannot be asked, the last known (or the default) values apply.

## Failure behaviour

- 429: the client waits for `Retry-After` and retries. 5xx and lost connections: retried with a back-off.
- If the core is still failing, the course stays marked in the plugin's state and `flush` tries again every five minutes
  for an hour; the daily run is the safety net after that. 403/404 (a scope withdrawn, a vanished course) are logged and
  not retried; a report the core refuses (422) is dropped, not looped.
- An assignment deleted while the plugin reads the course is left out of the computation (it is not counted as missing).
- Mail not configured in the core (503) or `mail:send` not granted: the digest job says `mail-off` and carries on.
- One course failing does not stop the others in a job.
- A lost state file only costs a recomputation: the core is the source of truth.

## Limits

- Courses are found through their assignments: a course with no published assignment is not visited by the daily run
  (an event still writes its report).
- The core's plugin API gives no enrolment date: a student who joined after a deadline is counted as missing it.
- It cannot tell an excused absence: record a grade (even without points) for work that should not count as missing.
- The digest mail does not name the course (the plugin API has no course title); the link and the teacher's own inbox
  context carry it.
- Statistics are over the published grades; a draft grade is invisible to the plugin.

## Privacy

Students appear as the first name and the initial of the surname ("Олена К."), two equal short names get the end of
their id, and only in the staff-only report and the digest to the course's teachers. No email address ever reaches the
plugin (mail goes through the core); logs hold ids, counts and statuses, never names, addresses or tokens; the state
file holds course ids only. Nothing leaves the core and this plugin.

## Run and test

`uvicorn at-risk-students.app:app`; environment `VUMLO_API`, `VUMLO_PLUGIN_TOKEN`, `VUMLO_WEBHOOK_SECRET`,
`VUMLO_PLUGIN_DATA`, `VUMLO_TZ`. From the repository root: `uv run pytest at-risk-students`.
