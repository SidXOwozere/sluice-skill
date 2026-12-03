"""Build and query the versioned projection of locked evidence."""

import fcntl
import json
import os
import re
import tempfile
from fractions import Fraction

from .metrics import clean_increase
from .sources import valid_path
from .store import canonical, database, digest

INDEX_VERSION = 3
SEARCH_BYTES = 1900
HOTSPOT_BYTES = 550
TERMS = re.compile(r"[a-z0-9]+")
STOP = {"a", "an", "and", "for", "in", "of", "the", "to", "with"}
RULE_TERMS = {
    "S3776": "cognitive complexity branching nesting",
    "S1541": "cyclomatic complexity branching",
    "S138": "long function method size",
    "S107": "many parameters arguments",
    "S1192": "duplicated string literals",
    "CCN15": "cyclomatic complexity branches branching nested control flow conditionals",
    "NLOC60": "long large function method size extract decomposition",
    "PARAM6": "many parameters arguments signature arity options",
    "linked_recovery": "complexity branching guard risk structural reduction",
}


TOPIC_NOISE = {"src", "lib", "packages", "core", "utils", "common", "internal",
               "py", "js", "jsx", "ts", "tsx", "index", "test", "tests", "v3", "v4",
               "long", "function", "functions", "resolve", "resolution", "value", "values"}
GENERIC_MATCH_TOPICS = {"command", "param", "parameter", "argument", "args",
                        "file", "get", "type", "context"}
TOPIC_FAMILIES = {
    "routes": "route", "router": "route", "routing": "route", "routed": "route",
    "parsing": "parse", "parser": "parse", "parsed": "parse",
    "schemas": "schema", "validation": "validate", "validator": "validate",
    "validators": "validate", "cli": "command", "commands": "command",
    "fixtures": "fixture", "serializing": "serialize", "serialization": "serialize",
    "responses": "response", "requests": "request", "connections": "connection",
    "dependencies": "dependency", "options": "option", "flags": "flag",
}
EMPTY_DELTAS = {"complexity": None, "hotspot": None}
CLEAN_INCREASE = "Zero Sonar maintainability findings. Measured risk rose."
CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def topic_vector(*values):
    words = vector(*(CAMEL_BOUNDARY.sub(" ", value) for value in values)) - TOPIC_NOISE
    return {TOPIC_FAMILIES.get(word, word) for word in words}


def vector(*values):
    return set(TERMS.findall(" ".join(values).lower())) - STOP


def build_index(db_path, index_path):
    if index_path.exists() and db_path.samefile(index_path):
        raise ValueError("Index and evidence database must be different files")
    # Serialize publishers before opening the SQLite snapshot. Readers see either complete file.
    lock = index_path.with_name(index_path.name + ".lock")
    with lock.open("a") as lock_stream:
        fcntl.flock(lock_stream, fcntl.LOCK_EX)
        with database(db_path) as db:
            repos = {}
            for repo, tip, paths in db.execute("SELECT repo, tip, paths FROM progress"):
                ids = json.loads(paths).values()
                hotspots = {}
                for record_id in ids:
                    row = db.execute("SELECT payload FROM records WHERE id=?", (record_id,)).fetchone()
                    record = json.loads(row[0])
                    hotspots[record["path"]] = {key: record[key] for key in
                                              ("id", "path", "score", "source", "revision")}
                repos[repo] = {"tip": tip, "hotspots": hotspots, "pairs": [], "metrics": {},
                               "risk_paths": set()}

            for repo, payload in db.execute("SELECT repo, payload FROM records WHERE kind='hotspot'"):
                record = json.loads(payload)
                if record["score"]:
                    repos[repo]["risk_paths"].add(record["path"])
            for data in repos.values():
                data["risk_paths"] = sorted(data["risk_paths"])

            subjects = {}
            for (payload,) in db.execute("SELECT payload FROM records WHERE kind='evidence_subjects'"):
                item = json.loads(payload)
                subjects[item["evidence_id"]] = item["names"]
            transitions = {}
            for repo, payload in db.execute("SELECT repo, payload FROM records WHERE kind='metric_change'"):
                record = json.loads(payload)
                path, source = record["path"], record["source"]
                key = (repo, path, source, record["after"]["revision"])
                transitions[key] = record
                latest = repos[repo]["metrics"]
                order = [record["ordinal"], source != "git", record["id"]]
                if path not in latest or latest[path]["order"] < order:
                    latest[path] = {
                        "order": order, "id": record["id"], "method": source,
                        "revision": record["after"]["revision"], "deltas": record["metric_deltas"],
                    }
                if clean_increase(record):
                    issue = "complexity branching hotspot churn structural risk"
                    names = subjects.get(record["id"], ())
                    repos[repo]["pairs"].append({
                        "id": record["id"], "path": path, "rule": "metric:clean_increase",
                        "negative": record["before"]["revision"], "correction": record["after"]["revision"],
                        "evidence": "scanner_clean_increase", "metric_deltas": record["metric_deltas"],
                        "findings": record["findings"], "note": CLEAN_INCREASE,
                        "vector": sorted(vector(path, issue, *names)),
                        "topic_vector": sorted(topic_vector(path, *names)),
                        "issue_vector": sorted(vector(issue)),
                    })

            for repo, payload in db.execute("SELECT repo, payload FROM records WHERE kind IN ('pair', 'repair', 'metric_pair') ORDER BY id"):
                record = json.loads(payload)
                rule_words = RULE_TERMS.get(record["rule"].rsplit(":", 1)[-1], "")
                names = subjects.get(record["id"], ())
                words = vector(record["path"], record["rule"], record["language"], rule_words, *names)
                observed = record["kind"] == "repair"
                linked = record["kind"] == "metric_pair"
                correction = record["correction"]
                if observed:
                    baseline = record["baseline"]
                    delta = [None, correction["complexity"] - baseline["complexity"]]
                else:
                    baseline = record["negative"]
                    delta = ([record[key]["complexity"] for key in ("negative_deltas", "correction_deltas")]
                             if linked else [baseline["complexity_delta"], correction["complexity_delta"]])
                row = {
                    "id": record["id"], "path": record["path"], "rule": record["rule"],
                    "negative": baseline["revision"], "correction": correction["revision"],
                    "delta": delta,
                    "vector": sorted(words),
                    "topic_vector": sorted(topic_vector(record["path"], *names)),
                    "issue_vector": sorted(vector(rule_words, record["rule"])),
                }
                key = (repo, record["path"], record["scanner"], correction["revision"])
                paired_metric = transitions.get(key)
                row["metric_deltas"] = {
                    "complexity": delta[1],
                    "hotspot": paired_metric["metric_deltas"]["hotspot"] if paired_metric else None,
                }
                if observed:
                    row.update(evidence="observed_reduction", finding_counts=record["finding_counts"])
                if linked:
                    row.update(evidence="linked_metric_pair", regression_deltas=record["negative_deltas"],
                               metric_deltas=record["correction_deltas"])
                repos[repo]["pairs"].append(row)
        index = {"version": INDEX_VERSION, "repos": repos}
        serialized = (canonical(index) + "\n").encode("ascii")
        if index_path.exists() and index_path.read_bytes() == serialized:
            return {"written": False, "digest": digest(index)}
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=index_path.parent, delete=False) as stream:
                temporary_path = stream.name
                stream.write(serialized)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, index_path)
        finally:
            if temporary_path is not None and os.path.exists(temporary_path):
                os.unlink(temporary_path)
        return {"written": True, "digest": digest(index)}


def tool_result(payload):
    lines = [f"Bundle {payload['bundle_id']}"]
    if payload["requires_bundle"]:
        lines.append("Attachment required.")
    if payload.get("truncated"):
        lines.append("Hotspot details truncated.")
    for item in payload.get("examples", ()):
        revision = item.get("after") or item["correction"]
        finding_note = " Sonar 0→0" if item.get("evidence") == "scanner_clean_increase" else ""
        lines.append(f"{item['repo']}/{item['path']} @{revision[:10]} "
                     f"{delta_text(item['metric_deltas'])}{finding_note}")
    lines.extend(f"{item['path']} score {item['score']} {delta_text(item['metric_deltas'])}"
                 for item in payload["hotspots"])
    return {"content": [{"type": "text", "text": "\n".join(lines)}], "structuredContent": payload}


def delta_text(deltas):
    return "/".join(f"{value:+d}" if value is not None else "unknown"
                    for value in (deltas["complexity"], deltas["hotspot"]))


def size(payload):
    # ASCII wire bytes bound the number of byte-level BPE tokens, counting both copies.
    return len(canonical(tool_result(payload)).encode("ascii"))


def bounded_add(payload, field, item, budget):
    payload[field].append(item)
    if size(payload) <= budget:
        return True
    payload[field].pop()
    return False


class EvidenceView:
    def __init__(self, path, repo, allowed_repos):
        index = json.loads(path.read_bytes())
        if index["version"] not in (1, 2, INDEX_VERSION):
            raise ValueError("Index schema version is unsupported")
        authorized = set(allowed_repos)
        if not authorized <= index["repos"].keys():
            raise ValueError("Configured repository scope is missing from the index")
        self.local = index["repos"].get(repo)
        if self.local is not None:
            authorized.add(repo)
        self.repos = {name: index["repos"][name] for name in sorted(authorized)}
        self.scope_digest = digest({"version": index["version"], "local_repo": repo, "repos": self.repos})

    def hotspots(self, files):
        if (not isinstance(files, list) or len(files) > 24
                or not all(valid_path(path) for path in files)):
            raise ValueError("Use at most 24 normalized repository-relative file paths")
        if self.local is None:
            return []
        rows = []
        for path in sorted(set(files)):
            historical = self.local.get("metrics", {}).get(path)
            hotspot = self.local["hotspots"].get(path)
            if hotspot is None and historical is None:
                continue
            row = {**(hotspot or {"path": path, "score": None, "source": historical["method"]}),
                   "metric_deltas": historical["deltas"] if historical else EMPTY_DELTAS}
            if historical:
                if historical["revision"] != row.get("revision"):
                    row["metric_revision"] = historical["revision"]
                row["metric_source"] = historical["method"]
            rows.append(row)
        return rows

    def receipt(self, result, files, request):
        del result["bundle_id"]
        result["bundle_id"] = digest([self.scope_digest, sorted(set(files)), request, result])
        return result

    def risk_present(self, files, hotspots):
        historical = self.local.get("risk_paths", ()) if self.local else ()
        return bool(set(files).intersection(historical)) or any(
            row["score"] or any(row["metric_deltas"].values()) for row in hotspots
        )

    def local_hotspots(self, files):
        hotspots = self.hotspots(files)
        result = {"tip": self.local["tip"] if self.local else None, "hotspots": [], "truncated": False,
                  "requires_bundle": self.risk_present(files, hotspots), "bundle_id": "0" * 64}
        omitted = False
        for position, record in enumerate(hotspots):
            result["truncated"] = omitted or position + 1 < len(hotspots)
            if bounded_add(result, "hotspots", record, HOTSPOT_BYTES):
                continue
            omitted = result["truncated"] = True
            fields = ("path", "score", "source", "metric_deltas")
            compact = {key: record[key] for key in fields}
            if "metric_source" in record:
                compact["metric_source"] = record["metric_source"]
            if not bounded_add(result, "hotspots", compact, HOTSPOT_BYTES):
                compact.pop("metric_source", None)
                bounded_add(result, "hotspots", compact, HOTSPOT_BYTES)
        result["truncated"] = omitted
        return self.receipt(result, files, "local_hotspots")

    def retrieve(self, files, intent, limit=5, include_observed_repairs=False):
        hotspots = self.hotspots(files)
        if not isinstance(intent, str) or not intent.strip() or len(intent) > 500:
            raise ValueError("Intent must contain 1 to 500 characters")
        if type(limit) is not int or not 1 <= limit <= 8:
            raise ValueError("Limit must be an integer between 1 and 8")
        if not isinstance(include_observed_repairs, bool):
            raise ValueError("include_observed_repairs must be a boolean")
        query = vector(intent, *files)
        topics = topic_vector(intent, *files)
        ranked = []
        for repo, data in self.repos.items():
            for row in data["pairs"]:
                observed = row.get("evidence") == "observed_reduction"
                if observed and not include_observed_repairs:
                    continue
                exact_path = data is self.local and row["path"] in files
                issue = len(set(row.get("issue_vector", ())) & query)
                task = len((set(row.get("topic_vector", ())) & topics) - GENERIC_MATCH_TOPICS)
                path_match = len(topic_vector(row["path"]) & topics)
                if (row.get("evidence") == "scanner_clean_increase" and not exact_path
                        and row["metric_deltas"]["complexity"] <= 0
                        and not {"hotspot", "churn"} & query):
                    continue
                terms = set(row["vector"])
                overlap = len(terms & query)
                if exact_path:
                    priority, match = 0, "local_file"
                elif issue and task:
                    priority, match = 1, "issue_and_task"
                elif path_match or task >= 2:
                    priority, match = 2, "task_terms"
                elif issue >= 2 or (not row.get("issue_vector") and overlap >= 2):
                    priority, match = 3, "issue_terms"
                else:
                    continue
                # The query norm is shared. Squared cosine preserves the ranking.
                similarity = Fraction(overlap ** 2, len(terms)) if terms else Fraction()
                ranked.append((priority, -path_match, -task, -issue, observed, -similarity, row["id"], repo, match, row))
        # Room for the stable bundle digest and final status, including their text copies.
        result = {"bundle_id": "0" * 64, "status": "no_evidence", "examples": [], "hotspots": [],
                  "requires_bundle": self.risk_present(files, hotspots), "truncated": True}
        distinct, additional_views = [], []
        actions = set()
        for candidate in sorted(ranked):
            row = candidate[-1]
            action = (row["path"], row["correction"])
            if action in actions:
                additional_views.append(candidate)
            else:
                distinct.append(candidate)
                actions.add(action)
        seen = set()
        seen_edits = set()
        for _, _, _, _, observed, _, _, repo, match, row in distinct + additional_views:
            key = (repo, row["path"], row["rule"])
            edit = (repo, row["path"], row["correction"])
            if key in seen or edit in seen_edits:
                continue
            example = {field: row[field] for field in
                       ("id", "path", "rule", "negative", "correction")}
            legacy_delta = row.get("delta", (None, None))
            metrics = row.get("metric_deltas", {**EMPTY_DELTAS, "complexity": legacy_delta[1]})
            example.update(repo=repo, match=match, metric_deltas=metrics,
                           note="Rule appeared and later cleared.")
            if "delta" in row:
                example["delta"] = row["delta"]
            if observed:
                example.update(evidence=row["evidence"], finding_counts=row["finding_counts"],
                               before=example.pop("negative"),
                               note="Finding count stayed below baseline.")
            elif row.get("evidence") == "linked_metric_pair":
                example.update(evidence=row["evidence"], regression_deltas=row["regression_deltas"],
                               note="Later diff replaced code introduced by the rise.")
            elif row.get("evidence") == "scanner_clean_increase":
                example.update(evidence=row["evidence"], findings=row["findings"], note=row["note"],
                               before=example.pop("negative"), after=example.pop("correction"))
            if bounded_add(result, "examples", example, SEARCH_BYTES):
                seen.add(key)
                seen_edits.add(edit)
            if len(result["examples"]) == limit:
                break
        if result["examples"]:
            result["status"] = "ok"
        for hotspot in hotspots[:1]:
            fields = ("path", "score", "source", "metric_deltas", "metric_source")
            compact = {key: hotspot[key] for key in fields if key in hotspot}
            if "metric_source" in compact:
                compact["metric_revision"] = hotspot.get("metric_revision", hotspot.get("revision"))
            bounded_add(result, "hotspots", compact, SEARCH_BYTES)
        result["truncated"] = len(result["hotspots"]) != len(hotspots)
        return self.receipt(result, files, ["retrieve", intent, limit, include_observed_repairs])
