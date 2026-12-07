"""Finding repositories in a submission: pure, no I/O."""

import importlib
import time

import pytest

extract = importlib.import_module("github-repo-check.extract")
find, extract_repos, RepoRef = extract.find_in_text, extract.extract_repos, extract.RepoRef


def fulls(text):
    return [r.full for r in find(text)]


@pytest.mark.parametrize("text, expected", [
    ("https://github.com/alice/todo-app", ["alice/todo-app"]),
    ("http://github.com/alice/todo-app", ["alice/todo-app"]),
    ("github.com/alice/todo-app", ["alice/todo-app"]),
    ("www.github.com/alice/todo-app", ["alice/todo-app"]),
    ("https://www.github.com/alice/todo-app/", ["alice/todo-app"]),
    ("https://github.com/alice/todo-app.git", ["alice/todo-app"]),
    ("git@github.com:alice/todo-app.git", ["alice/todo-app"]),
    ("my repo is https://github.com/alice/todo-app.", ["alice/todo-app"]),  # sentence end
    ("(https://github.com/alice/todo-app), see", ["alice/todo-app"]),
    ("https://github.com/alice/todo-app/tree/main/src?tab=x#readme", ["alice/todo-app"]),
    ("https://github.com/alice/todo-app/pull/3", ["alice/todo-app"]),
    ("https://GitHub.com/Alice/Todo-App", ["Alice/Todo-App"]),
    ("https://github.com/alice/.github", ["alice/.github"]),
    ("https://github.com/a-b/c_d.e", ["a-b/c_d.e"]),
    ("https://github.com/alice/x https://github.com/bob/y", ["alice/x", "bob/y"]),
])
def test_what_is_found(text, expected):
    assert fulls(text) == expected


@pytest.mark.parametrize("text", [
    "",
    "no link here",
    "https://github.com/alice",  # a profile, not a repository
    "https://github.com/",
    "https://github.com/features/copilot",  # a page of the site
    "https://github.com/orgs/acme/people",
    "https://github.com/settings/profile",
    "https://notgithub.com/alice/app",
    "https://gist.github.com/alice/abcdef",
    "https://github.com.evil.example/alice/app",
    "https://example.com/github.com-clone/app",
    "https://gitlab.com/alice/app",
    "https://github.com/-alice/app",  # an account cannot start with a hyphen
    "https://github.com/alice/..",
    "https://github.com/alice/.",
    "https://github.com/" + "a" * 40 + "/app",  # an account has at most 39 characters
])
def test_what_is_not_found(text):
    assert fulls(text) == []


def test_the_same_repository_in_any_case_or_form_is_found_once_in_order_of_appearance():
    text = ("github.com/Alice/App and https://github.com/alice/app.git and git@github.com:ALICE/APP "
            "then github.com/bob/other")
    assert [r.full for r in find(text)] == ["Alice/App", "bob/other"]
    assert RepoRef("Alice", "App").key == "alice/app"


def test_a_repository_name_may_be_dashes_dots_and_digits_but_not_a_path():
    assert fulls("github.com/alice/a.b-c_d9/x/y") == ["alice/a.b-c_d9"]


def test_a_name_longer_than_a_repository_may_be_is_cut_at_100_characters():
    assert find("github.com/alice/" + "r" * 150)[0].name == "r" * 100


def block_document(*blocks):
    return {"v": 1, "blocks": list(blocks)}


def paragraph(*runs, id="p1"):
    return {"type": "paragraph", "id": id, "content": list(runs)}


def run(text, **styles):
    return {"type": "text", "text": text} | ({"styles": styles} if styles else {})


def test_the_real_block_document_is_read_and_ids_and_types_are_not_text():
    doc = block_document(
        {"type": "heading", "id": "h-github.com/x/y", "props": {"level": 1}, "content": [run("My project")]},
        paragraph(run("Code: github.com/alice/app")),
    )
    assert [r.full for r in extract_repos(doc)] == ["alice/app"]


def test_an_address_split_over_styled_runs_is_joined():
    doc = block_document(paragraph(run("github.com/alice/", bold=True), run("app", italic=True)))
    assert [r.full for r in extract_repos(doc)] == ["alice/app"]


def test_a_link_counts_by_its_href_and_by_its_text():
    link = {"type": "link", "href": "https://github.com/alice/app", "content": [run("click here")]}
    typed = {"type": "link", "href": "https://example.com", "content": [run("github.com/bob/other")]}
    doc = block_document(paragraph(run("see "), link, run(" and "), typed))
    assert [r.full for r in extract_repos(doc)] == ["alice/app", "bob/other"]


def test_nested_list_items_tables_and_code_are_read():
    doc = block_document(
        {"type": "bulleted_list_item", "id": "a", "content": [run("parent")], "children": [
            {"type": "numbered_list_item", "id": "b", "content": [run("github.com/a/one")]}]},
        {"type": "table", "id": "t", "props": {"header_row": False, "rows": [[[run("x")], [run("github.com/a/two")]]]}},
        {"type": "code", "id": "c", "props": {"language": "bash", "source": "git clone https://github.com/a/three.git"}},
    )
    assert [r.full for r in extract_repos(doc)] == ["a/one", "a/two", "a/three"]


def test_other_kinds_of_content_are_read_too():
    assert [r.full for r in extract_repos({"answers": {"q1": "my repo: github.com/a/quiz"}})] == ["a/quiz"]
    assert [r.full for r in extract_repos({"files": [{"name": "x.zip"}], "comment": "github.com/a/file"})] == ["a/file"]


def test_the_shape_the_fake_core_builds_works_as_well():
    doc = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "github.com/a/old"}]}]}
    assert [r.full for r in extract_repos(doc)] == ["a/old"]


@pytest.mark.parametrize("content", [None, 5, "", [], {}, {"v": 1, "blocks": []}, {"blocks": [None, 3, [], {"content": 4}]},
                                     {"type": "link", "href": 7, "content": "x"}, [{"type": "link"}]])
def test_odd_documents_give_nothing_and_do_not_raise(content):
    assert extract_repos(content) == []


def test_a_bare_string_is_text_too():
    assert [r.full for r in extract_repos("github.com/a/b")] == ["a/b"]


def test_cyrillic_text_around_an_address():
    doc = block_document(paragraph(run("Мій проєкт: github.com/olena-s/курсова — готово. Дякую!")))
    # `курсова` is not a valid repository name on GitHub (ASCII only): the address ends where the letters do.
    assert extract_repos(doc) == []
    doc = block_document(paragraph(run("Репозиторій https://github.com/olena-s/kursova, дедлайн сьогодні")))
    assert [r.full for r in extract_repos(doc)] == ["olena-s/kursova"]


def test_a_huge_document_is_bounded_in_count_and_time():
    runs = [run(f"github.com/u{i}/r{i} ") for i in range(5000)]
    started = time.perf_counter()
    found = extract_repos(block_document(paragraph(*runs)))
    assert len(found) == extract.MAX_FOUND == 100
    assert found[0].full == "u0/r0"
    big = block_document(*[paragraph(run("lorem ipsum " * 200), id=f"p{i}") for i in range(3000)])
    assert extract_repos(big) == []
    assert time.perf_counter() - started < 5


def test_a_very_deep_document_does_not_hit_the_recursion_limit():
    node = {"type": "bulleted_list_item", "id": "x", "content": [run("github.com/deep/repo")], "children": []}
    for _ in range(5000):
        node = {"type": "bulleted_list_item", "id": "x", "content": [run("level")], "children": [node]}
    assert extract_repos(block_document(node)) == []  # deeper than the limit: ignored, not a crash


def test_text_after_the_scan_budget_is_not_read():
    filler = "x" * 1_000_000
    doc = block_document(paragraph(run(filler)), paragraph(run(filler)), paragraph(run(filler)),
                         paragraph(run("github.com/late/one")))
    assert extract_repos(doc) == []
