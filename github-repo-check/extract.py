"""Finding GitHub repositories in a submission. Pure: a JSON document in, a list of `RepoRef` out.

A submission's `content` is a block document (`{"v": 1, "blocks": [...]}`) for a text assignment, `{"answers": {...}}`
for a quiz or a form, `{"files": [...], "comment": ...}` for a file. Rather than know every shape, the walk below
turns any JSON into lines of text: the inline runs of one block become one line (so `github.com/a/` in bold followed
by `b` is still `github.com/a/b`), and a link's `href` is added next to its text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

MAX_SCANNED_CHARS = 2_000_000  # a submission is at most a few hundred KiB; beyond this we stop reading
MAX_FOUND = 100  # repositories remembered before the rest is ignored
MAX_DEPTH = 64  # the core limits nesting itself; this keeps a hostile document from reaching the recursion limit
INLINE_TYPES = {"text", "link", "math"}

# `github.com/<owner>/<repo>` with or without a scheme, `www.`, or the ssh form `git@github.com:<owner>/<repo>.git`.
# The look-behind keeps `notgithub.com/a/b` and `gist.github.com/a/b` out; `github.com.evil.com/a/b` has no `/` or `:`
# after `github.com`.
REPO_RE = re.compile(
    r"(?<![\w.-])(?:https?://)?(?:www\.)?github\.com[/:]"
    r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/([A-Za-z0-9._-]{1,100})",
    re.IGNORECASE | re.ASCII,  # ASCII: the Kelvin sign and the long s must not pass for `k` and `s`
)
# First path segments of github.com that are pages of the site, not accounts.
RESERVED_OWNERS = frozenset(
    "about apps codespaces collections contact customer-stories dashboard enterprise explore features gist git-guides "
    "issues join login logout marketplace new notifications orgs organizations pricing pulls readme search security "
    "settings site sponsors stars topics trending users watching".split()
)


@dataclass(frozen=True)
class RepoRef:
    owner: str
    name: str

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        return self.full.lower()  # GitHub names are case-insensitive


def _runs(items: list[Any]) -> str:
    """One line from inline runs: text joined without a gap, a link as its text, then its address."""
    parts: list[str] = []
    for item in items:
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        elif kind == "link":
            inner = item.get("content")
            if isinstance(inner, list):
                parts.append("".join(r["text"] for r in inner if isinstance(r, dict) and isinstance(r.get("text"), str)))
            if isinstance(item.get("href"), str):
                parts.append(f" {item['href']} ")
        elif kind == "math" and isinstance(item.get("source"), str):
            parts.append(f" {item['source']} ")
    return "".join(parts)


def lines_of(node: Any, depth: int = 0) -> list[str]:
    """Every piece of text in a JSON value, one string per line. Keys named `id` and `type` are skipped."""
    if depth > MAX_DEPTH:
        return []
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        if node and all(isinstance(i, dict) and i.get("type") in INLINE_TYPES for i in node):
            return [_runs(node)]
        return [line for item in node for line in lines_of(item, depth + 1)]
    if isinstance(node, dict):
        return [line for key, value in node.items() if key not in ("id", "type")
                for line in lines_of(value, depth + 1)]
    return []


def _clean_name(name: str) -> str | None:
    name = name.rstrip(".")  # the full stop that ends a sentence
    if name.lower().endswith(".git"):
        name = name[:-4]
    name = name.rstrip(".")
    return None if name in ("", ".", "..") else name


def find_in_text(text: str) -> list[RepoRef]:
    found: dict[str, RepoRef] = {}
    for match in REPO_RE.finditer(text):
        owner, name = match.group(1), _clean_name(match.group(2))
        if name is None or owner.lower() in RESERVED_OWNERS:
            continue
        ref = RepoRef(owner, name)
        found.setdefault(ref.key, ref)
        if len(found) >= MAX_FOUND:
            break
    return list(found.values())


def extract_repos(content: Any) -> list[RepoRef]:
    """The distinct repositories named in a submission, in order of first appearance, at most `MAX_FOUND`."""
    budget, found = MAX_SCANNED_CHARS, {}
    for line in lines_of(content):
        if budget <= 0 or len(found) >= MAX_FOUND:
            break
        line = line[:budget]
        budget -= len(line) + 1
        for ref in find_in_text(line):
            found.setdefault(ref.key, ref)
    return list(found.values())[:MAX_FOUND]
