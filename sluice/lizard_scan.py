"""Optional, offline Lizard snapshot producer for Python, JavaScript and TypeScript."""

import argparse
import io
import subprocess
import sys
import tokenize
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from importlib.metadata import version
from pathlib import Path

from .sonar import write_capture
from .sources import configurations, git, git_environment, history, snapshot, valid_path
from .store import canonical, digest

RULES = {"lizard:CCN15": ("cyclomatic_complexity", 15),
         "lizard:NLOC60": ("nloc", 60),
         "lizard:PARAM6": ("parameter_count", 6)}
MAX_SOURCE_BYTES = 512 * 1024
SUFFIXES = {".py", ".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx", ".mts", ".cts"}


def source_files(repo, revision):
    tree = git(repo, "ls-tree", "-r", "-z", revision)
    for row in tree.split(b"\0"):
        if not row:
            continue
        metadata, raw_path = row.split(b"\t", 1)
        mode, kind, blob = metadata.split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if (mode in (b"100644", b"100755") and kind == b"blob" and valid_path(path)
                and repo.language(path) and Path(path).suffix in SUFFIXES):
            yield path, blob


def read_blob(batch, oid):
    batch.stdin.write(oid + b"\n")
    batch.stdin.flush()
    header = batch.stdout.readline().split()
    if len(header) != 3 or header[:2] != [oid, b"blob"]:
        raise ValueError("Git did not return the expected source blob")
    size = int(header[2])
    if size > MAX_SOURCE_BYTES:
        remaining = size
        while remaining:
            chunk = batch.stdout.read(min(remaining, 65536))
            if not chunk:
                raise ValueError("Truncated Git source blob")
            remaining -= len(chunk)
        source = None
    else:
        source = batch.stdout.read(size)
    if batch.stdout.read(1) != b"\n":
        raise ValueError("Truncated Git source blob")
    return source


def measure(analyze, path, raw):
    if raw is None or b"\0" in raw:
        return None
    try:
        encoding = tokenize.detect_encoding(io.BytesIO(raw).readline)[0] if path.endswith(".py") else "utf-8-sig"
        text = raw.decode(encoding)
    except (UnicodeError, SyntaxError, LookupError):
        return None
    data = analyze(path, text)
    functions = data.function_list
    issues = Counter(
        rule for function in functions for rule, (metric, threshold) in RULES.items()
        if getattr(function, metric) > threshold
    )
    return {
        "complexity": max((function.cyclomatic_complexity for function in functions), default=0),
        "issues": dict(issues),
        "excluded_issues": sorted(RULES) if "lizard forgive" in text.casefold() else [],
        "metrics": {"functions": len(functions), "nloc": data.nloc},
    }


def scan_repository(repo):
    import lizard

    profile = digest(["lizard-sweep-v1", version("lizard"), list(sys.version_info[:2]),
                      RULES, repo.languages, repo.include, repo.exclude, MAX_SOURCE_BYTES])
    repo.snapshots.mkdir(parents=True, exist_ok=True)
    cache = {}
    written = skipped = 0
    revisions = history(repo)
    with subprocess.Popen(["git", "-C", str(repo.path), "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=git_environment()) as batch:
        try:
            for revision in revisions:
                target = repo.snapshots / f"{revision}.json"
                previous = snapshot(target, revision)
                if previous is not None:
                    if previous["scanner"] != "lizard" or previous["profile"] != profile:
                        raise ValueError(f"Existing capture uses a different profile: {repo.id}/{revision}")
                    continue
                files = {}
                for path, blob in source_files(repo, revision):
                    key = (Path(path).suffix, blob)
                    if key not in cache:
                        cache[key] = measure(lizard.analyze_file.analyze_source_code, path,
                                            read_blob(batch, blob))
                    evidence = cache[key]
                    if evidence is None:
                        skipped += 1
                    else:
                        files[path] = evidence
                written += write_capture(target, {
                    "schema": 1, "revision": revision, "analysis": f"lizard-{revision}",
                    "scanner": "lizard", "profile": profile, "complete": True, "files": files,
                })
        except BaseException:
            batch.kill()
            raise
        finally:
            batch.stdin.close()
        if batch.wait():
            raise ValueError(f"Git blob reader failed for {repo.id}")
    return {"repo": repo.id, "revisions": len(revisions), "written": written,
            "new_blobs": len(cache), "skipped_file_observations": skipped, "profile": profile}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=1)
    args = parser.parse_args()
    repos = list(configurations(args.config))
    if args.jobs == 1:
        for repo in repos:
            print(canonical(scan_repository(repo)), flush=True)
    else:
        with ProcessPoolExecutor(max_workers=args.jobs) as executor:
            for result in executor.map(scan_repository, repos):
                print(canonical(result), flush=True)


if __name__ == "__main__":
    main()
