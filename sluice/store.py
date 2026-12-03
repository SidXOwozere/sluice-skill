"""Canonical records and the collector's transactional SQLite boundary."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def seal(payload):
    record = {"schema": 1, **payload}
    return {"id": digest(record), **record}


@contextmanager
def database(path, *, writer=False):
    if writer:
        connection = sqlite3.connect(path, timeout=30)
    else:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        connection.execute("PRAGMA recursive_triggers = ON")
        if writer:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS records (
                    id TEXT PRIMARY KEY, repo TEXT NOT NULL, kind TEXT NOT NULL,
                    payload TEXT NOT NULL
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS records_scope ON records(repo, kind, id);
                CREATE TRIGGER IF NOT EXISTS immutable_update BEFORE UPDATE ON records
                    BEGIN SELECT RAISE(ABORT, 'immutable record'); END;
                CREATE TRIGGER IF NOT EXISTS immutable_delete BEFORE DELETE ON records
                    BEGIN SELECT RAISE(ABORT, 'immutable record'); END;
                CREATE TRIGGER IF NOT EXISTS immutable_replace BEFORE INSERT ON records
                    WHEN EXISTS (SELECT 1 FROM records WHERE id = NEW.id)
                    BEGIN SELECT RAISE(ABORT, 'immutable record'); END;
                CREATE TABLE IF NOT EXISTS git_cache (
                    scope TEXT NOT NULL, revision TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (scope, revision)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS captures (
                    repo TEXT NOT NULL, revision TEXT NOT NULL, digest TEXT NOT NULL,
                    PRIMARY KEY (repo, revision)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS progress (
                    repo TEXT PRIMARY KEY, identity TEXT NOT NULL, tip TEXT NOT NULL,
                    inputs TEXT NOT NULL, summary TEXT NOT NULL, paths TEXT NOT NULL
                ) WITHOUT ROWID;
            """)
            connection.execute("BEGIN IMMEDIATE")
        else:
            connection.execute("BEGIN")
        with connection:
            yield connection
    finally:
        connection.close()


def append(connection, records):
    changes = connection.total_changes
    connection.executemany(
        "INSERT INTO records SELECT ?, ?, ?, ? WHERE NOT EXISTS "
        "(SELECT 1 FROM records WHERE id = ?)",
        ((record["id"], record["repo"], record["kind"], canonical(record), record["id"])
         for record in records),
    )
    return connection.total_changes - changes


def verify_export(stream, expected=None):
    checksum = hashlib.sha256()
    previous = ""
    count = 0
    for line in stream:
        record = json.loads(line)
        record_id = record.pop("id")
        if (not isinstance(record_id, str) or record_id <= previous
                or digest(record) != record_id
                or (canonical({"id": record_id, **record}) + "\n").encode("ascii") != line):
            raise ValueError("Invalid, noncanonical or unordered evidence record")
        previous = record_id
        checksum.update(line)
        count += 1
    actual = checksum.hexdigest()
    if expected is not None and actual != expected:
        raise ValueError("Export digest does not match the retained manifest")
    return {"sha256": actual, "records": count}
