"""Trial-release planning for the evening-peak countdown rotation.

The dispatcher submits the proposed transfer batches and pause candidates with
the trial review.  The service plans the arrangement once, stores it under that
review number, and reports the two counts together with the slate every pause
combination should show.  The plan is derived only from the rotation content, so
publication and every later lookup resolve the same slots.
"""
import json

from .. import rotation as planner
from ..codec import payload_hash
from ..errors import ServiceError
from . import intake


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rotation_plans (
            review TEXT PRIMARY KEY,
            draft TEXT NOT NULL,
            item_id TEXT NOT NULL,
            generation INTEGER,
            content_hash TEXT NOT NULL,
            plan TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)


def rotation_rows(changes):
    rows = []
    for change in changes:
        if change["operation"] != "upsert":
            continue
        document = json.loads(change["document"])
        if document.get("kind") == "rotation":
            rows.append(document)
    return rows


def plan_for(draft_changes, overrides):
    """Combine a staged rotation row with dispatcher overrides and plan it."""
    rows = rotation_rows(draft_changes)
    if not rows:
        raise ServiceError(409, "no_rotation", "The draft has no rotation row to plan")
    if len(rows) > 1:
        raise ServiceError(409, "ambiguous_rotation", "The draft declares more than one rotation")
    document = rows[0]
    merged = {**document, **overrides}
    normalized = planner.normalize(merged)
    plan_value = planner.plan(normalized)
    return document["id"], payload_hash(normalized), plan_value


def remember(db, review, draft, item_id, generation, content_hash, plan_value):
    prior = db.execute("SELECT content_hash, plan FROM rotation_plans WHERE review=?", (review,)).fetchone()
    if prior and prior["content_hash"] != content_hash:
        raise ServiceError(409, "review_conflict", "This review number already planned other content")
    payload = json.dumps(plan_value, sort_keys=True, separators=(",", ":"))
    if prior is None:
        db.execute(
            "INSERT INTO rotation_plans(review,draft,item_id,generation,content_hash,plan) "
            "VALUES (?,?,?,?,?,?)",
            (review, draft, item_id, generation, content_hash, payload),
        )
    else:
        db.execute("UPDATE rotation_plans SET generation=? WHERE review=?", (generation, review))
    return report(db, review)


def publish(db, review, generation):
    db.execute("UPDATE rotation_plans SET generation=? WHERE review=?", (generation, review))


def report(db, review):
    row = db.execute("SELECT * FROM rotation_plans WHERE review=?", (review,)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_review", "No rotation plan was recorded for this review")
    plan_value = json.loads(row["plan"])
    stamped = generation_plan(db, row["item_id"], row["generation"])
    if stamped is not None:
        plan_value = stamped
    return {
        "review": row["review"],
        "draft": row["draft"],
        "row": row["item_id"],
        "review_generation": row["generation"],
        "benefit": plan_value["benefit"],
        "worst_case": plan_value["worst_case"],
        "rounds": plan_value["rounds"],
        "pauses": plan_value["pauses"],
        "scenarios": plan_value["scenarios"],
    }


def generation_plan(db, item_id, generation):
    """Plan exactly as published, if the row is live in that generation."""
    if generation is None:
        return None
    row = db.execute("SELECT document FROM release_rows WHERE generation=? AND item_id=?",
                     (generation, item_id)).fetchone()
    if row is None:
        return None
    document = json.loads(row["document"])
    if document.get("kind") != "rotation":
        return None
    return planner.plan(document)


def lookup(db, body):
    return report(db, intake.identifier(body.get("review"), "review"))
