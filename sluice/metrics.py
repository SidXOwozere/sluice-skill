"""Compare adjacent measurements from frozen captures and cached Git observations."""

from .store import seal

METRIC_POLICY = "adjacent-comparable-deltas-v1"


def clean_increase(record):
    return (record["kind"] == "metric_change" and record["source"] == "sonarqube"
            and record["findings"] == [0, 0]
            and any(value > 0 for value in record["metric_deltas"].values()))


def path_churn(commits, position, path, window):
    churn = 0
    for commit in reversed(commits[max(0, position + 1 - window):position + 1]):
        if path in commit["deleted"]:
            break
        churn += commit["changes"].get(path, {}).get("lines", 0)
    return churn


def metric_records(repo, commits, scans, dirty, window):
    for position in range(max(1, dirty), len(commits)):
        parent, commit = commits[position - 1:position + 1]
        prior_scan, scan = scans[position - 1:position + 1]
        for path, change in commit["changes"].items():
            if path in parent["deleted"] or path in commit["deleted"]:
                continue
            measurements = []
            old_git = parent["changes"].get(path, {}).get("complexity")
            if old_git is not None and change["complexity"] is not None:
                measurements.append(("git", None, old_git, change["complexity"], [None, None]))
            if (prior_scan and scan and prior_scan["scanner"] == scan["scanner"]
                    and prior_scan["profile"] == scan["profile"]
                    and path in prior_scan["files"] and path in scan["files"]):
                old, new = prior_scan["files"][path], scan["files"][path]
                findings = [sum(entry["issues"].values()) for entry in (old, new)]
                measurements.append((scan["scanner"], scan["profile"], old["complexity"],
                                     new["complexity"], findings))
            for source, profile, old, new, findings in measurements:
                old_hot = path_churn(commits, position - 1, path, window) * old
                new_hot = path_churn(commits, position, path, window) * new
                deltas = {"complexity": new - old, "hotspot": new_hot - old_hot}
                if not any(deltas.values()):
                    continue
                before = {"revision": parent["revision"], "complexity": old, "hotspot": old_hot}
                after = {"revision": commit["revision"], "complexity": new, "hotspot": new_hot}
                if profile is not None:
                    before["artifact_sha256"] = prior_scan["artifact_sha256"]
                    after["artifact_sha256"] = scan["artifact_sha256"]
                yield seal({
                    "kind": "metric_change", "policy": METRIC_POLICY, "repo": repo.id,
                    "path": path, "source": source, "profile": profile, "ordinal": position,
                    "before": before, "after": after, "metric_deltas": deltas, "findings": findings,
                })
