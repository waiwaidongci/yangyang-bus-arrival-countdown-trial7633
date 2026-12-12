"""Read release-aware decision coverage and diagnose changes without query content."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from statistics import fmean

from ..codec import payload_hash
from ..errors import ServiceError
from . import Availability, gates, releases
from .intake import revision

MAX_WINDOW = 500


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS lookup_observations (
            sequence INTEGER PRIMARY KEY,
            generation INTEGER NOT NULL REFERENCES releases(generation),
            gate_epoch INTEGER NOT NULL,
            availability TEXT NOT NULL,
            source_size INTEGER NOT NULL,
            visible_size INTEGER NOT NULL,
            used_size INTEGER NOT NULL,
            terms_hash TEXT NOT NULL,
            result_hash TEXT NOT NULL,
            mode TEXT NOT NULL DEFAULT 'timetable',
            board TEXT,
            time TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK(0 <= used_size AND used_size <= visible_size AND visible_size <= source_size)
        )
    """)
    columns = {row["name"] for row in db.execute("PRAGMA table_info(lookup_observations)")}
    for name, declaration in (("mode", "TEXT NOT NULL DEFAULT 'timetable'"), ("board", "TEXT")):
        if name not in columns:
            db.execute(f"ALTER TABLE lookup_observations ADD COLUMN {name} {declaration}")
    db.execute("CREATE INDEX IF NOT EXISTS observation_release ON lookup_observations(generation,sequence)")
    db.execute("CREATE INDEX IF NOT EXISTS observation_query ON lookup_observations(terms_hash,generation,sequence)")
    db.execute("CREATE INDEX IF NOT EXISTS observation_board ON lookup_observations(board,generation)")


def record(db, decision):
    used = len(decision.result["used"])
    terms = decision.terms
    rotation = decision.result.get("rotation") or {}
    # One broadcast per physical board per round: repeats collapse onto this key.
    anchor = rotation.get("at", terms["at"])
    board = payload_hash({"cluster": terms["cluster"], "stop": terms["stop"],
                          "lane": terms["lane"], "round": anchor})
    cursor = db.execute("""
        INSERT INTO lookup_observations(generation,gate_epoch,availability,source_size,
             visible_size,used_size,terms_hash,result_hash,mode,board) VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (decision.generation, decision.gate_epoch, decision.available, decision.source_size,
          decision.visible_size, used, decision.terms_hash, decision.result_hash,
          decision.result.get("mode", "timetable"), board))
    return cursor.lastrowid


@dataclass(slots=True)
class Summary:
    statuses: Counter = field(default_factory=Counter)
    source: list = field(default_factory=list)
    visible: list = field(default_factory=list)
    used: list = field(default_factory=list)
    epochs: Counter = field(default_factory=Counter)
    boards: dict = field(default_factory=dict)

    def collect(self, row):
        self.statuses[row["availability"]] += 1
        self.source.append(row["source_size"])
        self.visible.append(row["visible_size"])
        self.used.append(row["used_size"])
        self.epochs[row["gate_epoch"]] += 1
        if row["board"] is not None:
            # A physical board under one message state counts once, however many
            # times it was polled; distinct exclusion epochs are distinct broadcasts.
            key = (row["generation"], row["gate_epoch"], row["board"])
            seen = self.boards.get(key)
            if seen is None or row["sequence"] < seen[0]:
                self.boards[key] = (row["sequence"], row["mode"])

    def to_json(self):
        total = len(self.used)
        ready = self.statuses[Availability.READY]
        average = lambda numbers: round(fmean(numbers), 6) if total else None
        boards = len(self.boards)
        countdown = sum(mode == "countdown" for _, mode in self.boards.values())
        return {"total": total, "ready_rate": round(ready / total, 6) if total else None,
                "statuses": {status.value: self.statuses[status] for status in Availability},
                "average_source_size": average(self.source), "average_visible_size": average(self.visible),
                "average_used_size": average(self.used),
                "boards": boards, "countdown_boards": countdown,
                "countdown_rate": round(countdown / boards, 6) if boards else None,
                "gate_epochs": [{"epoch": epoch, "total": self.epochs[epoch]} for epoch in sorted(self.epochs)]}


def selection(db, body):
    window = body.get("window", 100)
    if type(window) is not int or not 1 <= window <= MAX_WINDOW:
        raise ValueError(f"window must be 1–{MAX_WINDOW}")
    until = body.get("before_sequence")
    if until is not None:
        until = revision(until, "before_sequence")
    generation = body.get("generation")
    if generation is not None:
        generation = revision(generation, "generation")
        releases.metadata(db, generation)
    clauses = []
    params = []
    if until is not None:
        clauses.append("sequence < ?")
        params.append(until)
    if generation is not None:
        clauses.append("generation = ?")
        params.append(generation)
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    rows = db.execute(f"SELECT * FROM lookup_observations {where} ORDER BY sequence DESC LIMIT ?",
                      (*params, window)).fetchall()
    return rows, window


def coverage(db, body):
    rows, window = selection(db, body)
    scores = Summary()
    grouped = defaultdict(Summary)
    for row in rows:
        scores.collect(row)
        grouped[row["generation"]].collect(row)
    before = rows[-1]["sequence"] if len(rows) == window else None
    return {"current_generation": releases.current(db), "current_gate_epoch": gates.epoch(db),
            "window": window, "before_sequence": before, "overall": scores.to_json(),
            "by_generation": [{"generation": generation, **grouped[generation].to_json()}
                              for generation in sorted(grouped)]}


def compare(db, body):
    baseline = revision(body.get("baseline"), "baseline")
    candidate = revision(body.get("candidate"), "candidate")
    if baseline == candidate:
        raise ServiceError(409, "same_generation", "Compare two different index generations")
    baseline_data, _ = selection(db, {**body, "generation": baseline})
    candidate_data, _ = selection(db, {**body, "generation": candidate})

    def latest_for_scope(data):
        # A repeated query contributes at most one pair within the same exclusion overlay.
        pairs = {}
        for row in data:
            key = row["terms_hash"], row["gate_epoch"]
            pairs.setdefault(key, row)
        return pairs

    before = latest_for_scope(baseline_data)
    after = latest_for_scope(candidate_data)
    common = before.keys() & after.keys()
    changed = [key for key in common if before[key]["result_hash"] != after[key]["result_hash"]]
    lost = sum(before[key]["availability"] == Availability.READY and
               after[key]["availability"] != Availability.READY for key in common)
    gained = sum(before[key]["availability"] != Availability.READY and
                 after[key]["availability"] == Availability.READY for key in common)
    return {"baseline": baseline, "candidate": candidate, "paired": len(common), "changed": len(changed),
            "lost_ready": lost, "gained_ready": gained, "unpaired_baseline": len(before) - len(common),
            "unpaired_candidate": len(after) - len(common),
            "change_rate": round(len(changed) / len(common), 6) if common else None}


def trace(db, body):
    query = body.get("query")
    if not isinstance(query, dict):
        raise ValueError("query must be a JSON object")
    from ..codec import payload_hash

    limit = body.get("limit", 30)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1–100")
    digest = payload_hash(query)
    data = db.execute("""
        SELECT sequence, generation, gate_epoch, availability, source_size, visible_size, used_size, result_hash
        FROM lookup_observations WHERE terms_hash=? ORDER BY sequence DESC LIMIT ?
    """, (digest, limit)).fetchall()
    timeline = []
    earlier = None
    for row in reversed(data):
        marker = row["generation"], row["gate_epoch"]
        timeline.append({**dict(row), "version_changed": earlier is not None and marker != earlier})
        earlier = marker
    return {"observations": timeline, "result_variants": len({row["result_hash"] for row in data})}
