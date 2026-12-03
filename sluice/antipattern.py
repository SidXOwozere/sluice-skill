"""Shortlist Git changes before scheduling a full Lizard and Sonar delta window."""

import argparse
import io
import re
import subprocess
import tokenize
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .collector import CHURN_WINDOW
from .lizard_scan import read_blob
from .sources import SHA, configurations, git, git_environment, history, snapshot, valid_path
from .store import canonical

COMPLEXITY_RISE = 3
SONAR_HOTSPOT_RISE = 5_000
LIZARD_HOTSPOT_PROXY = 500
POLICY = "antipattern-shortlist-v1"
IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")


@dataclass(frozen=True)
class Function:
    name: str
    complexity: int
    nesting: int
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
        functions[item.name] = Function(name, item.cyclomatic_complexity, item.max_nesting_depth,
                                        significant(body), calls)
    return Blob(max((item.cyclomatic_complexity for item in results), default=0), significant(text), functions)


def comparable_sonar(old, new, path):
    if (old and new and old["scanner"] == new["scanner"] == "sonarqube"
            and old["profile"] == new["profile"] and path in old["files"] and path in new["files"]):
        return old["files"][path], new["files"][path]
    return None


def git_delta(repo, revision):
    options = ("diff-tree", "--root", "-r", "--no-commit-id", "--no-renames", "--no-ext-diff",
               "--no-textconv", "--diff-merges=first-parent")
    raw = git(repo, *options, "--raw", "--abbrev=64", "-z", revision, "--").split(b"\0")
    changed = {}
    deleted = set()
    for meta, name in zip(raw[::2], raw[1::2]):
        old_mode, new_mode, before, after, status = meta.lstrip(b":").split()
        path = name.decode("utf-8", errors="surrogateescape")
        if not valid_path(path) or repo.language(path) is None:
            continue
        valid_modes = (b"100644", b"100755")
        changed[path] = (before if old_mode in valid_modes else None, after if new_mode in valid_modes else None)
        if status in (b"D", b"T"):
            deleted.add(path)
    lines = {}
    for row in git(repo, *options, "--numstat", "-z", revision, "--").split(b"\0"):
        if row:
            added, removed, name = row.split(b"\t", 2)
            path = name.decode("utf-8", errors="surrogateescape")
            if path in changed and added != b"-":
                lines[path] = int(added) + int(removed)
    return changed, {"revision": revision, "changes": {path: {"lines": count} for path, count in lines.items()},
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


def classify(before, after, churn, next_churn, old_sonar=None, new_sonar=None):
    old, new, existing = function_changes(before, after)
    old_names, new_names = {item.name for item in old.values()}, {item.name for item in new.values()}
    new_helpers = [new[key] for key in new.keys() - old.keys() if new[key].name not in old_names]
    removed = [old[key] for key in old.keys() - new.keys() if old[key].name not in new_names]
    shared = [helper for helper in removed
              if sum(item.calls[helper.name] > 0 for item in old.values()) >= 2]
    extracted = {key: hits for key, prior, current in existing if (hits := movement(prior, current, new_helpers))}
    ranks = sorted((value for value in churn.values() if value), reverse=True)
    quartile = ranks[(len(ranks) - 1) // 4] if ranks else None
    matches = []

    def match(path, rule, **details):
        matches.append({"path": path, "rule": rule, **details})

    for path in sorted(before.keys() & after.keys()):
        prior, current = before[path], after[path]
        complexity = current.complexity - prior.complexity
        if complexity >= COMPLEXITY_RISE and not extracted:
            match(path, "complexity-without-extraction", delta=complexity)
        sonar = comparable_sonar(old_sonar, new_sonar, path)
        if sonar:
            old_obs, new_obs = sonar
            delta = next_churn.get(path, 0) * new_obs["complexity"] - churn.get(path, 0) * old_obs["complexity"]
            if delta > SONAR_HOTSPOT_RISE and old_obs["issues"] == new_obs["issues"]:
                match(path, "hotspot-with-unchanged-sonar", delta=delta, status="cached-sonar")
        else:
            delta = next_churn.get(path, 0) * current.complexity - churn.get(path, 0) * prior.complexity
            if delta > LIZARD_HOTSPOT_PROXY:
                match(path, "hotspot-with-unchanged-sonar", delta=delta, status="lizard-shortlist-only")
        if quartile and churn.get(path, 0) >= quartile:
            previous_blocks, current_blocks = blocks(prior.lines, 4), blocks(current.lines, 4)
            increase = sum(current_blocks[block] > 1 for block in current_blocks - previous_blocks)
            if increase:
                match(path, "new-repeated-block-in-churn-quartile", blocks=increase, churn=churn[path])

    for key, prior, current in existing:
        path, name = key
        complexity, nesting = current.complexity - prior.complexity, current.nesting - prior.nesting
        if key not in extracted and (complexity > 0 or nesting > 0):
            match(path, "existing-function-grew", function=name, complexity=complexity, nesting=nesting)
        if complexity > 0:
            helpers = movement(current, prior, shared)
            if helpers:
                match(path, "shared-helper-inlined", function=name, helpers=helpers, complexity=complexity)
    return matches


def churn_at(observations):
    result = Counter()
    deleted = set()
    for entry in reversed(observations[-CHURN_WINDOW:]):
        deleted.update(entry["deleted"])
        for path, change in entry["changes"].items():
            if path not in deleted:
                result[path] += change["lines"]
    return dict(result)


class Filter:
    def __init__(self, repo, batch, sonar_roots):
        import lizard

        self.repo = repo
        self.batch = batch
        self.sonar_roots = sonar_roots
        self.analyze = lizard.FileAnalyzer(lizard.get_extensions(["nd"])).analyze_source_code
        self.blobs = {}
        self.git_deltas = {}
        self.sonar_captures = {}

    def git_delta(self, revision):
        if revision not in self.git_deltas:
            self.git_deltas[revision] = git_delta(self.repo, revision)
        return self.git_deltas[revision]

    def sonar(self, before, after):
        for root in self.sonar_roots:
            series = root / self.repo.id
            for revision in (before, after):
                key = series, revision
                if key not in self.sonar_captures:
                    self.sonar_captures[key] = snapshot(series / f"{revision}.json", revision)
            old, new = (self.sonar_captures[(series, revision)] for revision in (before, after))
            if old and new and old["scanner"] == new["scanner"] == "sonarqube" and old["profile"] == new["profile"]:
                return old, new
        return None, None

    def inspect(self, revision, chain, position):
        parents = chain[max(0, position - CHURN_WINDOW):position]
        changed, current = self.git_delta(revision)
        observations = [self.git_delta(sha)[1] for sha in parents]
        before, after = {}, {}
        for path, pair in sorted(changed.items()):
            for dest, oid in zip((before, after), pair):
                if oid is None:
                    continue
                key = Path(path).suffix, oid
                if key not in self.blobs:
                    self.blobs[key] = inspect_blob(self.analyze, path, read_blob(self.batch, oid))
                if self.blobs[key] is not None:
                    dest[path] = self.blobs[key]
        previous = chain[position - 1] if position else None
        scans = self.sonar(previous, revision) if previous else (None, None)
        matches = classify(before, after, churn_at(observations), churn_at(observations + [current]), *scans)
        return {"repo": self.repo.id, "revision": revision, "before": previous,
                "followups": chain[position + 1:position + 1 + self.repo.followup],
                "scoped_paths_changed": len(changed), "comparable_paths": len(before.keys() & after.keys()),
                "matches": matches}


def run(repo, chain, positions, sonar_roots):
    with subprocess.Popen(["git", "-C", str(repo.path), "cat-file", "--batch"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, env=git_environment()) as batch:
        detector = Filter(repo, batch, sonar_roots)
        try:
            for position in positions:
                yield detector.inspect(chain[position], chain, position)
        finally:
            batch.stdin.close()
        if batch.wait():
            raise ValueError(f"Git blob reader failed for {repo.id}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--sonar-root", type=Path, action="append", default=[])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--window", type=int, help="Recent commits per repo, reserving two later commits for follow-up")
    group.add_argument("--commit", help="Full commit SHA. Requires --repo")
    parser.add_argument("--repo")
    args = parser.parse_args()
    repos = [repo for repo in configurations(args.config) if args.repo in (None, repo.id)]
    if not repos or (args.commit and (not args.repo or not SHA.fullmatch(args.commit))):
        parser.error("Select a configured repo and provide a full commit SHA")
    if args.window is not None and args.window < 1:
        parser.error("--window must be positive")
    for repo in repos:
        if args.commit:
            chain = git(repo, "rev-list", "--first-parent", "--reverse", "-n", str(CHURN_WINDOW + 1),
                        args.commit, "--").decode().splitlines()
            positions = [len(chain) - 1]
        else:
            chain = history(repo)
            end = len(chain) - repo.followup
            positions = range(max(CHURN_WINDOW, end - args.window), end)
        for row in run(repo, chain, positions, args.sonar_root):
            print(canonical({"policy": POLICY, **row}), flush=True)


if __name__ == "__main__":
    main()
