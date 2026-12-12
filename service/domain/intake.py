"""Stage source rows and record identifiable validation failures by draft."""
from dataclasses import dataclass
import re

from .. import policy
from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import Operation

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}\Z")
MAX_BATCH_ROWS = 150


@dataclass(frozen=True, slots=True)
class Change:
    identifier: str
    operation: Operation
    document: str | None
    digest: str


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS drafts (
            name TEXT PRIMARY KEY,
            base_generation INTEGER NOT NULL REFERENCES releases(generation),
            published_generation INTEGER REFERENCES releases(generation),
            opened_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS changes (
            draft TEXT NOT NULL REFERENCES drafts(name),
            item_id TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('upsert','withdraw')),
            document TEXT,
            digest TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            PRIMARY KEY(draft, item_id),
            UNIQUE(draft, ordinal),
            CHECK((operation = 'upsert') = (document IS NOT NULL))
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rejected_rows (
            draft TEXT NOT NULL REFERENCES drafts(name),
            digest TEXT NOT NULL,
            error TEXT NOT NULL,
            seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(draft, digest, error)
        )
    """)


def identifier(value, field):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field} must use 1–96 ASCII identifier characters")
    return value


def revision(value, field):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError(f"{field} must be a nonnegative signed 64-bit revision")
    return value


def change_for(row):
    if not isinstance(row, dict):
        raise ValueError("Each row must be an object")
    item_id = identifier(row.get("id"), "id")
    operation = Operation(row.get("op", "upsert"))
    if operation == Operation.WITHDRAW:
        if set(row) - {"id", "op"}:
            raise ValueError("A withdrawal contains only id and op")
        return Change(item_id, operation, None, payload_hash({"id": item_id, "op": operation}))
    data = {key: value for key, value in row.items() if key != "op"}
    try:
        normalized = policy.validate(data)
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Invalid source row: {exc}") from exc
    if not isinstance(normalized, dict) or normalized.get("id") != item_id:
        raise RuntimeError("Source normalization must preserve the item id")
    return Change(item_id, operation, encode(normalized), payload_hash(normalized))


def load_draft(db, name):
    draft = db.execute("SELECT * FROM drafts WHERE name=?", (name,)).fetchone()
    if draft is None:
        raise ServiceError(404, "unknown_draft", "Draft was never staged")
    return draft


def stage(db, body, active_generation):
    name = identifier(body.get("draft"), "draft")
    base = revision(body.get("base_generation", active_generation), "base_generation")
    rows = body.get("rows")
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BATCH_ROWS:
        raise ValueError(f"rows needs 1–{MAX_BATCH_ROWS} entries")
    replace = body.get("replace", False)
    if type(replace) is not bool:
        raise ValueError("replace must be a boolean")
    if base != active_generation:
        raise ServiceError(409, "stale_draft", "Rebuild the draft against the active generation")
    db.execute("INSERT OR IGNORE INTO drafts(name,base_generation) VALUES (?,?)", (name, base))
    draft = load_draft(db, name)
    if draft["published_generation"] is not None:
        raise ServiceError(409, "closed_draft", "A published draft cannot be edited")
    if draft["base_generation"] != base:
        raise ServiceError(409, "stale_draft", "Rebuild the draft against the active generation")

    ordinal = db.execute("SELECT coalesce(max(ordinal),0) FROM changes WHERE draft=?", (name,)).fetchone()[0]
    accepted, rejected, touched = [], [], set()
    for offset, row in enumerate(rows, 1):
        try:
            change = change_for(row)
            if change.identifier in touched:
                raise ValueError("Duplicate item in this submission")
            touched.add(change.identifier)
            before = db.execute("SELECT digest, ordinal FROM changes WHERE draft=? AND item_id=?",
                                (name, change.identifier)).fetchone()
            if before and before["digest"] == change.digest:
                accepted.append({"id": change.identifier, "status": "unchanged"})
                continue
            if before and not replace:
                raise ValueError("A different change for this item already exists in the draft")
            if before is None:
                ordinal += 1
            position = before["ordinal"] if before else ordinal
            db.execute("""
                INSERT INTO changes VALUES (?,?,?,?,?,?)
                ON CONFLICT(draft,item_id) DO UPDATE SET
                  operation=excluded.operation, document=excluded.document, digest=excluded.digest
            """, (name, change.identifier, change.operation, change.document, change.digest, position))
            accepted.append({"id": change.identifier, "status": "replaced" if before else "staged"})
        except ValueError as exc:
            reason = str(exc)[:180]
            rejected.append({"offset": offset, "reason": reason})
            db.execute("INSERT OR IGNORE INTO rejected_rows(draft,digest,error) VALUES (?,?,?)",
                       (name, payload_hash(row), reason))
    return {"draft": name, "base_generation": base, "accepted": accepted, "rejected": rejected}


def pending(db, name):
    return [dict(row) for row in db.execute(
        "SELECT item_id,operation,document,digest FROM changes WHERE draft=? ORDER BY ordinal", (name,))]


def inspect(db, body):
    name = identifier(body.get("draft"), "draft")
    draft = load_draft(db, name)
    revisions = [{key: row[key] for key in ("item_id", "operation", "digest")}
                 for row in pending(db, name)]
    quarantine = [dict(row) for row in db.execute(
        "SELECT digest,error,seen_at FROM rejected_rows WHERE draft=? ORDER BY rowid LIMIT 150", (name,))]
    total = db.execute("SELECT count(*) FROM rejected_rows WHERE draft=?", (name,)).fetchone()[0]
    return {**dict(draft), "changes": revisions, "quarantine": quarantine, "quarantined_total": total}
