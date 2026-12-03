"""Measure committed source and first-parent churn for the structural recheck."""

import io
import re
import tokenize
from collections import Counter
from dataclasses import dataclass

from .collector import CHURN_WINDOW
from .sources import git, valid_path

IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")


@dataclass(frozen=True)
class Function:
    name: str
    body: tuple[str, ...]
    calls: Counter


@dataclass(frozen=True)
class Blob:
    complexity: int
    lines: tuple[str, ...]
    functions: dict[str, Function]


def blocks(lines, size):
    return Counter(zip(*(lines[offset:] for offset in range(size))))


def significant(text):
    return tuple(line for raw in text.splitlines()
                 if len(line := " ".join(raw.split())) >= 8 and not line.startswith(("#", "//", "/*", "*")))


def inspect_blob(analyze, path, raw):
    if raw is None or b"\0" in raw:
        return None
    import lizard

    try:
        encoding = tokenize.detect_encoding(io.BytesIO(raw).readline)[0] if path.endswith(".py") else "utf-8-sig"
        text = raw.decode(encoding)
    except (UnicodeError, SyntaxError, LookupError):
        return None
    results = analyze(path, text).function_list
    lines = text.splitlines(keepends=True)
    reader = lizard.get_reader_for(path) or lizard.CLikeReader
    occurrences = Counter(item.name for item in results)
    functions = {}
    for item in results:
        name = item.name.rsplit("::", 1)[-1]
        if occurrences[item.name] != 1 or not IDENTIFIER.fullmatch(name):
            continue
        body = "".join(lines[item.start_line:item.end_line])
        tokens = [token for token in reader.generate_tokens(body)
                  if token.strip() and not token.startswith(("#", "//", "/*"))]
        calls = Counter(left for left, right in zip(tokens, tokens[1:])
                        if right == "(" and IDENTIFIER.fullmatch(left))
        functions[item.name] = Function(name, significant(body), calls)
    return Blob(max((item.cyclomatic_complexity for item in results), default=0), significant(text), functions)


def git_churn_observation(repo, revision):
    options = ("diff-tree", "--root", "-r", "--no-commit-id", "--no-renames", "--no-ext-diff",
               "--no-textconv", "--diff-merges=first-parent")
    raw = git(repo, *options, "--raw", "--abbrev=64", "-z", revision, "--").split(b"\0")
    changed = set()
    deleted = set()
    for meta, name in zip(raw[::2], raw[1::2]):
        path = name.decode("utf-8", errors="surrogateescape")
        if not valid_path(path) or repo.language(path) is None:
            continue
        changed.add(path)
        if meta.split()[-1] in (b"D", b"T"):
            deleted.add(path)
    lines = {}
    for row in git(repo, *options, "--numstat", "-z", revision, "--").split(b"\0"):
        if row:
            added, removed, name = row.split(b"\t", 2)
            path = name.decode("utf-8", errors="surrogateescape")
            if path in changed and added != b"-":
                lines[path] = int(added) + int(removed)
    return {"revision": revision, "changes": {path: {"lines": count} for path, count in lines.items()},
            "deleted": sorted(deleted)}


def function_changes(before, after):
    old = {(path, name): entry for path, blob in before.items() for name, entry in blob.functions.items()}
    new = {(path, name): entry for path, blob in after.items() for name, entry in blob.functions.items()}
    existing = [(key, old[key], new[key]) for key in sorted(old.keys() & new.keys())]
    return old, new, existing


def movement(before, after, helpers):
    """Find names whose call and at least two body lines moved in opposite directions."""
    removed = blocks(before.body, 2) - blocks(after.body, 2)
    return sorted({helper.name for helper in helpers
                   if after.calls[helper.name] > before.calls[helper.name] and removed & blocks(helper.body, 2)})


def churn_at(observations):
    result = Counter()
    deleted = set()
    for entry in reversed(observations[-CHURN_WINDOW:]):
        deleted.update(entry["deleted"])
        for path, change in entry["changes"].items():
            if path not in deleted:
                result[path] += change["lines"]
    return dict(result)
