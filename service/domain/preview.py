"""Compare live decisions with a proposed release in a temporary SQLite savepoint."""
from collections import Counter

from ..codec import payload_hash
from ..errors import ServiceError
from . import decisions, gates, intake, releases, rotation_plan

MAX_PROBES = 20


def configure(db):
    rotation_plan.configure(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS launch_reviews (
            review_id TEXT PRIMARY KEY,
            draft TEXT NOT NULL REFERENCES drafts(name),
            base INTEGER NOT NULL REFERENCES releases(generation),
            epoch INTEGER NOT NULL,
            policy_hash TEXT NOT NULL,
            manifest TEXT NOT NULL,
            probes INTEGER NOT NULL CHECK(probes > 0),
            impacts INTEGER NOT NULL,
            losses INTEGER NOT NULL,
            permitted INTEGER NOT NULL CHECK(permitted IN (0,1)),
            committed INTEGER REFERENCES releases(generation),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS draft_reviews ON launch_reviews(draft, created_at)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS launch_checks (
            review_id TEXT NOT NULL REFERENCES launch_reviews(review_id),
            ordinal INTEGER NOT NULL,
            terms_hash TEXT NOT NULL,
            old_result TEXT NOT NULL,
            new_result TEXT NOT NULL,
            transition TEXT NOT NULL,
            PRIMARY KEY(review_id, ordinal),
            UNIQUE(review_id, terms_hash)
        )
    """)


def transition(live, candidate):
    if live.result_hash == candidate.result_hash:
        return 'stable'
    had_hits = bool(live.result['used'])
    has_hits = bool(candidate.result['used'])
    if had_hits and not has_hits:
        return 'lost'
    if has_hits and not had_hits:
        return 'gained'
    if set(live.result['used']) != set(candidate.result['used']):
        return 'membership_changed'
    return 'output_changed'


def probes_for(body):
    probes = body.get('queries')
    if not isinstance(probes, list) or not 1 <= len(probes) <= MAX_PROBES:
        raise ValueError('Provide 1–20 independent business queries')
    if not all(isinstance(query, dict) for query in probes):
        raise ValueError('Queries must be objects')
    if len({payload_hash(query) for query in probes}) != len(probes):
        raise ValueError('Repeated queries would bias the impact rate')
    return probes


def simulate(db, draft, base, probes):
    db.execute('SAVEPOINT proposed_release')
    try:
        candidate = releases.publish(db, {'draft': draft, 'expected_generation': base})
        previews = [decisions.evaluate(db, {'query': query}) for query in probes]
        return candidate['manifest'], previews
    finally:
        db.execute('ROLLBACK TO proposed_release')
        db.execute('RELEASE proposed_release')


def inspect(db, body):
    review = intake.identifier(body.get('review'), 'review')
    row = db.execute('SELECT * FROM launch_reviews WHERE review_id=?', (review,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_review', 'No such release comparison')
    counts = db.execute('SELECT transition,count(*) AS total FROM launch_checks WHERE review_id=? '
                        'GROUP BY transition', (review,)).fetchall()
    return {'review': review, 'draft': row['draft'], 'generation': row['base'], 'epoch': row['epoch'],
            'probes': row['probes'], 'impacts': row['impacts'], 'losses': row['losses'],
            'permitted': bool(row['permitted']), 'committed': row['committed'],
            'transitions': {item['transition']: item['total'] for item in counts}}


def assess(db, body):
    draft = intake.identifier(body.get('draft'), 'draft')
    review = intake.identifier(body.get('review'), 'review')
    base = releases.require_head(db, body)
    epoch = gates.epoch(db)
    if intake.revision(body.get('expected_epoch'), 'expected_epoch') != epoch:
        raise ServiceError(409, 'epoch_conflict', 'Refresh exclusions before comparing releases')
    probes = probes_for(body)
    budget = intake.revision(body.get('max_impacts', 0), 'max_impacts')
    if budget > len(probes):
        raise ValueError('Impact budget cannot exceed the number of probes')
    rotation_overrides = body.get('rotation')
    if rotation_overrides is not None and not isinstance(rotation_overrides, dict):
        raise ValueError('rotation must be a JSON object')
    changes = intake.pending(db, draft)
    planned = None
    if rotation_overrides is not None or rotation_plan.rotation_rows(changes):
        overrides = rotation_overrides if rotation_overrides is not None else {}
        item_id, content_hash, plan_value = rotation_plan.plan_for(changes, overrides)
        planned = (item_id, content_hash, plan_value)
    live = [decisions.evaluate(db, {'query': query}) for query in probes]
    manifest, candidate = simulate(db, draft, base, probes)
    effects = [transition(old, new) for old, new in zip(live, candidate, strict=True)]
    summary = Counter(effects)
    changes = len(probes) - summary['stable']
    allowed = changes <= budget and summary['lost'] == 0
    db.execute('INSERT INTO launch_reviews(review_id,draft,base,epoch,policy_hash,manifest,probes,'
               'impacts,losses,permitted) VALUES (?,?,?,?,?,?,?,?,?,?)',
               (review, draft, base, epoch, decisions.POLICY_HASH, manifest, len(probes), changes,
                summary['lost'], allowed))
    db.executemany('INSERT INTO launch_checks VALUES (?,?,?,?,?,?)',
                   ((review, index, old.terms_hash, old.result_hash, new.result_hash, effect)
                    for index, (old, new, effect) in enumerate(zip(live, candidate, effects, strict=True))))
    if planned is not None:
        item_id, content_hash, plan_value = planned
        rotation_plan.remember(db, review, draft, item_id, base, content_hash, plan_value)
    return inspect(db, {'review': review})


def activate(db, body):
    draft = intake.identifier(body.get('draft'), 'draft')
    base = releases.require_head(db, body)
    review = body.get('review')
    if review is None:
        prior = db.execute('SELECT 1 FROM launch_reviews WHERE draft=? LIMIT 1', (draft,)).fetchone()
        if prior:
            raise ServiceError(409, 'review_required', 'Select a review for this draft')
        return releases.publish(db, body)
    review = intake.identifier(review, 'review')
    record = db.execute('SELECT * FROM launch_reviews WHERE review_id=?', (review,)).fetchone()
    if not record or record['draft'] != draft or record['committed'] is not None:
        raise ServiceError(409, 'review_mismatch', 'Select an unused review for the specified draft')
    if not record['permitted']:
        raise ServiceError(409, 'impact_budget', 'The release failed its decision comparison')
    state = (base, gates.epoch(db), decisions.POLICY_HASH)
    if state != (record['base'], record['epoch'], record['policy_hash']):
        raise ServiceError(409, 'review_stale', 'Release, exclusion or business rules changed')
    published = releases.publish(db, body)
    if published['manifest'] != record['manifest']:
        raise ServiceError(409, 'content_changed', 'Draft contents changed after comparison')
    db.execute('UPDATE launch_reviews SET committed=? WHERE review_id=?', (published['generation'], review))
    rotation_plan.publish(db, review, published['generation'])
    return published


def plan(db, body):
    """Report the rotation plan recorded for a trial review number."""
    return rotation_plan.lookup(db, body)
