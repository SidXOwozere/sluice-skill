"""Score a measured candidate using a separate, captured Sluice MCP citation."""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from .sources import unique_keys, valid_path

RECEIPT_ID = re.compile(r"[a-f0-9]{64}")
DELTAS = ("complexity_delta", "hotspot_delta", "duplication_delta")


def object_value(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def required_text(values, key):
    value = values.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid {key}")
    return value


def file_scope(files):
    if not isinstance(files, list) or not files or not all(valid_path(path) for path in files):
        raise ValueError("File scope must list repository-relative paths")
    if len(set(files)) != len(files):
        raise ValueError("File scope contains duplicate paths")
    return set(files)


def verify_historical_rows(rows, limit):
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError("MCP evidence rows are missing or exceed the tool limit")
    for row in rows:
        if not valid_path(object_value(row, "MCP row").get("path")):
            raise ValueError("MCP evidence row has an invalid path")
        for field in ("metric_deltas", "regression_deltas"):
            if field == "regression_deltas" and field not in row:
                continue
            deltas = object_value(row.get(field), field)
            if set(deltas) != {"complexity", "hotspot"} or any(
                value is not None and type(value) is not int for value in deltas.values()
            ):
                raise ValueError(f"Invalid MCP {field}")


def cite_evidence(citation, scope, captured, require_bundle):
    citation = object_value(citation, "evidence citation")
    if scope != file_scope(citation.get("files")):
        raise ValueError("Evidence citation must cover all measured files")
    if captured is None:
        if require_bundle or citation.get("bundle_id") is not None:
            raise ValueError("Missing captured MCP evidence bundle")
        if "bundle_id" not in citation:
            raise ValueError("Evidence citation must declare bundle_id")
        return {"bundle_id": None, "files": sorted(scope),
                "unavailable_reason": required_text(citation, "unavailable_reason")}

    captured = object_value(captured, "MCP capture")
    arguments = object_value(captured.get("arguments"), "MCP request arguments")
    if captured.get("isError") or file_scope(arguments.get("files")) != scope:
        raise ValueError("MCP tool failed or its request scope differs from the measured files")
    required_text(arguments, "intent")
    result = object_value(captured.get("structuredContent"), "MCP structuredContent")
    bundle_id = required_text(result, "bundle_id")
    if not RECEIPT_ID.fullmatch(bundle_id) or citation.get("bundle_id") != bundle_id:
        raise ValueError("Missing or mismatched MCP bundle citation")
    if citation.get("unavailable_reason") is not None:
        raise ValueError("An available MCP bundle cannot be declared unavailable")
    if result.get("status") not in ("ok", "no_evidence") or type(result.get("requires_bundle")) is not bool:
        raise ValueError("Invalid Sluice planning bundle")
    examples, hotspots = result.get("examples"), result.get("hotspots")
    verify_historical_rows(examples, 8)
    verify_historical_rows(hotspots, 24)
    for row in examples:
        if not RECEIPT_ID.fullmatch(required_text(row, "id")):
            raise ValueError("Invalid locked evidence record ID")
    if any(row["path"] not in scope for row in hotspots):
        raise ValueError("MCP local hotspot is outside the captured request scope")
    # The MCP result is bounded and includes both measurements of linked pairs.
    return {"bundle_id": bundle_id, "files": sorted(scope), "unavailable_reason": None,
            "examples": examples, "hotspots": hotspots}


def measure_row(row):
    if any(type(row.get(key)) is not int for key in DELTAS):
        raise ValueError(f"{row['path']} requires three measured integer deltas")
    required_text(row, "duplication_unit")
    high_churn = row.get("high_churn_at_base")
    if type(high_churn) is not bool or "extraction" not in row:
        raise ValueError(f"{row['path']} needs base churn classification and an extraction assessment")
    extraction = row["extraction"]
    if extraction is not None:
        details = object_value(extraction, "extraction")
        required_text(details, "moved_code")
        if not valid_path(details.get("destination")):
            raise ValueError("An extraction needs a destination source file")
    sonar = row.get("sonar_findings_unchanged")
    if (sonar is not None and type(sonar) is not bool) or (row["hotspot_delta"] > 0 and sonar is None):
        raise ValueError(f"{row['path']} needs comparable Sonar findings for the hotspot rise")
    rules = []
    if row["complexity_delta"] > 3 and extraction is None:
        rules.append("complexity_without_extraction")
    if row["hotspot_delta"] > 0 and sonar:
        rules.append("hotspot_sonar_unchanged")
    if row["duplication_delta"] > 0 and high_churn:
        rules.append("duplication_high_churn")
    return [{"file": row["path"], "rule": rule} for rule in rules]


def valid_approval(approval, base, candidate, triggers, now):
    approval = object_value(approval, "owner approval")
    for key in ("owner", "reason", "approval_reference"):
        required_text(approval, key)
    expected = {(entry["file"], entry["rule"]) for entry in triggers}
    supplied = approval.get("triggers")
    if not isinstance(supplied, list) or any(
        not isinstance(row, dict) or set(row) != {"file", "rule"}
        or not all(isinstance(value, str) for value in row.values())
        for row in supplied
    ):
        raise ValueError("Owner approval must list the covered files and rules")
    scope = {(entry["file"], entry["rule"]) for entry in supplied}
    if approval.get("base") != base or approval.get("candidate") != candidate or scope != expected:
        raise ValueError("Owner approval does not match this candidate and its triggered rules")
    try:
        expiry = datetime.fromisoformat(required_text(approval, "expiry"))
    except ValueError:
        raise ValueError("Owner approval needs an ISO 8601 expiry") from None
    if expiry.tzinfo is None or expiry <= now:
        raise ValueError("Owner approval must have a future timezone-qualified expiry")
    return approval


def assess(change, captured=None, approval=None, *, require_bundle=False, now=None):
    """Return a release verdict. Historical citations never supply candidate measurements."""
    change = object_value(change, "candidate input")
    base = required_text(change, "base")
    candidate = required_text(change, "candidate")
    measurement = required_text(change, "measurement")
    files = change.get("files")
    if not isinstance(files, list):
        raise ValueError("Candidate files must be a list")
    rows = [object_value(row, "candidate file") for row in files]
    scope = file_scope([row.get("path") for row in rows])
    evidence = cite_evidence(change.get("evidence"), scope, captured, require_bundle)
    triggers = [trigger for row in rows for trigger in measure_row(row)]
    deltas = [row[key] for row in rows for key in DELTAS]
    score = "neutral"
    if triggers:
        score = "negative"
    elif min(deltas) < 0 and max(deltas) <= 0:
        score = "positive"
    result = {"base": base, "candidate": candidate, "measurement": measurement,
              "files": rows, "evidence": evidence, "triggers": triggers, "score": score,
              "action": "reverse" if triggers else "accept", "override": None, "release": not triggers}
    if approval is not None and triggers:
        try:
            validated = valid_approval(approval, base, candidate, triggers, now or datetime.now(timezone.utc))
        except ValueError as error:
            result["error"] = str(error)
        else:
            result.update(action="override", override=validated, release=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--change", required=True, type=Path, help="Candidate metrics and citation JSON")
    parser.add_argument("--bundle", type=Path, help="MCP request arguments and structuredContent JSON")
    parser.add_argument("--require-bundle", action="store_true", help="Fail if the MCP capture is absent")
    parser.add_argument("--approval", type=Path, help="Trusted, separate owner approval JSON")
    args = parser.parse_args()

    def read(path):
        if path is None:
            return None
        return object_value(json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys), path.name)

    try:
        verdict = assess(read(args.change), read(args.bundle), read(args.approval),
                         require_bundle=args.require_bundle)
    except (OSError, ValueError) as error:
        verdict = {"release": False, "error": str(error)}
    print(json.dumps(verdict, ensure_ascii=True, sort_keys=True))
    return 0 if verdict["release"] else 1


if __name__ == "__main__":
    sys.exit(main())
