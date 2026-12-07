# text-metrics

Tells the teacher how long a student's text is. When a text is submitted, the plugin counts its words and characters,
works out the reading time, and writes a report on the submission. If the course set a minimum or a maximum number of
words and the text is outside it, the report is a warning.

Staff see the report in the "Plugin reports" panel of the submission. Students never see it, and nobody gets an email.

## Trigger

`submission.submitted`. Only text submissions (a block document) are measured. A quiz, a form or a file upload has no
text and gets no report.

## What the report says

Stored under the key `text-metrics`, so a second run replaces it.

| | |
|---|---|
| summary | `312 words, 1890 characters (about 2 min to read)`; when outside the limits `88 below the minimum of 400 (about 2 min to read)`; `No text found in this submission` for an empty text |
| level | `warn` for no text or a count outside the limits, `ok` inside the limits, `info` when the course set no limit |
| facts | Words, Characters, Characters without spaces, Reading time, and the minimum and maximum when set |
| data | the same numbers for programs: `words`, `characters`, `characters_no_spaces`, `reading_seconds`, `words_per_minute`, `min_words`, `max_words` |

How it counts:

- The text is what the core's own `plain_text` gives (headings, paragraphs, quotes, list items, links, tables, code,
  formulas, image alt text and captions), so the number matches what the core shows elsewhere.
- A word is something whitespace separates that holds a letter or a digit. A dash or an emoji alone is not a word;
  `зв'язок` and `по-перше` are one word each.
- Characters are counted after Unicode composition (a letter typed as base plus combining mark is one character). The
  line breaks between blocks are not counted.
- Reading time is the words divided by the reading speed, rounded up to whole minutes, at least one minute for any text.

## Scopes

`submissions:read` (the text), `reports:write` (the report), `settings:read` (the limits). Nothing else: no roster,
no grades, no mail.

## Settings

All three are per course; a course value overrides the institution one.

| setting | default | meaning |
|---|---|---|
| `min_words` | 0 | warn below this many words; 0 means no minimum |
| `max_words` | 0 | warn above this many words; 0 means no maximum |
| `words_per_minute` | 200 | reading speed for the reading time (50 to 1000) |

A minimum above the maximum cannot be satisfied, so the limits are ignored and the report says so in a fact.
A setting that is not usable (not a number, out of range) falls back to its default.

## Limits

- The limits are applied when the text is submitted. Changing a setting later does not rewrite existing reports.
- Text with no spaces between words (Chinese, Japanese) is counted as one word per unbroken run.
- Code blocks count as text, as they do in the core.
- There is no scheduled work, so the plugin has no `/jobs` route.

## Failure behaviour

The core gets its `202` before the plugin starts work, and does not send the event again. So:

- A `429` or a `5xx` from the core is retried by the SDK (waiting `Retry-After`, or backing off). If the core stays down
  past the retries, the failure is logged and that submission gets no report. A redelivery of the same event id would be
  processed again.
- `404` or `410` on the submission (deleted since): dropped quietly.
- Core settings unreachable: the defaults apply (no limits), and the report is still written.
- `403` on the report (an administrator withheld `reports:write`): logged as an error.
- An event with a missing or malformed submission id is ignored.
- A repeated delivery of one event id is handled once; the same submission under a new event id gives the same report
  under the same key.
- An event with a bad signature or a stale timestamp is refused with `401` and nothing is read.

## Privacy

The report holds numbers and a fixed-form sentence. It never holds a word the student wrote, a name, or an address. The
logs hold event and submission ids only. The plugin never sees an email address and keeps no data of its own beyond the
SDK's memory of recent event ids.
