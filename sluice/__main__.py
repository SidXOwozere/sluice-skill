"""Sluice's local operator commands."""

import argparse
import asyncio
import os
import sqlite3
import sys
from pathlib import Path

from . import recheck
from .collector import collect
from .store import canonical, database, verify_export


def main():
    parser = argparse.ArgumentParser(prog="sluice", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect_args = commands.add_parser("collect", help="Collate repository history and saved scanner exports")
    collect_args.add_argument("--config", type=Path, default=Path("repos.yaml"))
    collect_args.add_argument("--db", type=Path, required=True)
    export_args = commands.add_parser("export", help="Write canonical JSONL to stdout")
    export_args.add_argument("--db", type=Path, required=True)
    verify_args = commands.add_parser("verify", help="Check record IDs and the canonical export digest")
    verify_args.add_argument("--export", type=Path, required=True)
    verify_args.add_argument("--sha256")
    index_args = commands.add_parser("index", help="Publish a read-only retrieval snapshot")
    index_args.add_argument("--db", type=Path, required=True)
    index_args.add_argument("--index", type=Path, required=True)
    serve_args = commands.add_parser("serve", help="Serve read-only evidence over MCP stdio")
    serve_args.add_argument("--index", type=Path, required=True)
    serve_args.add_argument("--repo", required=True)
    serve_args.add_argument("--allow-repo", action="append", default=[])
    sonar_args = commands.add_parser("capture-sonar", help="Freeze the latest completed SonarQube analysis")
    sonar_args.add_argument("--url", required=True)
    sonar_args.add_argument("--project", required=True)
    sonar_args.add_argument("--branch")
    sonar_args.add_argument("--allow-loopback-http", action="store_true",
                            help="Allow plain HTTP to numeric loopback for a local pilot")
    sonar_args.add_argument("--revision", required=True)
    sonar_args.add_argument("--config-sha256", required=True)
    sonar_args.add_argument("--directory", type=Path, required=True)
    recheck.add_arguments(commands.add_parser("recheck", help="Remeasure a staged tree or immutable CI commit"))
    args = parser.parse_args()
    try:
        if args.command == "recheck":
            return recheck.run(args)
        if args.command == "collect":
            result = collect(args.config, args.db)
            print(canonical(result))
            for failure in result["failures"]:
                print(f"{failure['repo']}: {failure['error']}", file=sys.stderr)
            return int(bool(result["failures"]))
        if args.command == "export":
            with database(args.db) as connection:
                for (payload,) in connection.execute("SELECT payload FROM records ORDER BY id"):
                    print(payload)
            return 0
        if args.command == "index":
            from .retrieval import build_index
            print(canonical(build_index(args.db, args.index)))
            return 0
        if args.command == "serve":
            from .server import serve
            asyncio.run(serve(args.index, args.repo, args.allow_repo))
            return 0
        if args.command == "capture-sonar":
            from .sonar import capture, connect, write_capture
            fetch = connect(args.url, os.environ.get("SONAR_TOKEN"),
                            allow_loopback_http=args.allow_loopback_http)
            data = capture(fetch, args.project, args.branch, args.revision, args.config_sha256)
            destination = args.directory / f"{data['revision']}.json"
            print(canonical({"revision": data["revision"], "analysis": data["analysis"],
                             "written": write_capture(destination, data)}))
            return 0
        with args.export.open("rb") as stream:
            print(canonical(verify_export(stream, args.sha256)))
        return 0
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as error:
        print(f"sluice: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
