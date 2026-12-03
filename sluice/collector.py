"""Deterministic collation of verified scanner observations and Git history."""

import json
from collections import Counter, deque

from .metrics import METRIC_POLICY, clean_increase, metric_records
from .sources import changed_declarations, configurations, git_observation, history, links_same_edit, snapshot
from .store import append, canonical, database, digest, seal

CHURN_WINDOW = 20
REPAIR_WINDOW = 30
POLICY = "first-parent-file-rule-v1"
REPAIR_POLICY = "observed-durable-file-reduction-v1"
SUBJECT_POLICY = "bounded-diff-declarations-v1"
LINK_POLICY = "sustained-complexity-and-shared-edit-v1"


def scan_record(commit, scan, path):
    data = scan["files"][path]
    return {
        "revision": commit["revision"], "at": commit["at"], "analysis": scan["analysis"],
        "artifact_sha256": scan["artifact_sha256"], "complexity": data["complexity"],
    }


def comparable(path, commit, scan, scanner, profile):
    return (scan is not None and scan["scanner"] == scanner
            and scan["profile"] == profile and path in scan["files"]
            and path not in commit["deleted"]
            and not commit["changes"].get(path, {}).get("suppressed", False))


def pair_records(repo, commits, scans, dirty):
    for index in range(max(1, dirty - REPAIR_WINDOW - repo.followup), len(commits)):
        before, negative = scans[index - 1:index + 1]
        if before is None or negative is None or commits[index]["merge"]:
            continue
        for path, change in commits[index]["changes"].items():
            if change["deleted"] or not all(
                comparable(path, commit, scan, negative["scanner"], negative["profile"])
                for commit, scan in zip(commits[index - 1:index + 1], (before, negative))
            ):
                continue
            old, new = before["files"][path], negative["files"][path]
            for rule, count in sorted(new["issues"].items()):
                if count != 1 or rule in old["issues"] or any(
                    rule in entry["excluded_issues"] for entry in (old, new)
                ):
                    continue
                repair_index = find_correction(repo, commits, scans, index, path, rule)
                if repair_index is None:
                    continue
                verified_index = repair_index + repo.followup
                baseline = scan_record(commits[index - 1], before, path)
                regression = scan_record(commits[index], negative, path)
                previous = scan_record(commits[repair_index - 1], scans[repair_index - 1], path)
                repair = scan_record(commits[repair_index], scans[repair_index], path)
                regression["complexity_delta"] = regression["complexity"] - baseline["complexity"]
                repair["complexity_delta"] = repair["complexity"] - previous["complexity"]
                yield seal({
                    "kind": "pair", "policy": POLICY, "repo": repo.id, "path": path,
                    "language": repo.language(path), "scanner": negative["scanner"],
                    "profile": negative["profile"], "rule": rule, "baseline": baseline,
                    "negative": regression, "before_correction": previous, "correction": repair,
                    "followup": scan_record(commits[verified_index], scans[verified_index], path),
                    "summary": "A file change introduced one finding. A later change to the "
                               "same file removed it, and a follow-up scan confirmed its absence.",
                })


def rule_increased_elsewhere(path, rule, before, after):
    return any(
        name != path and item["issues"].get(rule, 0) >
        before["files"].get(name, {}).get("issues", {}).get(rule, 0)
        for name, item in after["files"].items()
    )


def find_correction(repo, commits, scans, index, path, rule):
    source = scans[index]

    def count_at(position):
        scan = scans[position]
        if not comparable(path, commits[position], scan, source["scanner"], source["profile"]):
            return None
        result = scan["files"][path]
        if rule in result["excluded_issues"]:
            return None
        return result["issues"].get(rule, 0)

    for position in range(index + 1, min(len(commits), index + REPAIR_WINDOW + 1)):
        count = count_at(position)
        if count == 1:
            continue
        if (count != 0 or commits[position]["merge"]
                or path not in commits[position]["changes"]
                or rule_increased_elsewhere(path, rule, scans[position - 1], scans[position])):
            return None
        followup = position + repo.followup
        if followup < len(commits) and all(
            count_at(later) == 0
            and not rule_increased_elsewhere(path, rule, scans[position - 1], scans[later])
            for later in range(position + 1, followup + 1)
        ):
            return position
        return None
    return None


def repair_records(repo, commits, scans, dirty):
    """Lock durable findings reductions where an introduction may predate the window."""
    first = max(1, dirty - repo.followup)
    for position in range(first, len(commits) - repo.followup):
        baseline, correction = scans[position - 1:position + 1]
        if baseline is None or correction is None:
            continue
        commit = commits[position]
        end = position + repo.followup
        window = list(zip(commits[position - 1:end + 1], scans[position - 1:end + 1]))
        for path in commit["changes"]:
            if not all(comparable(path, change, scan, correction["scanner"], correction["profile"])
                       for change, scan in window):
                continue
            evidence = [scan["files"][path] for _, scan in window]
            for rule, before in sorted(evidence[0]["issues"].items()):
                counts = [entry["issues"].get(rule, 0) for entry in evidence]
                if (before <= counts[1] or any(count > counts[1] for count in counts[2:])
                        or any(rule in entry["excluded_issues"] for entry in evidence)
                        or any(rule_increased_elsewhere(path, rule, baseline, scan)
                               for _, scan in window[1:])):
                    continue
                yield seal({
                    "kind": "repair", "policy": REPAIR_POLICY, "repo": repo.id,
                    "path": path, "language": repo.language(path), "rule": rule,
                    "scanner": correction["scanner"], "profile": correction["profile"],
                    "baseline": scan_record(commits[position - 1], baseline, path),
                    "correction": scan_record(commit, correction, path),
                    "followup": scan_record(commits[end], scans[end], path),
                    "finding_counts": [before, counts[1], counts[-1]],
                    "boundary": "integration" if commit["merge"] else "commit",
                    "summary": "The finding count decreased on the same path and stayed below "
                               "the baseline through follow-up.",
                })


def hotspot_records(repo, commits, scans, latest, dirty):
    window = deque()
    churn = Counter()
    start = max(0, dirty - CHURN_WINDOW)
    for index in range(start, len(commits)):
        commit, scan = commits[index], scans[index]
        changes = commit["changes"]
        delta = {path: item["lines"] for path, item in changes.items()}
        if len(window) == CHURN_WINDOW:
            churn.subtract(window.popleft())
        window.append(delta)
        churn.update(delta)
        for path in commit["deleted"]:
            if index >= dirty:
                latest.pop(path, None)
            churn.pop(path, None)
            for old_delta in window:
                old_delta.pop(path, None)
        if index < dirty:
            continue
        for path, item in changes.items():
            if item["deleted"]:
                continue
            common = {
                "kind": "hotspot", "repo": repo.id, "path": path,
                "language": repo.language(path), "revision": commit["revision"], "at": commit["at"],
                "churn": churn[path], "window": CHURN_WINDOW, "policy": POLICY,
            }
            source_item = scan["files"].get(path) if scan else None
            candidates = []
            if item["complexity"] is not None:
                candidates.append({**common, "source": "git", "complexity": item["complexity"],
                                   "method": "git-branch-estimate-v1"})
            if source_item is not None:
                candidates.append({
                    **common, "source": "scanner", "complexity": source_item["complexity"],
                    "method": scan["scanner"], "profile": scan["profile"],
                    "artifact_sha256": scan["artifact_sha256"],
                })
            if not candidates:
                latest.pop(path, None)
            for candidate in candidates:
                record = seal({**candidate, "score": candidate["churn"] * candidate["complexity"]})
                latest[path] = record["id"]
                yield record


def metric_pairs(connection, repo, commits, scans, dirty):
    start = max(1, dirty - REPAIR_WINDOW - repo.followup)
    transitions = {}
    for (payload,) in connection.execute(
        "SELECT payload FROM records WHERE repo=? AND kind='metric_change'", (repo.id,)
    ):
        item = json.loads(payload)
        if item["ordinal"] >= start and item["profile"] is not None:
            transitions[item["path"], item["ordinal"]] = item
    for (path, position), rise in sorted(transitions.items()):
        if rise["metric_deltas"]["complexity"] <= 0:
            continue
        baseline = rise["before"]["complexity"]
        source, profile = rise["source"], rise["profile"]
        end = min(len(commits) - repo.followup, position + REPAIR_WINDOW + 1)
        for current in range(position + 1, end):
            change, scan = commits[current], scans[current]
            if not comparable(path, change, scan, source, profile):
                break
            if scan["files"][path]["complexity"] > baseline:
                continue
            reduction = transitions.get((path, current))
            followup = current + repo.followup
            if (reduction and reduction["metric_deltas"]["complexity"] < 0
                    and all(comparable(path, commits[later], scans[later], source, profile)
                            and scans[later]["files"][path]["complexity"] <= baseline
                            for later in range(current + 1, followup + 1))
                    and links_same_edit(repo, path, rise, reduction)):
                yield seal({
                    "kind": "metric_pair", "policy": LINK_POLICY, "repo": repo.id, "path": path,
                    "language": repo.language(path), "scanner": source, "profile": profile,
                    "rule": "metric:linked_recovery", "baseline": rise["before"],
                    "negative": rise["after"], "before_correction": reduction["before"],
                    "correction": reduction["after"], "followup": scan_record(
                        commits[followup], scans[followup], path
                    ),
                    "negative_deltas": rise["metric_deltas"],
                    "correction_deltas": reduction["metric_deltas"],
                    "transition_ids": [rise["id"], reduction["id"]],
                })
            break


def subject_records(connection, repo, candidates):
    existing = {
        json.loads(payload)["evidence_id"]
        for (payload,) in connection.execute(
            "SELECT payload FROM records WHERE repo=? AND kind='evidence_subjects'", (repo.id,)
        )
    }
    for item in candidates:
        if item["id"] in existing:
            continue
        if item["kind"] in {"pair", "repair", "metric_pair"}:
            before = item.get("before_correction", item["baseline"])["revision"]
            after = item["correction"]["revision"]
        elif clean_increase(item) and item["metric_deltas"]["complexity"] > 0:
            before, after = item["before"]["revision"], item["after"]["revision"]
        else:
            continue
        yield seal({
            "kind": "evidence_subjects", "repo": repo.id, "policy": SUBJECT_POLICY,
            "evidence_id": item["id"], "path": item["path"],
            "names": changed_declarations(repo, before, after, item["path"]),
        })


def collect_repo(connection, repo):
    revisions = history(repo)
    identity_fields = [POLICY, str(repo.path), repo.languages, repo.start, repo.followup]
    if repo.include or repo.exclude:
        identity_fields.extend([repo.include, repo.exclude])
    identity = digest(identity_fields)
    previous = connection.execute(
        "SELECT identity, tip, inputs, summary, paths FROM progress WHERE repo = ?", (repo.id,)
    ).fetchone()
    if previous and (identity != previous[0] or previous[1] not in revisions):
        raise ValueError("Changed repository identity, policy or first-parent history. Use a new repository ID.")
    if not repo.snapshots.is_dir():
        raise ValueError("Snapshot directory missing; create an empty directory to collect Git-only evidence")
    saved = dict(connection.execute("SELECT revision, digest FROM captures WHERE repo = ?", (repo.id,)))
    scans = []
    manifest = []
    prior_summary = json.loads(previous[3]) if previous else {}
    dirty = revisions.index(previous[1]) + 1 if prior_summary.get("repair_policy") == REPAIR_POLICY else 0
    for position, revision in enumerate(revisions):
        scan = snapshot(repo.snapshots / f"{revision}.json", revision)
        checksum = digest(scan) if scan is not None else None
        if revision in saved and saved[revision] != checksum:
            raise ValueError(f"Frozen capture changed or disappeared: {revision}")
        if scan is not None and revision not in saved:
            connection.execute("INSERT INTO captures VALUES (?, ?, ?)", (repo.id, revision, checksum))
            dirty = min(dirty, position)
        if scan is not None:
            scan["artifact_sha256"] = checksum
        scans.append(scan)
        manifest.append(checksum)
    inputs = digest([revisions[-1], manifest])
    metrics_current = prior_summary.get("metric_policy") == METRIC_POLICY
    subjects_current = prior_summary.get("subject_policy") == SUBJECT_POLICY
    links_current = prior_summary.get("link_policy") == LINK_POLICY
    if (previous and previous[2] == inputs and metrics_current and subjects_current and links_current
            and prior_summary.get("repair_policy") == REPAIR_POLICY):
        return {**prior_summary, "inserted": 0, "new_git_commits": 0}
    scope = digest([repo.id, identity])
    commits = []
    cache = dict(connection.execute("SELECT revision, payload FROM git_cache WHERE scope = ?", (scope,)))
    new = 0
    for revision in revisions:
        if revision in cache:
            details = json.loads(cache[revision])
        else:
            details = git_observation(repo, revision)
            connection.execute("INSERT INTO git_cache VALUES (?, ?, ?)", (scope, revision, canonical(details)))
            new += 1
        commits.append({"revision": revision, **details})
    latest = json.loads(previous[4]) if previous else {}
    inserted = append(connection, hotspot_records(repo, commits, scans, latest, dirty))
    metric_dirty = dirty if metrics_current else 0
    candidates = [
        *pair_records(repo, commits, scans, dirty), *repair_records(repo, commits, scans, dirty),
        *metric_records(repo, commits, scans, metric_dirty, CHURN_WINDOW),
    ]
    inserted += append(connection, candidates)
    linked = list(metric_pairs(connection, repo, commits, scans, dirty if links_current else 0))
    inserted += append(connection, linked)
    subjects = [*candidates, *linked]
    if not subjects_current:
        subjects = (
            json.loads(payload) for (payload,) in connection.execute(
                "SELECT payload FROM records WHERE repo=? AND kind IN ('pair','repair','metric_change','metric_pair')",
                (repo.id,),
            )
        )
    inserted += append(connection, subject_records(connection, repo, subjects))
    summary = {
        "repo": repo.id, "tip": revisions[-1], "considered_commits": len(revisions),
        "repair_policy": REPAIR_POLICY, "metric_policy": METRIC_POLICY,
        "subject_policy": SUBJECT_POLICY, "link_policy": LINK_POLICY,
        "missing_snapshots": sum(scan is None for scan in scans),
        "recent_coverage_gaps": [revision for revision, scan in zip(revisions, scans)
                                 if scan is None][-20:],
    }
    connection.execute(
        "INSERT INTO progress VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(repo) DO UPDATE SET identity=excluded.identity, tip=excluded.tip, "
        "inputs=excluded.inputs, summary=excluded.summary, paths=excluded.paths",
        (repo.id, identity, revisions[-1], inputs, canonical(summary), canonical(latest)),
    )
    return {**summary, "inserted": inserted, "new_git_commits": new}


def collect(config, db):
    results = []
    failures = []
    for repo in list(configurations(config)):
        try:
            with database(db, writer=True) as connection:
                results.append(collect_repo(connection, repo))
        except (ValueError, OSError) as error:
            failures.append({"repo": repo.id, "error": str(error)})
    return {
        "repos": results, "failures": failures,
        "inserted": sum(result["inserted"] for result in results),
        "new_git_commits": sum(result["new_git_commits"] for result in results),
    }
