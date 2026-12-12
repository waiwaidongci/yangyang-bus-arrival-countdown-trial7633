"""Apply a live exclusion overlay that survives publication and rollback."""
from dataclasses import dataclass

from ..errors import ServiceError
from .intake import identifier, revision


@dataclass(frozen=True, slots=True)
class Overlay:
    epoch: int
    excluded: frozenset[str]

    def select(self, rows):
        return {item_id: row for item_id, row in rows.items() if item_id not in self.excluded}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS gate_head (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            epoch INTEGER NOT NULL CHECK(epoch>=0)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS gate_events (
            epoch INTEGER PRIMARY KEY,
            item_id TEXT NOT NULL,
            excluded INTEGER NOT NULL CHECK(excluded IN (0,1)),
            reason TEXT NOT NULL,
            release_generation INTEGER NOT NULL REFERENCES releases(generation),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS gate_states (
            item_id TEXT PRIMARY KEY,
            epoch INTEGER NOT NULL UNIQUE REFERENCES gate_events(epoch),
            excluded INTEGER NOT NULL CHECK(excluded IN (0,1))
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS gate_active ON gate_states(excluded,item_id)")
    db.execute("CREATE INDEX IF NOT EXISTS gate_item_history ON gate_events(item_id,epoch)")
    db.execute("INSERT OR IGNORE INTO gate_head VALUES (1,0)")


def epoch(db):
    return db.execute("SELECT epoch FROM gate_head WHERE singleton=1").fetchone()[0]


def snapshot(db):
    excluded = frozenset(row[0] for row in db.execute("SELECT item_id FROM gate_states WHERE excluded=1"))
    return Overlay(epoch(db), excluded)


def explain(db, body):
    item_id = identifier(body.get("id"), "id")
    current = db.execute("""
        SELECT event.* FROM gate_events AS event
        JOIN gate_states AS state ON event.epoch=state.epoch WHERE state.item_id=?
    """, (item_id,)).fetchone()
    items = [dict(row) for row in db.execute(
        "SELECT * FROM gate_events WHERE item_id=? ORDER BY epoch DESC LIMIT 10", (item_id,),
    )]
    if current is None:
        return {"id": item_id, "excluded": False, "event": None, "history": [], "epoch": epoch(db)}
    return {"id": item_id, "excluded": bool(current["excluded"]), "event": dict(current),
            "history": items, "epoch": epoch(db)}


def normalize_reason(value):
    if not isinstance(value, str):
        raise ValueError("reason must be text")
    word = value.strip()
    if not 3 <= len(word) <= 160 or not word.isprintable():
        raise ValueError("reason must contain 3–160 printable characters")
    return word


def transition(db, body, generation, exclude):
    item_id = identifier(body.get("id"), "id")
    reason = normalize_reason(body.get("reason"))
    expected = revision(body.get("expected_epoch"), "expected_epoch")
    before = epoch(db)
    if expected != before:
        raise ServiceError(409, "epoch_conflict", "Exclusion state advanced. Inspect it before retrying.")
    old = db.execute("SELECT excluded,epoch FROM gate_states WHERE item_id=?", (item_id,)).fetchone()
    if old is None and not exclude:
        raise ServiceError(409, "never_excluded", "This item has no exclusion to lift")
    if old and bool(old["excluded"]) == exclude:
        return {"id": item_id, "excluded": exclude, "epoch": before,
                "item_epoch": old["epoch"], "changed": False}
    known = db.execute("SELECT 1 FROM release_rows WHERE item_id=? LIMIT 1", (item_id,)).fetchone()
    if not known:
        raise ServiceError(404, "unknown_item", "The item has never been published")
    after = before + 1
    db.execute("INSERT INTO gate_events(epoch,item_id,excluded,reason,release_generation) VALUES (?,?,?,?,?)",
               (after, item_id, exclude, reason, generation))
    db.execute("""
        INSERT INTO gate_states VALUES (?,?,?)
        ON CONFLICT(item_id) DO UPDATE SET epoch=excluded.epoch,excluded=excluded.excluded
    """, (item_id, after, exclude))
    db.execute("UPDATE gate_head SET epoch=? WHERE singleton=1", (after,))
    return {"id": item_id, "excluded": exclude, "epoch": after, "item_epoch": after, "changed": True}


def changes(db, body):
    after = revision(body.get("after_epoch", 0), "after_epoch")
    limit = body.get("limit", 25)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1–100")
    active = epoch(db)
    if after > active:
        raise ServiceError(409, "future_epoch", "Exclusion cursor is ahead of the active epoch")
    events = [dict(row) for row in db.execute(
        "SELECT * FROM gate_events WHERE epoch>? ORDER BY epoch LIMIT ?", (after, limit),
    )]
    cursor = events[-1]["epoch"] if events else after
    excluded_count = db.execute("SELECT count(*) FROM gate_states WHERE excluded=1").fetchone()[0]
    return {"epoch": active, "after_epoch": cursor, "has_more": cursor < active,
            "excluded_count": excluded_count, "events": events}


def reconcile(db, body, generation):
    # The caller sends a consistent set of changes from one fulfillment message.
    expected = revision(body.get("expected_epoch"), "expected_epoch")
    if expected != epoch(db):
        raise ServiceError(409, "epoch_conflict", "Exclusion state advanced before reconciliation")
    changes = body.get("items")
    if not isinstance(changes, list) or not 1 <= len(changes) <= 50:
        raise ValueError("items needs 1–50 entries")
    reviewed = {}
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError("Each exclusion change must be an object")
        item_id = identifier(change.get("id"), "id")
        excluded = change.get("excluded")
        if type(excluded) is not bool or item_id in reviewed:
            raise ValueError("Changes require a boolean exclusion and unique item IDs")
        reviewed[item_id] = (excluded, normalize_reason(change.get("reason")))
    result = []
    for item_id, (excluded, reason) in reviewed.items():
        applied = transition(db, {"id": item_id, "reason": reason, "expected_epoch": expected},
                             generation, excluded)
        result.append(applied)
        expected = applied["epoch"]
    return {"epoch": expected, "items": result, "changed": sum(item["changed"] for item in result)}
