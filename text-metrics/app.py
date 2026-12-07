"""text-metrics: when a student submits a text, write the staff a report with its length (words, characters, reading
time) and a warning if the word count is outside the limits the course set. Counting is in `metrics.py`."""

from uuid import UUID

from vumlo_plugins import Gone, NotFound, Plugin, setting

from .metrics import DEFAULT_WPM, MAX_WPM, MIN_WPM, describe, document_text, measure, read_settings

REPORT_KEY = "text-metrics"  # one report per submission under this key: a rerun replaces it

plugin = Plugin(
    "text-metrics", "1.0.0",
    scopes=["submissions:read", "reports:write", "settings:read"],
    settings={
        "min_words": setting("number", default=0, minimum=0, scope="course",
                             description="Warn when a text has fewer words. 0 means no minimum."),
        "max_words": setting("number", default=0, minimum=0, scope="course",
                             description="Warn when a text has more words. 0 means no maximum."),
        "words_per_minute": setting("number", default=DEFAULT_WPM, minimum=MIN_WPM, maximum=MAX_WPM, scope="course",
                                    description="Reading speed used for the reading time."),
    },
)


@plugin.on("submission.submitted")
async def submitted(event):
    submission_id = event.data.get("submission_id")
    if not _is_uuid(submission_id):
        plugin.log.warning("event without a usable submission id", event_id=event.id)
        return
    try:
        submission = await plugin.client.submission(submission_id)
    except (NotFound, Gone):  # withdrawn or deleted since the event: nothing to measure, nothing to retry
        plugin.log.info("submission is gone", submission_id=submission_id)
        return
    text = document_text(submission.get("content"))
    if text is None:  # a quiz, a form or a file upload
        plugin.log.info("not a text submission", submission_id=submission_id)
        return
    settings = read_settings(await plugin.config.get(submission["course_id"]))
    report = plugin.report(**describe(measure(text, settings.words_per_minute), settings))
    await plugin.client.reports.put("submission", submission["id"], REPORT_KEY, report)


def _is_uuid(value) -> bool:
    try:
        UUID(value)
    except (TypeError, ValueError, AttributeError):
        return False
    return True


app = plugin.app  # uvicorn text-metrics.app:app
