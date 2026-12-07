# github-repo-check

Many programming assignments are handed in as a link to a GitHub repository. This plugin looks at the repositories a
student names in a submission and gives the teacher a report next to the submission: does it exist and is it public,
how many commits, who made them, was the last commit before the deadline, and does it have a README, a license and CI.
It does not grade anything and never writes to the student.

Run: `uvicorn github-repo-check.app:app` (the image: `--build-arg PLUGIN=github-repo-check`). No extra apt packages.

## When it runs

On `submission.submitted`. The plugin reads the submission, finds GitHub addresses in all of its text (the text
assignment's blocks, links, code blocks, table cells, a quiz or form answer, the comment of a file submission) and, if
there are any, checks them and writes one report on the submission. **A submission without a GitHub repository gets no
report.** Recognised forms: `https://github.com/owner/repo` (also `http`, `www.`, without a scheme, with a trailing
`.git`, `/tree/...`, `/pull/3`) and `git@github.com:owner/repo.git`. A profile (`github.com/owner`), a page of the site
(`github.com/features/...`), `gist.github.com`, other hosts and look-alike hosts are not repositories. The same
repository written twice (or in another case) is checked once.

## The report

Key `github-repo-check` on the submission (a re-run replaces it). Level of the badge:

| Level | When |
|---|---|
| `alert` | no repository could be seen: all are missing or private, empty, or blocked |
| `warn` | one is missing, private, empty or blocked, or has commits after the deadline |
| `info` | something could not be checked yet (see below), or a README, license or CI is missing |
| `ok` | every repository exists, is public, has no commit after the deadline and is tidy |

The table has one row per checked repository: status, number of commits, authors with their number of commits (a GitHub
login, or the name in git when the commit has no account; never an address), the date of the last commit (UTC), how it
stands against the deadline, README, license, CI. Facts: repositories found and checked, deadline, submission time,
whether a token was used. `data.repos` repeats the essentials for programs.

* **Deadline**: the `due_at` of the assignment. A commit counts as late when its committer date is after the deadline
  plus the grace period of the course. A commit exactly at the deadline is on time. Dates are compared as instants and
  shown in UTC, so offsets and daylight-saving changes do not matter. No deadline: it says "no deadline".
* **Commits** are the newest 100 read for authors and dates; the total comes from GitHub's page count. The report says
  when the authors are from a sample. Commits after the submission time are counted in a fact.
* **README / license / CI** are read from the top of the tree: `README*`; `LICENSE`, `LICENCE`, `COPYING`, `UNLICENSE`
  or a license GitHub recognised; a workflow file in `.github/workflows`, or `.travis.yml`, `.gitlab-ci.yml`,
  `Jenkinsfile`, `.circleci`, `azure-pipelines.yml`. `?` means it could not be read.

## Scopes

`submissions:read` (the submission), `assignments:read` (the deadline), `reports:write`, `settings:read`. No mail, no
roster.

## Settings

| Key | Scope | Default | Meaning |
|---|---|---|---|
| `github_token` | institution, secret | none | Optional GitHub token; a fine-grained token with no permissions reads public repositories. Without it GitHub allows 60 requests an hour for the whole server (a check takes 3 to 5 requests); with it, 5000. A token that can see a student's private repository will report it as `private` (a warning: the teacher cannot open it). |
| `max_repos` | course | 5 (1 to 10) | Repositories checked per submission; the report says how many were found. At most 100 are looked for. |
| `grace_minutes` | course | 0 | Commits up to this long after the deadline still count as on time. |

## Limits and failure behaviour

* A repository that is **not found** is reported as "not found, or private": GitHub gives the same answer for both
  when no token can see it. Renamed repositories are followed.
* **Rate limit** (403/429 with an exhausted limit, or `Retry-After`): the plugin stores the reset time, asks GitHub
  nothing more until then (for any submission), writes the report with the repositories "incomplete: GitHub rate limit"
  and puts the submission on a waiting list. The `recheck` job (every 15 minutes, and `POST /jobs/recheck` for an
  administrator) completes those reports once the limit allows, up to 20 submissions a run and 6 attempts per
  submission, then leaves the last report. Setting a token clears the stored reset.
* **GitHub down, no answer, a 5xx**: retried twice inside the request, then the same as a rate limit ("did not
  answer"). A rejected token (401) is also reported and retried; it never falls back silently.
* **The core down** while reading the submission or writing the report: the submission stays on the waiting list and
  the job tries again. A submission that is gone (404) or outside the plugin's grant (403) is dropped.
* Events are handled after the core has its `202` and are idempotent: the same event, or a second event for a
  submission already finished, calls neither GitHub nor the core again.
* Commit dates can be set by whoever commits, so the check is evidence for a teacher to weigh, not proof.
* Only the public GitHub API (`api.github.com`) is called. Paths are built from the validated `owner/name`, nothing a
  student writes can point the plugin anywhere else.

## Privacy

The plugin sends GitHub only the owner and name of repositories a student named, and the token if configured. It never
reads or stores e-mail addresses (git commit addresses are in the answer but ignored). Logs hold ids, counts and
statuses; no repository names, no author names, no token (secret settings are masked in every log line). The report
shows GitHub logins or git names, and is readable by staff only. The plugin's small state (`$VUMLO_PLUGIN_DATA`) holds
submission ids and the rate-limit reset, nothing personal, and can be deleted at any time.

## Tests

`uv run pytest github-repo-check`: pure functions (finding repositories, commit statistics, deadline instants,
hygiene, levels, the report) and the whole plugin against FakeCore with an offline fake of the GitHub API.
