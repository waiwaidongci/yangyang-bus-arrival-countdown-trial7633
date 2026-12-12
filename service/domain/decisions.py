"""Compute policy results and issue receipts fenced by both active versions."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import uuid

from .. import policy, rotation
from ..codec import payload_hash
from ..errors import ServiceError
from . import Availability, gates, releases
from .intake import identifier, revision


def _policy_digest():
    digest = sha256()
    for module in (policy, rotation):
        digest.update(Path(module.__file__).read_bytes())
    return digest.hexdigest()


POLICY_HASH = _policy_digest()


@dataclass(frozen=True, slots=True)
class Decision:
    generation: int
    gate_epoch: int
    release_manifest: str
    available: Availability
    source_size: int
    visible_size: int
    terms_hash: str
    terms: dict
    result: dict

    @property
    def result_hash(self):
        return payload_hash(self.result)

    def response(self):
        return {"generation": self.generation, "gate_epoch": self.gate_epoch,
                "policy_hash": POLICY_HASH, "release_manifest": self.release_manifest, "availability": self.available, "decision": self.result}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS decision_receipts (
            receipt TEXT PRIMARY KEY,
            generation INTEGER NOT NULL REFERENCES releases(generation),
            gate_epoch INTEGER NOT NULL,
            policy_hash TEXT NOT NULL,
            terms_hash TEXT NOT NULL,
            result_hash TEXT NOT NULL,
            used_count INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS decision_version ON decision_receipts(generation,gate_epoch)")


def active_rotation(documents, terms):
    """The rotation plan that covers this lane and lookup time, if any."""
    candidates = [document for document in documents
                  if document.get("kind") == "rotation" and document.get("lane") == terms["lane"]]
    for hour in sorted(candidates, key=lambda document: document["id"], reverse=True):
        try:
            plan = rotation.plan(hour)
        except ValueError:
            continue
        if rotation.moment_index(plan, terms["at"]) is None:
            continue
        return plan | {"row": hour["id"]}
    return None


def evaluate(db, body):
    terms = body.get("query")
    if not isinstance(terms, dict):
        raise ValueError("query must be a JSON object")
    current = releases.current(db)
    overlay = gates.snapshot(db)
    expected = body.get("expected_generation")
    expected_epoch = body.get("expected_epoch")
    if expected is not None and revision(expected, "expected_generation") != current:
        raise ServiceError(409, "generation_conflict", "Query expected a different release")
    if expected_epoch is not None and revision(expected_epoch, "expected_epoch") != overlay.epoch:
        raise ServiceError(409, "epoch_conflict", "Query expected a different exclusion epoch")
    all_rows = releases.rows_for(db, current)
    active = overlay.select(all_rows)
    query_terms = policy.query(terms)
    documents = [releases.payload(row) for row in active.values()]
    plan = active_rotation(documents, query_terms)
    result = policy.decide(documents, query_terms, plan)
    if not isinstance(result, dict) or not isinstance(result.get("used"), list):
        raise RuntimeError("Policy failed to emit an object with a list of consulted rows")
    used = result["used"]
    if any(not isinstance(item_id, str) or item_id not in active for item_id in used):
        raise RuntimeError("Policy included an unavailable row in its decision")
    if len(used) != len(set(used)):
        raise RuntimeError("Policy included a row more than once in its evidence list")
    if used:
        outcome = Availability.READY
    elif not all_rows:
        outcome = Availability.EMPTY_RELEASE
    elif not active:
        outcome = Availability.ALL_EXCLUDED
    else:
        outcome = Availability.NO_MATCH
    release = releases.metadata(db, current)
    return Decision(current, overlay.epoch, release["manifest"], outcome, len(all_rows),
                    len(active), payload_hash(terms), query_terms, result)


def issue(db, decision):
    receipt = uuid.uuid4().hex
    db.execute("INSERT INTO decision_receipts(receipt,generation,gate_epoch,policy_hash,terms_hash,result_hash,used_count) "
               "VALUES (?,?,?,?,?,?,?)",
               (receipt, decision.generation, decision.gate_epoch, POLICY_HASH, decision.terms_hash,
                decision.result_hash, len(decision.result["used"])))
    return receipt


def lookup_receipt(db, body):
    receipt = identifier(body.get("receipt"), "receipt")
    row = db.execute("SELECT * FROM decision_receipts WHERE receipt=?", (receipt,)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_receipt", "Decision receipt was not found")
    return row


def reasons_for(row, generation, gate_epoch):
    reasons = []
    if row["generation"] != generation:
        reasons.append("release_changed")
    if row["gate_epoch"] != gate_epoch:
        reasons.append("exclusions_changed")
    if row["policy_hash"] != POLICY_HASH:
        reasons.append("policy_changed")
    return reasons


def review(db, body):
    row = lookup_receipt(db, body)
    generation = releases.current(db)
    gate_epoch = gates.epoch(db)
    changes = reasons_for(row, generation, gate_epoch)
    status = {"receipt": row["receipt"], "valid": not changes, "reasons": changes,
              "generation": row["generation"], "gate_epoch": row["gate_epoch"],
              "current_generation": generation, "current_gate_epoch": gate_epoch,
              "created_at": row["created_at"], "used_count": row["used_count"]}
    if "query" not in body:
        return status
    if payload_hash(body["query"]) != row["terms_hash"]:
        raise ServiceError(409, "different_query", "Receipt was issued for a different query")
    if changes:
        return {**status, "verified": False}
    decision = evaluate(db, {"query": body["query"], "expected_generation": generation,
                             "expected_epoch": gate_epoch})
    if decision.result_hash != row["result_hash"]:
        return {**status, "valid": False, "reasons": ["result_changed"], "verified": False}
    return {**status, "verified": True, "result_hash": decision.result_hash}


def recent(db, body):
    limit = body.get("limit", 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1–100")
    after = body.get("before")
    if after is None:
        rows = db.execute("SELECT rowid,* FROM decision_receipts ORDER BY rowid DESC LIMIT ?", (limit,))
    else:
        cursor = revision(after, "before")
        rows = db.execute("SELECT rowid,* FROM decision_receipts WHERE rowid<? ORDER BY rowid DESC LIMIT ?",
                          (cursor, limit))
    current = releases.current(db)
    gate_epoch = gates.epoch(db)
    results = []
    for row in rows:
        reasons = reasons_for(row, current, gate_epoch)
        results.append({"sequence": row["rowid"], "receipt": row["receipt"], "used_count": row["used_count"],
                        "generation": row["generation"], "gate_epoch": row["gate_epoch"], "reasons": reasons})
    before = results[-1]["sequence"] if len(results) == limit else None
    return {"current_generation": current, "current_gate_epoch": gate_epoch, "receipts": results, "before": before}
