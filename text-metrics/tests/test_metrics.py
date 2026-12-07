"""The pure computation: text out of a block document, counting, judging. No core, no network."""

import itertools
import time

import pytest


def run(text):
    return {"type": "text", "text": text}


_ids = itertools.count(1)


def block(kind, *runs, **extra):
    return {"id": f"b{next(_ids)}", "type": kind, "content": list(runs), **extra}


def doc(*blocks):
    return {"v": 1, "blocks": list(blocks)}


# ---- document_text: mirrors the core's plain_text ----------------------------------------------------------------


def test_text_is_one_block_per_line_children_right_after_their_parent(metrics):
    content = doc(
        block("heading", run("Title"), props={"level": 1}),
        block("paragraph", run("First "), run("part")),
        block("bulleted_list_item", run("outer"), children=[
            block("numbered_list_item", run("inner"), children=[block("paragraph", run("deepest"))]),
        ]),
        block("quote", run("last")),
    )
    assert metrics.document_text(content) == "Title\nFirst part\nouter\ninner\ndeepest\nlast"


def test_links_and_inline_math_count_as_their_text_and_source(metrics):
    content = doc(block("paragraph", run("see "), {"type": "link", "href": "https://x.test", "content": [run("this page")]},
                        run(" and "), {"type": "math", "source": "x^2"}))
    assert metrics.document_text(content) == "see this page and x^2"


def test_code_math_mermaid_image_table_are_taken_like_the_core_does(metrics):
    content = doc(
        {"id": "c", "type": "code", "props": {"language": "python", "source": "print(1)"}},
        {"id": "m", "type": "math", "props": {"source": "a+b"}},
        {"id": "d", "type": "mermaid", "props": {"source": "graph TD"}},
        {"id": "i", "type": "image", "props": {"file_id": "x", "alt": "a cat", "caption": "Figure 1"}},
        {"id": "i2", "type": "image", "props": {"file_id": "x"}},
        {"id": "t", "type": "table", "props": {"header_row": True, "rows": [[[run("a")], [run("b")]], [[run("c")], [run("d")]]]}},
    )
    assert metrics.document_text(content) == "print(1)\na+b\ngraph TD\na cat\nFigure 1\na\tb\nc\td"


def test_divider_video_file_give_nothing(metrics):
    content = doc({"id": "1", "type": "divider"}, {"id": "2", "type": "video", "props": {"provider": "youtube", "video_id": "x"}},
                  {"id": "3", "type": "file", "props": {"file_id": "x"}}, block("paragraph", run("only this")))
    assert metrics.document_text(content) == "only this"


@pytest.mark.parametrize("content", [
    {"answers": {"q1": "a"}},                 # quiz or form
    {"files": [{"id": "f"}], "comment": "hi"},  # file upload
    {"v": 1},                                 # no blocks
    {"v": 1, "blocks": "text"},
    None, [], "text", 7,
])
def test_a_submission_that_is_not_a_block_document_has_no_text(metrics, content):
    assert metrics.document_text(content) is None


def test_an_empty_document_is_empty_text_not_none(metrics):
    assert metrics.document_text(doc()) == ""


def test_malformed_pieces_are_skipped_not_fatal(metrics):
    content = doc("junk", None, 5, block("paragraph", run("kept")), {"type": "paragraph", "content": "oops"},
                  {"type": "paragraph", "content": [None, 3, {"type": "text", "text": 9}, {"type": "link", "content": "x"}]},
                  {"type": "table", "props": {"rows": ["bad", [["bad cell"], [run("ok")]]]}},
                  {"type": "image", "props": "bad"}, {"type": "code", "props": {"source": 3}})
    text = metrics.document_text(content)
    assert "kept" in text and "ok" in text


def test_hostile_nesting_is_cut_off_without_a_recursion_error(metrics):
    node = block("paragraph", run("bottom"))
    for _ in range(5000):
        node = block("bulleted_list_item", run("x"), children=[node])
    text = metrics.document_text(doc(node))
    assert text is not None and "bottom" not in text  # cut at MAX_NESTING levels


def test_unknown_future_block_with_inline_content_still_counts(metrics):
    assert metrics.document_text(doc(block("callout", run("note")))) == "note"


# ---- measure ------------------------------------------------------------------------------------------------------


def test_english_counts(metrics):
    m = metrics.measure("Hello brave new world")
    assert (m.words, m.characters, m.characters_no_spaces) == (4, 21, 18)
    assert m.reading_seconds == 2  # 4 words at 200 a minute is 1.2 s, rounded up
    assert m.reading_minutes == 1  # any text takes at least a minute


def test_empty_text_has_no_words_and_no_reading_time(metrics):
    m = metrics.measure("")
    assert (m.words, m.characters, m.characters_no_spaces, m.reading_seconds, m.reading_minutes) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize("text", ["   \n\t  ", "- — -", "... !!! ???", "  "])
def test_whitespace_and_punctuation_alone_are_no_words(metrics, text):
    assert metrics.measure(text).words == 0


def test_cyrillic_words_apostrophes_and_hyphens(metrics):
    m = metrics.measure("Зв'язок між «Києвом» і Львовом — по-перше, важливий.")
    # зв'язок, між, «києвом», і, львовом, по-перше, важливий (the dash alone is not a word)
    assert m.words == 7


def test_a_decomposed_letter_is_one_character(metrics):
    composed, decomposed = "й", "й"
    assert metrics.measure(decomposed).characters == metrics.measure(composed).characters == 1


def test_newlines_between_blocks_are_not_characters_but_separate_words(metrics):
    m = metrics.measure("one\ntwo")
    assert (m.words, m.characters, m.characters_no_spaces) == (2, 6, 6)


def test_emoji_and_digits(metrics):
    assert metrics.measure("2026 😀 ok").words == 2  # an emoji alone is not alphanumeric


def test_reading_time_follows_the_speed_and_rounds_minutes_up(metrics):
    text = " ".join(["word"] * 401)
    assert metrics.measure(text, 200).reading_seconds == 121
    assert metrics.measure(text, 200).reading_minutes == 3  # 2.005 min rounds up
    assert metrics.measure(text, 400).reading_minutes == 2
    assert metrics.measure(text, 1000).reading_minutes == 1


def test_huge_input_is_linear_and_quick(metrics):
    text = ("слово " * 100_000) + ("-" * 500_000)  # 1.1 MB: words, then a long run without any letter
    started = time.perf_counter()
    m = metrics.measure(text)
    assert m.words == 100_000
    assert time.perf_counter() - started < 3


# ---- settings -----------------------------------------------------------------------------------------------------


def test_defaults_when_nothing_is_set(metrics):
    assert metrics.read_settings({}) == metrics.Settings(0, 0, 200)


@pytest.mark.parametrize("values, expected", [
    ({"min_words": 100.9, "max_words": 500, "words_per_minute": 250.0}, (100, 500, 250)),
    ({"min_words": -5, "max_words": True, "words_per_minute": 10}, (0, 0, 200)),      # out of range, bool: defaults
    ({"min_words": "100", "max_words": None, "words_per_minute": 5000}, (0, 0, 200)),
    ({"min_words": float("inf"), "max_words": float("nan")}, (0, 0, 200)),
])
def test_settings_that_are_not_usable_fall_back_to_the_defaults(metrics, values, expected):
    s = metrics.read_settings(values)
    assert (s.min_words, s.max_words, s.words_per_minute) == expected


# ---- judge --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("words, low, high, level, reason", [
    (0, 0, 0, "warn", "no text found"),               # empty is always a warning
    (0, 50, 100, "warn", "no text found"),
    (10, 0, 0, "info", None),                          # no limits
    (49, 50, 100, "warn", "1 below the minimum of 50"),
    (50, 50, 100, "ok", None),                         # the limits themselves are inside
    (100, 50, 100, "ok", None),
    (101, 50, 100, "warn", "1 above the maximum of 100"),
    (30, 50, 0, "warn", "20 below the minimum of 50"),  # only a minimum
    (5000, 50, 0, "ok", None),
    (500, 0, 100, "warn", "400 above the maximum of 100"),  # only a maximum
    (7, 0, 100, "ok", None),
    (1, 1, 1, "ok", None),                             # min == max
    (2, 1, 1, "warn", "1 above the maximum of 1"),
])
def test_judge(metrics, words, low, high, level, reason):
    v = metrics.judge(words, metrics.Settings(low, high))
    assert (v.level, v.reason) == (level, reason)


def test_contradictory_limits_are_not_applied(metrics):
    s = metrics.Settings(min_words=500, max_words=100)
    assert s.contradictory
    assert metrics.judge(300, s) == metrics.Verdict("info", None)
    assert any(label == "Limits" for label, _ in metrics.describe(metrics.measure("a b c"), s)["facts"])


# ---- describe -----------------------------------------------------------------------------------------------------


def test_describe_in_range(metrics):
    out = metrics.describe(metrics.measure("one two three"), metrics.Settings(2, 10))
    assert out["level"] == "ok"
    assert out["summary"] == "3 words, 13 characters (about 1 min to read)"
    facts = dict(out["facts"])
    assert facts["Words"] == 3 and facts["Minimum words"] == 2 and facts["Maximum words"] == 10
    assert out["data"]["words"] == 3 and out["data"]["max_words"] == 10


def test_describe_outside_and_empty(metrics):
    assert metrics.describe(metrics.measure("a b"), metrics.Settings(5, 0))["summary"] == \
        "2 words, 3 below the minimum of 5 (about 1 min to read)"
    empty = metrics.describe(metrics.measure(""), metrics.Settings())
    assert (empty["level"], empty["summary"]) == ("warn", "No text found in this submission")
    assert dict(empty["facts"])["Reading time"] == "0 min"


def test_describe_never_holds_the_text(metrics):
    secret = "confidential-sentence-xyz"
    out = metrics.describe(metrics.measure(f"{secret} and more"), metrics.Settings())
    assert secret not in repr(out)
