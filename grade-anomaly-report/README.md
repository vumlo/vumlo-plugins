# grade-anomaly-report

When grades are published, this plugin looks for what a teacher should double-check before the class sees it, and
writes the result as two reports in the "Plugin reports" panel (staff only):

- on the **assignment**: what is odd in this assignment's grades, which students, and why;
- on the **course**: one row per assignment with grades, plus students whose course average stands out.

It reads only grades, assignments and the roster. It sends no mail and has no page of its own.

## What it looks for

Grades are compared as percent of their own maximum, so assignments on different scales can be pooled. Each check is
listed with the rule, so a teacher can see why something was flagged.

| Flag | Rule | Level |
|---|---|---|
| outliers | modified z-score (median and MAD, Iglewicz and Hoaglin) above `z_threshold`; where more than half the grades are equal and the MAD is 0, the mean absolute deviation stands in | warn |
| identical grades | one value, not zero and not the maximum, shared by at least `identical_percent` of the grades (and three students) | alert |
| pile-up at zero / at the maximum | at least `pile_up_percent` of the grades (and three students) are 0, or reach the maximum | warn |
| late grading | a grade published more than `late_grading_days` days after the assignment's deadline (real elapsed time, so a daylight-saving change counts as it happened); assignments without a deadline are not checked | warn |
| course-average outliers | in the course report: a student's average percent lies outside Tukey's fences (1.5 x IQR); needs `min_grades` students and some spread between the quartiles | warn |

The statistical checks (outliers, identical, pile-ups) need at least `min_grades` numeric grades. With fewer the report
gives the facts (mean, median, ...) and says the sample is too small; late grading still runs, since it needs no sample.
No anomaly gives level `ok`; too little data gives `info`.

## Trigger

`grade.published`. The core sends one event per student, so a bulk publication of 500 grades is 500 events. While a
pass runs for a course, further events only add their assignment to it: a class costs a couple of reads of the course,
not 500. Handlers are idempotent: the reports are written under the key `grade-anomalies` on the assignment and on the
course, so a repeated or redelivered event replaces the same report and never adds one.

Not read from the event except the ids (`course_id`, `assignment_id`); everything else is read from the core.

## Scopes

`grades:read`, `assignments:read`, `roster:read` (names, see Privacy), `reports:write`, `settings:read`.
Without `roster:read` the reports still work, with students shown as "Student 1a2b".

## Settings (course scope, with these defaults)

| Key | Default | Meaning |
|---|---|---|
| `z_threshold` | 3.5 | outlier above this modified z-score (1 to 10) |
| `min_grades` | 8 | numeric grades needed for the statistical checks (3 to 1000) |
| `pile_up_percent` | 30 | share of grades at zero or at the maximum that counts as a pile-up (5 to 100) |
| `identical_percent` | 80 | share of identical grades that counts (30 to 100) |
| `late_grading_days` | 14 | days after the deadline (1 to 365) |

A value that is missing or out of range falls back to the default; the settings are cached and dropped on
`plugin.settings.changed`.

## Reports

Display convention v1 (level, title, table, facts). The assignment table lists the flagged students (name, points,
percent, why), 200 rows at most; if there are more, a fact "More rows" says how many were left out. The course table
has one row per assignment with at least one numeric grade (graded, mean %, median %, flags). The course table's flags are
the same checks as the assignment reports'.

## Limits

- Grades of a score that is not a usable number are counted ("Unusable scores") and left out; a published grade without
  a score is counted ("Published without a score") and left out.
- A student with two grade rows for one assignment counts once (the latest).
- Late grading measures from the deadline, not from the student's submission, so a student who submitted late and was
  graded promptly can still be counted as graded late.
- Names are the first name and the initial of the surname; two people who would read the same get the end of their id
  added.
- Large classes are fine (tested with 50,000 grades for the arithmetic and 3,000 through the whole plugin); the report is
  trimmed to the core's 16 KiB.

## Failure behaviour

- The core answers 429 or 5xx, or is unreachable: the SDK retries, honouring `Retry-After`. If it is still failing, the
  assignment is remembered (`State`) and the job `retry-pending` (every 15 minutes, also `POST /jobs/retry-pending` for an
  administrator) tries again, up to 12 times; after that the next `grade.published` event for the assignment starts it again.
- 403 (a scope was withdrawn), 404 (course gone) or 422: logged, not retried.
- The roster refused (403): reports are written with anonymous names.
- An assignment deleted meanwhile is skipped; the course report is still written.
- A handler error is logged by the SDK (no personal data) and the event is not redelivered by the core; the next grade
  of the course recomputes everything, since each pass reads the whole course.

## Privacy

Reports contain names (first name and surname initial) of students, as staff-only course data, and numbers. No
e-mail address is ever read (this plugin has no `users:contact` scope), no id appears in a report, and the logs carry
ids and counts only, never names, scores or addresses.

## Tests

```sh
uv run pytest grade-anomaly-report
```

`tests/test_analysis.py` covers the arithmetic (empty, one student, ties, missing data, thresholds, time zones, 50,000
grades); `tests/test_plugin.py` runs the plugin against `FakeCore` (events, reports, duplicate delivery, a burst of
events, 429/500/403/404/422 from the core, bad signatures, settings, Cyrillic names, privacy, a huge class).
