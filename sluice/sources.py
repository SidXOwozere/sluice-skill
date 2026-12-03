"""Read trusted repository configuration, Git objects, and frozen scanner exports."""

import ast
import json
import os
import re
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
SUPPRESSION = re.compile(rb"nosonar|suppresswarnings|sonarignore", re.IGNORECASE)
BRANCH_WORDS = re.compile(rb"\b(?:if|else if|case|for|while|catch)\b|&&|\|\|")


def valid_path(path):
    return (isinstance(path, str) and 1 <= len(path) <= 512
            and "\\" not in path and all(part not in ("", ".", "..") for part in path.split("/"))
            and all(character.isprintable() for character in path))


def label(value):
    return isinstance(value, str) and LABEL.fullmatch(value) is not None


@dataclass(frozen=True)
class Repo:
    id: str
    path: Path
    ref: str
    snapshots: Path
    languages: dict
    start: str | None
    followup: int
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def language(self, path):
        if self.include and not any(path == root or (root.endswith("/") and path.startswith(root))
                                    for root in self.include):
            return None
        if any(fnmatchcase(path, pattern) for pattern in self.exclude):
            return None
        return self.languages.get(Path(path).suffix)


def configurations(path):
    import yaml

    data = yaml.safe_load(path.read_bytes())
    if not isinstance(data, dict) or set(data) != {"repos"} or not isinstance(data["repos"], list):
        raise ValueError("Expected a repos list in the configuration")
    root = path.resolve().parent
    seen = set()
    for item in data["repos"]:
        if not isinstance(item, dict) or set(item) - {
            "id", "path", "ref", "snapshots", "languages", "start", "followup", "include", "exclude",
        }:
            raise ValueError("Invalid repository configuration")
        repo_id = item["id"]
        if not label(repo_id) or repo_id in seen:
            raise ValueError("Repository IDs must be unique labels")
        seen.add(repo_id)
        languages = item["languages"]
        if (not isinstance(languages, dict) or not languages
                or any(not isinstance(suffix, str) or not suffix.startswith(".")
                       or not label(language) for suffix, language in languages.items())):
            raise ValueError(f"Invalid language mapping for {repo_id}")
        followup = item.get("followup", 1)
        if type(followup) is not int or not 1 <= followup <= 100:
            raise ValueError("followup must be between 1 and 100 first-parent commits")
        start = item.get("start")
        if start is not None and (not isinstance(start, str) or not SHA.fullmatch(start)):
            raise ValueError("start must be a full commit SHA")
        ref = item.get("ref", "HEAD")
        if not isinstance(ref, str) or not ref or ref.startswith("-"):
            raise ValueError("Invalid Git ref")
        include = item.get("include", [])
        exclude = item.get("exclude", [])
        if (not isinstance(include, list) or not all(
                isinstance(root, str) and valid_path(root.removesuffix("/")) for root in include
        )):
            raise ValueError("include must list repository-relative files or directories ending in /")
        if (not isinstance(exclude, list) or not all(
                isinstance(pattern, str) and 1 <= len(pattern) <= 512 and pattern.isprintable()
                for pattern in exclude
        )):
            raise ValueError("exclude must list repository-relative glob patterns")
        yield Repo(repo_id, (root / item["path"]).resolve(), ref,
                   (root / item["snapshots"]).resolve(), languages, start, followup,
                   tuple(sorted(set(include))), tuple(sorted(set(exclude))))


def git_environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C")
    return env


def git(repo, *args):
    result = subprocess.run(
        ["git", "--no-pager", "-C", str(repo.path), *args],
        capture_output=True, env=git_environment(), check=False, timeout=90,
    )
    if result.returncode:
        raise ValueError(f"Git {args[0]} failed for {repo.id}: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def history(repo):
    shallow = git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true"
    if shallow and repo.start is None:
        raise ValueError(f"Shallow repository {repo.id} requires an explicit start commit")
    tip = git(repo, "rev-parse", "--verify", "--end-of-options", f"{repo.ref}^{{commit}}").decode().strip()
    history = git(repo, "rev-list", "--first-parent", "--reverse", tip, "--").decode().splitlines()
    if repo.start is not None:
        if repo.start not in history:
            raise ValueError(f"Start commit is outside the first-parent history of {repo.id}")
        start = history.index(repo.start)
        if shallow and start == 0:
            raise ValueError(f"Shallow repository {repo.id} must include the first parent of start")
        history = history[start:]
    return history


def estimate_complexity(source, language):
    if language.lower() == "python":
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, UnicodeError):
            return None
        branches = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.ExceptHandler,
                    ast.BoolOp, ast.comprehension, ast.match_case)
        return 1 + sum(isinstance(node, branches) for node in ast.walk(tree))
    return 1 + len(BRANCH_WORDS.findall(source))


def git_observation(repo, revision):
    parents = git(repo, "rev-list", "--parents", "-n", "1", revision, "--").decode().split()
    compare = ["--root", revision] if len(parents) == 1 else [parents[1], revision]
    options = ("diff-tree", "-r", "--no-commit-id", "--no-renames", "--no-ext-diff",
               "--no-textconv", "--ignore-submodules=none")
    deleted = set()
    statuses = git(repo, *options, "--name-status", "-z", *compare, "--").split(b"\0")
    for status, raw in zip(statuses[::2], statuses[1::2]):
        if status in (b"D", b"T"):
            deleted.add(raw.decode("utf-8", errors="surrogateescape"))
    changes = {}
    for row in git(repo, *options, "--numstat", "-z", *compare, "--").split(b"\0"):
        if not row:
            continue
        adds, removes, raw = row.split(b"\t", 2)
        path = raw.decode("utf-8", errors="surrogateescape")
        language = repo.language(path)
        if not valid_path(path) or language is None or adds == b"-":
            continue
        complexity = None
        suppressed = False
        if path not in deleted:
            size = int(git(repo, "cat-file", "-s", f"{revision}:{path}"))
            if size <= 262_144:
                source = git(repo, "cat-file", "-p", f"{revision}:{path}")
                complexity = estimate_complexity(source, language)
                suppressed = SUPPRESSION.search(source) is not None
            else:
                suppressed = True  # No reliable inspection of suppression markers.
        changes[path] = {"lines": int(adds) + int(removes), "complexity": complexity,
                         "deleted": path in deleted, "suppressed": suppressed}
    return {
        "at": git(repo, "show", "-s", "--format=%cI", revision, "--").decode().strip(),
        "merge": len(parents) > 2, "changes": changes,
        "deleted": sorted(path for path in deleted if valid_path(path)),
    }


DIFF_DECLARATION = re.compile(
    r"(?:^|@@\s+)[+\- ]*\s*(?:(?:export|default|async)\s+)*"
    r"(?:def|function|class|interface)\s+([A-Za-z_][A-Za-z0-9_]{2,63})"
)


def file_patch(repo, before, after, path):
    return git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
               "--unified=0", before, after, "--", f":(literal){path}")


def changed_declarations(repo, before, after, path):
    patch = file_patch(repo, before, after, path)
    names = set()
    for line in patch.decode("utf-8", errors="replace").splitlines():
        if line.startswith(("+", "-", "@@")):
            result = DIFF_DECLARATION.search(line)
            if result:
                names.add(result.group(1))
                if len(names) == 16:
                    break
    return sorted(names)


def links_same_edit(repo, path, first, second):
    def code_lines(patch, prefix):
        lines = (line[1:].strip() for line in patch.splitlines()
                 if line.startswith(prefix) and not line.startswith(prefix * 3))
        return {line for line in lines if len(line) >= 16 and not line.startswith((b"#", b"//"))
                and re.search(rb"[A-Za-z_][A-Za-z_0-9]{2,}", line)}

    introduced = file_patch(repo, first["before"]["revision"], first["after"]["revision"], path)
    corrected = file_patch(repo, second["before"]["revision"], second["after"]["revision"], path)
    if not code_lines(introduced, b"+") & code_lines(corrected, b"-"):
        return False
    # An exact file revert is a different kind of evidence from a linked reduction.
    return bool(file_patch(repo, first["before"]["revision"], second["after"]["revision"], path))


def snapshot(path, revision):
    try:
        data = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
    except FileNotFoundError:
        return None
    if (not isinstance(data, dict) or data.get("schema") != 1 or data.get("complete") is not True
            or data.get("revision") != revision or not all(label(data.get(key)) for key in
                                                           ("analysis", "scanner", "profile"))
            or not isinstance(data.get("files"), dict)):
        raise ValueError(f"Incomplete or inconsistent snapshot: {path.name}")
    for name, item in data["files"].items():
        if (not valid_path(name) or not isinstance(item, dict)
                or type(item.get("complexity")) is not int or item["complexity"] < 0
                or not isinstance(item.get("issues"), dict)
                or any(not label(rule) or type(count) is not int or count < 1
                       for rule, count in item["issues"].items())
                or not isinstance(item.get("excluded_issues"), list)
                or any(not label(rule) for rule in item["excluded_issues"])):
            raise ValueError(f"Invalid file evidence in {path.name}")
        item["excluded_issues"] = sorted(set(item["excluded_issues"]))
    return data


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key: {key}")
        result[key] = value
    return result
