"""Cluster-randomized ETA displays with exclusive ownership and recent error guards."""
from hashlib import sha256


def code(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 48 or '|' in value:
        raise ValueError('Expected an identifier without a separator')
    return value


def integer(value, low=0, high=2**40):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'Integer required from {low} through {high}')
    return value


def window(row):
    start = integer(row.get('from'))
    stop = integer(row.get('until'))
    if stop <= start:
        raise ValueError('Empty display window')
    return {'from': start, 'until': stop}


def validate(row):
    record = {
        'id': code(row.get('id')),
        'kind': row.get('kind'),
        'cluster': code(row.get('cluster')),
        'lane': code(row.get('lane')),
    }
    if record['kind'] == 'trial':
        stops = row.get('stops')
        if not isinstance(stops, list) or not 1 <= len(stops) <= 100:
            raise ValueError('Specify one to one hundred physical stops')
        exposure = integer(row.get('exposure'), 1, 10000)
        treatment = integer(row.get('countdown'), 0, exposure)
        return record | window(row) | {
            'stops': sorted({code(stop) for stop in stops}),
            'salt': code(row.get('salt')),
            'version': integer(row.get('version'), 1),
            'exposure': exposure,
            'countdown': treatment,
            'minimum': integer(row.get('minimum'), 3, 500),
            'ttl': integer(row.get('ttl'), 30, 86400),
            'max_error': integer(row.get('max_error'), 1, 3600),
        }
    if record['kind'] == 'lock':
        return record | window(row) | {'owner': code(row.get('owner'))}
    if record['kind'] == 'arrival':
        predicted = integer(row.get('predicted'))
        observed = integer(row.get('observed'))
        return record | {
            'version': integer(row.get('version'), 1),
            'run': code(row.get('run')),
            'revision': integer(row.get('revision'), 1),
            'observed': observed,
            'error': abs(observed - predicted),
        }
    raise ValueError('Unknown display event kind')


def query(body):
    return {
        'at': integer(body.get('at')),
        'cluster': code(body.get('cluster')),
        'stop': code(body.get('stop')),
        'lane': code(body.get('lane')),
    }


def bucket(trial):
    token = f"{trial['salt']}|{trial['cluster']}".encode()
    return int.from_bytes(sha256(token).digest()[:8], 'big') % 10000


def sample(rows, trial, now):
    by_run = {}
    for record in rows:
        if record['kind'] != 'arrival' or record['version'] != trial['version']:
            continue
        if not trial['from'] <= record['observed'] <= now:
            continue
        prior = by_run.get(record['run'])
        if prior is None or (record['revision'], record['error'], record['id']) > (
            prior['revision'], prior['error'], prior['id']
        ):
            by_run[record['run']] = record
    recent = [record for record in by_run.values() if now - record['observed'] <= trial['ttl']]
    return sorted(recent, key=lambda record: (record['error'], record['id']))


def board(reason, **details):
    return {'used': [], 'mode': 'timetable', 'reason': reason, **details}


def distribution(recent, trial):
    size = len(recent)
    tail = recent[(9 * size - 1) // 10]
    return {
        'p90_error_s': tail['error'],
        'p90_source': tail['id'],
        'median_error_s': recent[(size - 1) // 2]['error'],
        'runs_over_limit': sum(record['error'] > trial['max_error'] for record in recent),
        'next_expiry': min(record['observed'] for record in recent) + trial['ttl'] + 1,
    }


def decide(rows, request):
    now = request['at']
    local = [record for record in rows if record['cluster'] == request['cluster']
             and record['lane'] == request['lane']]
    present = [record for record in local if record['kind'] != 'arrival'
               and record['from'] <= now < record['until']]
    trials = [record for record in present if record['kind'] == 'trial']
    if not trials:
        return board('no_active_trial')
    version = max(trial['version'] for trial in trials)
    active = [trial for trial in trials if trial['version'] == version]
    if len(active) != 1:
        return board('ambiguous_assignment', version=version)
    trial = active[0]
    if request['stop'] not in trial['stops']:
        return board('unknown_stop', version=version)
    blockers = sorted(record['owner'] for record in present if record['kind'] == 'lock')
    if blockers:
        return board('exclusive_display', owners=blockers, version=version)
    index = bucket(trial)
    details = {'bucket': index, 'version': version, 'used': [trial['id']]}
    if index >= trial['exposure']:
        return board('holdout', **details)
    if index >= trial['countdown']:
        return board('control', **details)
    recent = sample(local, trial, now)
    details['used'].extend(record['id'] for record in recent)
    details['runs'] = len(recent)
    if len(recent) < trial['minimum']:
        return board('insufficient_runs', **details)
    details.update(distribution(recent, trial))
    if details['p90_error_s'] > trial['max_error']:
        return board('error_circuit_open', **details)
    return {'mode': 'countdown', 'reason': 'treatment', **details}
