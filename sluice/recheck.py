"""Independently remeasure and check a staged tree or immutable CI commit."""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .collector import CHURN_WINDOW
from .lizard_scan import DEFAULT_LANGUAGES, analyzer_suffix, read_blob
from .patch_gate import DELTAS, measure_row, valid_approval
from .recheck_metrics import blocks, churn_at, function_changes, git_churn_observation, inspect_blob, movement
from .sources import Repo, configurations, git, git_environment, snapshot, unique_keys, valid_path
from .store import canonical

TRAILER = "Sluice-Override"


def commit_id(repo, ref):
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()


def git_input(repo, args, data=None, *, active_index=False):
    env = git_environment()
    if active_index and "GIT_INDEX_FILE" in os.environ:
        env["GIT_INDEX_FILE"] = os.environ["GIT_INDEX_FILE"]
    result = subprocess.run(["git", "-C", str(repo.path), *args], input=data, env=env,
                            capture_output=True, timeout=90, check=False)
    if result.returncode:
        raise ValueError(f"Git {args[-1]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def git_blob(repo, revision, path):
    tree = git(repo, "ls-tree", "--full-tree", "-z", revision, "--", f":(literal){path}")
    if not tree:
        return None
    metadata, _ = tree.split(b"\t", 1)
    mode, kind, oid = metadata.split()
    if mode not in (b"100644", b"100755") or kind != b"blob":
        raise ValueError(f"{path} is not a regular source file")
    return oid


def changed_sources(repo, base, tree):
    flags = ("--no-renames", "--no-ext-diff", "--no-textconv", "--no-relative", "--numstat", "-z")
    delta = git(repo, "diff-tree", "-r", "--no-commit-id", *flags, base, tree, "--")
    changes = {}
    for entry in delta.split(b"\0"):
        if not entry:
            continue
        added, removed, raw_path = entry.split(b"\t", 2)
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if repo.language(path) is None:
            continue
        if not valid_path(path) or added == b"-" or removed == b"-":
            raise ValueError(f"Cannot measure changed source path {path!r}")
        changes[path] = {"lines": int(added) + int(removed)}
    return changes


def base_observations(repo, base):
    revisions = git(repo, "rev-list", "--first-parent", "--reverse",
                    "-n", str(CHURN_WINDOW + 1), base, "--").decode().splitlines()
    if len(revisions) <= CHURN_WINDOW and git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true":
        raise ValueError("Shallow history does not cover the 20-commit churn window and its parent")
    return [git_churn_observation(repo, sha) for sha in revisions[-CHURN_WINDOW:]]


def scan_sources(repo, base, tree, changes):
    import lizard

    analyze = lizard.analyze_file.analyze_source_code
    before, after = {}, {}
    with subprocess.Popen(["git", "-C", str(repo.path), "cat-file", "--batch"],
                          env=git_environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE) as batch:
        try:
            for path in sorted(changes):
                suffix = analyzer_suffix(Path(path).suffix, repo.language(path))
                filename = str(Path(path).with_suffix(suffix))
                for revision, observations in ((base, before), (tree, after)):
                    oid = git_blob(repo, revision, path)
                    if oid is None:
                        continue
                    blob = inspect_blob(analyze, filename, read_blob(batch, oid))
                    if blob is None:
                        raise ValueError(f"Lizard could not measure {path} at {revision}")
                    observations[path] = blob
        finally:
            batch.stdin.close()
        if batch.wait():
            raise ValueError("Git blob reader failed")
    return before, after


def extractions(before, after):
    old, new, existing = function_changes(before, after)
    old_names = {function.name for function in old.values()}
    helpers = [(path, new[(path, name)]) for path, name in sorted(new.keys() - old.keys())
               if new[(path, name)].name not in old_names]
    extracted = {}
    for (path, name), prior, current in existing:
        for destination, helper in helpers:
            if movement(prior, current, (helper,)):
                extracted[path] = {"moved_code": f"{name} -> {helper.name}", "destination": destination}
                break
    return extracted


def duplicate_blocks(blob):
    return sum(count - 1 for count in blocks(blob.lines, 4).values()) if blob else 0


def sonar_findings(captures, path, has_base, has_candidate):
    old, new = captures
    if (old is None or new is None or old["scanner"] != "sonarqube" or new["scanner"] != "sonarqube"
            or old["profile"] != new["profile"]):
        raise ValueError(f"{path} needs revision-bound, comparable Sonar findings for its hotspot rise")
    findings = []
    for scan, present in ((old, has_base), (new, has_candidate)):
        if present and path not in scan["files"]:
            raise ValueError(f"Sonar capture is missing source file {path}")
        findings.append(scan["files"][path]["issues"] if present else {})
    return findings


def deltas(repo, base, tree, captures):
    changes = changed_sources(repo, base, tree)
    if not changes:
        return []
    before, after = scan_sources(repo, base, tree, changes)
    old_window = base_observations(repo, base)
    new_observation = {"changes": changes, "deleted": sorted(changes.keys() - after.keys())}
    prior_churn, new_churn = churn_at(old_window), churn_at([*old_window, new_observation])
    ranks = sorted((count for count in prior_churn.values() if count), reverse=True)
    quartile = ranks[(len(ranks) - 1) // 4] if ranks else None
    extracted = extractions(before, after)
    rows = []
    for path in sorted(changes):
        old, new = before.get(path), after.get(path)
        old_complexity, new_complexity = old.complexity if old else 0, new.complexity if new else 0
        hotspot = new_churn.get(path, 0) * new_complexity - prior_churn.get(path, 0) * old_complexity
        row = {
            "path": path, "complexity_delta": new_complexity - old_complexity, "hotspot_delta": hotspot,
            "duplication_delta": duplicate_blocks(new) - duplicate_blocks(old),
            "duplication_unit": "extra occurrences of normalized four-line blocks",
            "extraction": extracted.get(path),
            "high_churn_at_base": quartile is not None and prior_churn.get(path, 0) >= quartile,
            "sonar_findings_unchanged": None,
        }
        if hotspot > 0:
            previous, current = sonar_findings(captures, path, old is not None, new is not None)
            row.update(sonar_findings_unchanged=previous == current,
                       sonar_finding_counts=[sum(previous.values()), sum(current.values())])
        rows.append(row)
    return rows


def approved_override(repo, message, approval_path, base, tree, triggers):
    parsed = git_input(repo, ["-c", "trailer.separators=:", "interpret-trailers", "--parse"], message)
    markers = []
    for line in parsed.decode("utf-8").splitlines():
        name, _, value = line.partition(":")
        if name.casefold() == TRAILER.casefold():
            markers.append(value.strip())
    if len(markers) != 1 or not markers[0]:
        raise ValueError(f"A negative score requires one {TRAILER} trailer")
    if approval_path is None:
        raise ValueError("An override trailer requires a trusted owner approval record")
    approval = json.loads(approval_path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    approved = valid_approval(approval, base, tree, triggers, datetime.now(timezone.utc))
    if markers[0] != approved["approval_reference"]:
        raise ValueError("Override trailer does not match the trusted approval reference")
    return approved


def recheck_repository(args):
    if args.config:
        repos = [repo for repo in configurations(args.config) if args.repo_id in (None, repo.id)]
        if len(repos) != 1:
            raise ValueError("Select one configured repository with --repo-id")
        return repos[0]
    if args.repo_id:
        raise ValueError("--repo-id requires --config")
    return Repo("recheck", (args.repo or Path.cwd()).resolve(), "HEAD", Path("."), DEFAULT_LANGUAGES, None, 1)


def check(args):
    repo = recheck_repository(args)
    if args.commit:
        revision = commit_id(repo, args.commit)
        base = commit_id(repo, f"{revision}^1")
        tree = git(repo, "rev-parse", f"{revision}^{{tree}}").decode().strip()
        message = git(repo, "show", "-s", "--format=%B", revision, "--")
    else:
        base = commit_id(repo, "HEAD")
        tree = git_input(repo, ["write-tree"], active_index=True).decode().strip()
        revision = tree
        message = args.message_file.read_bytes() if args.message_file else b""
    captures = (snapshot(args.sonar_base, base) if args.sonar_base else None,
                snapshot(args.sonar_candidate, revision) if args.sonar_candidate else None)
    rows = deltas(repo, base, tree, captures)
    triggers = [trigger for row in rows for trigger in measure_row(row)]
    values = [row[field] for row in rows for field in DELTAS]
    score = "negative" if triggers else "positive" if values and min(values) < 0 and max(values) <= 0 else "neutral"
    result = {"base": base, "candidate": tree, "revision": revision, "files": rows, "triggers": triggers,
              "score": score, "action": "reverse" if triggers else "accept", "release": not triggers}
    if triggers:
        try:
            result["override"] = approved_override(repo, message, args.approval, base, tree, triggers)
        except (OSError, ValueError) as error:
            result["error"] = str(error)
        else:
            result.update(action="override", release=True)
    return result


def add_arguments(parser):
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--repo", type=Path, help="Repository path with the default source languages")
    source.add_argument("--config", type=Path, help="Use a repos.yaml path, language map, and file scope")
    parser.add_argument("--repo-id", help="Select an entry when --config contains several repositories")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--commit", help="Check this immutable commit and its first parent in CI")
    inputs.add_argument("--message-file", type=Path, help="Proposed message from the local commit-msg hook")
    parser.add_argument("--sonar-base", type=Path, help="Trusted Sonar capture for the base commit")
    parser.add_argument("--sonar-candidate", type=Path, help="Trusted Sonar capture for the candidate tree or commit")
    parser.add_argument("--approval", type=Path, help="Trusted owner approval supplied outside the candidate")


def run(args):
    try:
        result = check(args)
    except (OSError, ValueError, ImportError, subprocess.TimeoutExpired) as error:
        result = {"release": False, "error": str(error)}
    print(canonical(result))
    return 0 if result["release"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
