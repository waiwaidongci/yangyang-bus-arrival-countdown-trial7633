"""Publish immutable releases from incremental changes with monotone rollback history."""
import json

from ..codec import payload_hash
from ..errors import ServiceError
from . import Operation, intake

MAX_ACTIVE_ROWS = 3000


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS releases (
            generation INTEGER PRIMARY KEY,
            previous_generation INTEGER REFERENCES releases(generation),
            source_generation INTEGER REFERENCES releases(generation),
            operation TEXT NOT NULL CHECK(operation IN ('initial','publish','rollback')),
            draft TEXT UNIQUE,
            manifest TEXT NOT NULL,
            item_count INTEGER NOT NULL CHECK(item_count >= 0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS release_head (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            generation INTEGER NOT NULL REFERENCES releases(generation)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS release_rows (
            generation INTEGER NOT NULL REFERENCES releases(generation),
            item_id TEXT NOT NULL,
            document TEXT NOT NULL,
            digest TEXT NOT NULL,
            introduced INTEGER NOT NULL REFERENCES releases(generation),
            PRIMARY KEY(generation,item_id)
        ) WITHOUT ROWID
    """)
    db.execute("CREATE INDEX IF NOT EXISTS item_release_history ON release_rows(item_id,generation)")
    db.execute("INSERT OR IGNORE INTO releases(generation,operation,manifest,item_count) VALUES (0,'initial',?,0)",
               (payload_hash([]),))
    db.execute("INSERT OR IGNORE INTO release_head VALUES (1,0)")


def current(db):
    return db.execute("SELECT generation FROM release_head WHERE singleton=1").fetchone()[0]


def metadata(db, generation):
    row = db.execute("SELECT * FROM releases WHERE generation=?", (generation,)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_generation", "The generation does not exist")
    return dict(row)


def rows_for(db, generation):
    rows = db.execute("SELECT item_id,document,digest,introduced FROM release_rows "
                      "WHERE generation=? ORDER BY item_id", (generation,))
    return {row["item_id"]: dict(row) for row in rows}


def payload(row):
    return json.loads(row["document"])


def require_head(db, body):
    expected = intake.revision(body.get("expected_generation"), "expected_generation")
    if current(db) != expected:
        raise ServiceError(409, "generation_conflict", "Refresh the current generation before writing")
    return expected


def merge(base, changes, introduced):
    result = base.copy()
    for change in changes:
        item_id = change["item_id"]
        if change["operation"] == Operation.WITHDRAW:
            if item_id not in result:
                raise ServiceError(409, "unknown_withdrawal", f"No active row named {item_id}")
            del result[item_id]
            continue
        existing = result.get(item_id)
        if existing is not None and existing["digest"] == change["digest"]:
            continue
        result[item_id] = {key: change[key] for key in ("item_id", "document", "digest")}
        result[item_id]["introduced"] = introduced
    return result


def manifest(items):
    return payload_hash([[name, items[name]["digest"]] for name in sorted(items)])


def write(db, previous, source, kind, draft, items):
    if len(items) > MAX_ACTIVE_ROWS:
        raise ServiceError(409, "release_capacity", f"A release can contain at most {MAX_ACTIVE_ROWS} rows")
    generation = previous + 1
    digest = manifest(items)
    db.execute("INSERT INTO releases(generation,previous_generation,source_generation,operation,draft,manifest,item_count) "
               "VALUES (?,?,?,?,?,?,?)", (generation, previous, source, kind, draft, digest, len(items)))
    db.executemany("INSERT INTO release_rows VALUES (?,?,?,?,?)",
                   ((generation, name, row["document"], row["digest"], row["introduced"])
                    for name, row in sorted(items.items())))
    db.execute("UPDATE release_head SET generation=? WHERE singleton=1", (generation,))
    return metadata(db, generation)


def publish(db, body):
    name = intake.identifier(body.get("draft"), "draft")
    previous = require_head(db, body)
    draft = intake.load_draft(db, name)
    if draft["published_generation"] is not None:
        raise ServiceError(409, "closed_draft", "The draft already has a release")
    if draft["base_generation"] != previous:
        raise ServiceError(409, "stale_draft", "The active generation advanced after intake")
    pending = intake.pending(db, name)
    if not pending:
        raise ServiceError(409, "empty_draft", "Stage an accepted change before publishing")
    result = merge(rows_for(db, previous), pending, previous + 1)
    if manifest(result) == metadata(db, previous)["manifest"]:
        raise ServiceError(409, "no_effect", "The draft does not change active content")
    release = write(db, previous, previous, "publish", name, result)
    db.execute("UPDATE drafts SET published_generation=? WHERE name=?", (release["generation"], name))
    return release


def rollback(db, body):
    previous = require_head(db, body)
    target = intake.revision(body.get("target_generation"), "target_generation")
    if target >= previous:
        raise ServiceError(409, "invalid_rollback", "Rollback requires an older generation")
    history = metadata(db, target)
    if history["manifest"] == metadata(db, previous)["manifest"]:
        raise ServiceError(409, "no_effect", "The target already matches active content")
    return write(db, previous, target, "rollback", None, rows_for(db, target))


def history(db, body):
    limit = body.get("limit", 10)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1–100")
    before = body.get("before_generation")
    if before is None:
        rows = db.execute("SELECT * FROM releases ORDER BY generation DESC LIMIT ?", (limit,))
    else:
        before = intake.revision(before, "before_generation")
        rows = db.execute("SELECT * FROM releases WHERE generation<? ORDER BY generation DESC LIMIT ?", (before, limit))
    releases = [dict(row) for row in rows]
    return {"current_generation": current(db), "releases": releases,
            "before_generation": releases[-1]["generation"] if len(releases) == limit else None}
