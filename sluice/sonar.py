"""Freeze completed SonarQube Server analyses, using read-only Web API calls."""

import json
import os
import re
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .sources import SHA, label, unique_keys, valid_path
from .store import canonical, digest

PAGE_SIZE = 500
ISSUE_STATUSES = "OPEN,CONFIRMED,ACCEPTED,FALSE_POSITIVE,FIXED"
ACTIVE = {"OPEN", "CONFIRMED", "REOPENED"}
EXCLUDED = {"ACCEPTED", "FALSE_POSITIVE", "RESOLVED", "REMOVED"}
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def connect(url, token, *, allow_loopback_http=False):
    origin = urlsplit(url)
    loopback = (allow_loopback_http and origin.scheme == "http"
                and origin.hostname in {"127.0.0.1", "::1"})
    if ((origin.scheme != "https" and not loopback) or not origin.hostname
            or origin.username is not None or origin.query or origin.fragment):
        raise ValueError("SonarQube URL must use HTTPS, with credentials supplied separately")
    if not token:
        raise ValueError("Set SONAR_TOKEN to a credential with Browse access to the project")
    opener = (build_opener(NoRedirect(), ProxyHandler({})) if loopback
              else build_opener(NoRedirect()))

    def fetch(endpoint, params):
        request = Request(
            f"{url.rstrip('/')}/{endpoint}" + (f"?{urlencode(params)}" if params else ""),
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with opener.open(request, timeout=30) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            raise ValueError(f"SonarQube {endpoint} returned HTTP {error.code}") from None
        except (URLError, TimeoutError):
            raise ValueError(f"SonarQube {endpoint} could not be reached") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError(f"SonarQube {endpoint} response exceeded the capture limit")
        if endpoint == "api/server/version":
            return raw.decode("ascii").strip()
        return json.loads(raw, object_pairs_hook=unique_keys)

    return fetch


def paginated(fetch, endpoint, params, field):
    seen = set()
    expected = None
    for page in range(1, 201):
        response = fetch(endpoint, {**params, "p": page, "ps": PAGE_SIZE})
        total = response["paging"]["total"]
        rows = response[field]
        if (type(total) is not int or total < 0 or not isinstance(rows, list)
                or (expected is not None and expected != total)
                or (field == "issues" and total >= 10_000)):
            raise ValueError(f"Incomplete SonarQube {field} pagination")
        expected = total
        for row in rows:
            key = row["key"]
            if key in seen or len(seen) >= expected:
                raise ValueError(f"Incomplete SonarQube {field} pagination")
            seen.add(key)
            yield row
        if len(seen) == expected:
            return
        if len(rows) != PAGE_SIZE:
            break
    raise ValueError(f"Incomplete SonarQube {field} pagination")


def file_data(fetch, project, scope):
    endpoint = "api/measures/component_tree"
    params = {**scope, "component": project, "metricKeys": "complexity",
              "qualifiers": "FIL", "strategy": "leaves"}
    files = {}
    mapping = {}
    for row in paginated(fetch, endpoint, params, "components"):
        path = row["path"]
        values = [item["value"] for item in row["measures"] if item["metric"] == "complexity"]
        if not valid_path(path) or path in files or len(values) != 1 or not re.fullmatch(r"\d+", values[0]):
            raise ValueError("Missing or ambiguous SonarQube file complexity")
        mapping[row["key"]] = path
        files[path] = {"complexity": int(values[0]), "issues": {}, "excluded_issues": []}
    if not files:
        raise ValueError("SonarQube capture contains no measured files")

    params = {**scope, "componentKeys": project, "issueStatuses": ISSUE_STATUSES}
    for row in paginated(fetch, "api/issues/search", params, "issues"):
        if (row.get("external") or (row.get("type") != "CODE_SMELL" and
                not any(impact["softwareQuality"] == "MAINTAINABILITY"
                        for impact in row.get("impacts", [])))):
            continue
        path = mapping.get(row["component"])
        if path is None:
            # Project-level findings and files with no comparable complexity are outside this adapter.
            continue
        file = files[path]
        rule = row["rule"]
        state = row.get("issueStatus") or row.get("status")
        if not label(rule):
            raise ValueError("Invalid SonarQube rule identity")
        if state in ACTIVE:
            file["issues"][rule] = file["issues"].get(rule, 0) + 1
        elif state in EXCLUDED or row.get("resolution") == "REMOVED":
            file["excluded_issues"].append(rule)
        elif state != "FIXED" and not (state == "CLOSED" and row.get("resolution") == "FIXED"):
            raise ValueError("Unsupported SonarQube issue status")
    for file in files.values():
        file["excluded_issues"] = sorted(set(file["excluded_issues"]))
    return files


def capture(fetch, project, branch, revision, config_digest):
    if not SHA.fullmatch(revision) or not re.fullmatch(r"[0-9a-f]{64}", config_digest):
        raise ValueError("Supply the full Git revision and a SHA-256 of the scanner configuration")
    scope = {"branch": branch} if branch else {}

    def latest():
        rows = fetch("api/project_analyses/search", {**scope, "project": project, "p": 1, "ps": 1})
        analyses = rows["analyses"]
        if not analyses or not label(analyses[0].get("key")):
            raise ValueError("No completed SonarQube analysis is available")
        return analyses[0]["key"], analyses[0].get("revision")

    analysis = latest()
    if analysis[1] != revision:
        raise ValueError("Latest SonarQube analysis does not match the requested Git revision")
    version = fetch("api/server/version", {})
    if not label(version):
        raise ValueError("Invalid SonarQube server version")
    files = file_data(fetch, project, scope)
    repeated = file_data(fetch, project, scope)
    if latest() != analysis or files != repeated or fetch("api/server/version", {}) != version:
        raise ValueError("SonarQube data changed during capture. Retry against a stable analysis.")
    return {
        "schema": 1, "revision": revision, "analysis": analysis[0], "scanner": "sonarqube",
        "profile": digest([version, config_digest]), "complete": True, "files": files,
    }


def write_capture(target, capture_data):
    data = (canonical(capture_data) + "\n").encode("ascii")
    with tempfile.NamedTemporaryFile(dir=target.parent) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, target)
        except FileExistsError:
            if target.read_bytes() != data:
                raise ValueError("Capture already exists and would be unsafe to overwrite") from None
            return False
    return True
