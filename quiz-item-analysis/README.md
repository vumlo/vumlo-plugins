# quiz-item-analysis

Tells a teacher which questions of a quiz work and which do not. After students have taken a quiz, the plugin writes a
report on the assignment with, for every automatically scored question, how hard it was, how well it separates strong
from weak students, how often each option was picked, and a flag when something looks wrong.

## What the teacher sees

The assignment report `item-analysis` (shown in the "Plugin reports" panel of the assignment page, staff only):

| Column | Meaning |
|---|---|
| `#` | Position of the question in the quiz. |
| Question | The first 50 characters of the prompt. |
| Scored | How many students have a score for it. |
| Difficulty | Average share of the points students earned: `1.00` everybody right, `0.00` nobody. |
| Discrimination | Share of points earned by the upper 27% of students (ranked by their total) minus the lower 27%: `+1` only the strong get it, `0` no difference, negative the weak do better. |
| Flags | `too easy`, `too hard`, `negative discrimination`. |
| Options picked | For choice questions, the share of students who picked each option, e.g. `a 67%* \| b 17% \| c 0% \| d 17%`, and `none` for the share who left it blank. `*` marks the key of a single choice. |

Facts: students analysed, average score, size of the groups, how many answers were read, how many manually graded
questions were skipped. The level is `warn` when any question is flagged, `ok` otherwise, `info` while the plugin waits
for more attempts. Flagged questions are listed first: when a quiz has so many questions that the table must be cut to fit
the report limit (200 rows, 16 KiB), the cut spares them and a fact says how many rows were left out.

How to read it: a question that almost everyone gets right or wrong tells you little. A question with negative
discrimination is worth a second look: the key may be wrong, or the question misleading. With few students all of this is
noise, so nothing is shown below `min_attempts` (default 10; the report then says it is waiting).

## Trigger

* Event `attempt.autograded`: the plugin only notes that the quiz changed. When no new attempt has come for
  `debounce_minutes` (default 5), the job `flush-pending` (every minute) analyses the quiz, so a hall of students
  submitting together is one analysis, not one per student. A class that never goes quiet is analysed at least every 30
  minutes.
* Job `nightly` (04:30 in `VUMLO_TZ`, a time that exists once on every day in European and American zones even when the
  clocks change): analyses every quiz that changed since its last report. This also repairs anything an event could not.
* Both jobs can be run now by an administrator: `POST /api/v1/plugins/quiz-item-analysis/jobs/flush-pending` and
  `.../jobs/nightly`. A quiz that did not change since its last report is skipped (`unchanged`), so running a job twice
  is harmless.

## Scopes

| Scope | Why |
|---|---|
| `attempts:read` | The questions (without the answer key) and the attempts with their score per question. |
| `submissions:read` | The options each student picked, for the distractor frequencies. Without this scope the rest of the report still works and says `Answers read: 0 of N`. |
| `assignments:read` | The nightly job finds the quizzes of the courses the plugin reaches. |
| `reports:write` | The report. |
| `settings:read` | The settings below. |

The plugin sends no mail and needs no roster.

## Settings

Course settings override the institution value.

| Key | Default | Meaning |
|---|---|---|
| `min_attempts` (course) | 10 | Students needed before the analysis is shown (at least 4). |
| `easy_threshold` (course) | 0.9 | Difficulty at or above this is `too easy`. |
| `hard_threshold` (course) | 0.2 | Difficulty at or below this is `too hard`. Must be lower than the easy threshold, otherwise both fall back to the defaults. |
| `attempt_policy` (course) | `first` | Which attempt of a student is analysed: `first`, `last` or `best` (highest total). One attempt per student, so a student who retakes the quiz does not count twice. |
| `debounce_minutes` | 5 | Minutes without a new attempt before a quiz is analysed (0 to 60). |

## How it is computed, and its limits

* Only automatically scored questions (single choice, multiple choice, number, short text) are analysed. Essay questions
  are graded by hand, so their scores are incomplete; they are counted in a fact and left out of the totals.
* The upper and lower groups are 27% of the students, at least one student each. Students tied on the cut-off share the
  remaining places by weight, so the result does not depend on the order of the data and a class that all scored the same
  has discrimination `0`, not an arbitrary number.
* The core never gives a plugin the answer key. The `*` on a single choice is inferred: the option whose pickers all
  earned the full points. If two groups of pickers disagree, or nobody earned the points, there is no `*`. Multiple choice
  questions are never marked.
* Scores are read as a share of the question's points, so partial credit counts.
* At most 20 000 students are analysed (the first ones to submit); the report says when it cut the list.
* The statistics are descriptive. They are not a verdict on the question and they say nothing about why.

## Failure behaviour

* The event handler only writes a note to the plugin's own small SQLite state; it cannot fail on the core. The quiz stays
  in the note until it has been analysed successfully, so a restart loses nothing.
* The core answering `429` or `5xx`, or not at all: the client retries with the core's `Retry-After`; if it still fails the
  quiz stays pending and `flush-pending` tries again on its next run (and `nightly` after that). Nothing is written
  until everything was read, so a half-read quiz is never reported as complete.
* `404`, `403`, `410` or `400/422` for the quiz or its attempts (the assignment is not a quiz, was deleted, or the course is
  outside the grant): the quiz is skipped and forgotten. A submission that is gone (`404`) only costs its options. A
  `403` on submissions (scope not granted) is asked once, not once per attempt.
* The report is a `PUT` under a fixed key, so redelivered events and repeated jobs replace it and never pile up. When
  all attempts of a quiz are gone, a report the plugin wrote is deleted.
* The state (`$VUMLO_PLUGIN_DATA`, default `./data`) holds the pending notes, the signature of the last analysis of each
  quiz and a cache of the options each submitted attempt picked (a submitted attempt never changes). Losing it costs
  a refetch, not data.

## Privacy

The report is for staff and holds only aggregates and question texts: no student names, ids or addresses. The plugin
never sees an address, sends no mail, and logs only assignment ids and counts (never tokens, secrets, names or answers).
