from . import capacity
from .fields import choices, number, one_of, shape, text


def fingerprint(value, key):
    if (not isinstance(value, str) or len(value) != 64
            or any(ch not in '0123456789abcdef' for ch in value)):
        raise ValueError(f'{key} must be a lowercase SHA-256 digest')


def agreement(body):
    shape(body, app=text, client=text, protocol=text, cohort=text, generation=number(1), opened=number(),
          checkpoint_age=number(1), routes=choices)
    if set(body['routes']) - {'resume', 'drain'}:
        raise ValueError('unsupported negotiated route')


def checkpoint(body):
    shape(body, session=text, generation=number(1), cohort=text, side=one_of('client', 'application'),
          at=number(), offset=number(), digest=fingerprint)


def claim(body):
    shape(body, session=text, client=text, source=text, target=text, from_generation=number(1),
          to_generation=number(1), at=number(), offset=number(), digest=fingerprint)
    if body['source'] == body['target'] or body['to_generation'] != body['from_generation'] + 1:
        raise ValueError('resume requires a distinct cohort and consecutive generation')


def restore(body):
    shape(body, session=text, claim=text, cohort=text, generation=number(1), at=number(),
          offset=number(), digest=fingerprint, state=one_of('restored', 'rejected'))


def activation(body):
    shape(body, session=text, claim=text, client=text, at=number())


def frontier(rows, cohort, generation, opened, at, age):
    by_offset = {}
    for r in rows:
        if (r['cohort'] == cohort and r['generation'] == generation
                and opened <= r['at'] <= at):
            by_offset.setdefault(r['offset'], {}).setdefault(r['side'], []).append(r)
    if any(len({r['digest'] for side in sides.values() for r in side}) > 1 for sides in by_offset.values()):
        return {'state': 'checkpoint_disputed'}
    for offset, sides in sorted(by_offset.items(), reverse=True):
        if set(sides) == {'client', 'application'}:
            pair = [max(reports, key=lambda r: r['at']) for reports in sides.values()]
            state = 'checkpoint_stale' if at - min(r['at'] for r in pair) > age else 'checkpoint_proven'
            return {'state': state, 'offset': offset, 'digest': pair[0]['digest'],
                    'expires_at': min(r['at'] for r in pair) + age,
                    'evidence': {r['id']: r['rev'] for r in pair}}
    return {'state': 'checkpoint_incomplete'}


def matches(record, other):
    return all(record[key] == other[key] for key in ('offset', 'digest'))


# Capacity verdicts that still leave the migration waiting rather than
# overturning an already proven restore receipt.
_CAPACITY_PENDING = {'prepare_denied', 'shared_backup_unproven',
                     'commitment_revised_awaiting', 'source_release_pending',
                     'capacity_need_undeclared'}


def capacity_verdict(view, candidate, at):
    """Recompute the dual-resource commitment for one migration at query time."""
    profile = capacity.effective_profile(view, candidate['target'],
                                         candidate['to_generation'], at)
    if profile is None:
        return None  # No capacity contract: legacy input stays fully compatible.
    return capacity.evaluate_claim(view, candidate['id'], at)


def prepare(claim, spec, origin, checkpoints, restores, at):
    if ('resume' not in spec['routes'] or claim['client'] != spec['client']
            or claim['source'] != origin['cohort']):
        return {'state': 'claim_ungranted'}
    cp = frontier(checkpoints, origin['cohort'], origin['generation'], origin['since'], claim['at'],
                  spec['checkpoint_age'])
    base = {'claim': claim['id'], 'source': claim['source'], 'target': claim['target'],
            'from_generation': claim['from_generation'], 'to_generation': claim['to_generation'],
            'claimed_at': claim['at'], 'checkpoint': cp}
    if cp['state'] != 'checkpoint_proven' or not matches(claim, cp):
        return {**base, 'state': 'claim_unproven'}
    current = frontier(checkpoints, origin['cohort'], origin['generation'], origin['since'], at,
                       spec['checkpoint_age'])
    if current['state'] != 'checkpoint_proven' or at > cp['expires_at'] or not matches(claim, current):
        return {**base, 'state': 'checkpoint_superseded_or_stale', 'current_checkpoint': current}
    reports = [r for r in restores if r['claim'] == claim['id'] and r['at'] <= at]
    if not reports:
        return {**base, 'state': 'restore_waiting'}
    if any(r['cohort'] != claim['target'] or r['generation'] != claim['to_generation']
           or r['at'] < claim['at'] or not matches(r, claim) for r in reports):
        return {**base, 'state': 'restore_disputed'}
    latest = max(r['at'] for r in reports)
    states = {r['state'] for r in reports if r['at'] == latest}
    base['restore_evidence'] = {r['id']: r['rev'] for r in reports}
    if states != {'restored'}:
        return {**base, 'state': 'restore_disputed' if len(states) > 1 else 'restore_rejected'}
    last_rejection = max((r['at'] for r in reports if r['state'] == 'rejected'), default=-1)
    base['restored_at'] = min(r['at'] for r in reports if r['state'] == 'restored' and r['at'] > last_rejection)
    return {**base, 'state': 'resume_prepared'}


def inspect(view, session, at):
    spec = view.get('session_agreement', session)
    if not spec or spec['opened'] > at:
        return {'state': 'session_missing'}
    checkpoints = list(view.entries('checkpoint_attestation', session=session))
    claims = [r for r in view.entries('resume_claim', session=session) if r['at'] <= at]
    restores = list(view.entries('restore_receipt', session=session))
    activations = [r for r in view.entries('resume_activation', session=session) if r['at'] <= at]
    active = {'cohort': spec['cohort'], 'generation': spec['generation'], 'since': spec['opened']}
    history = []
    report = {'app': spec['app'], 'protocol': spec['protocol'], 'routes': spec['routes'], 'history': history}
    while True:
        cp = frontier(checkpoints, active['cohort'], active['generation'], active['since'], at, spec['checkpoint_age'])
        report.update(active=active, checkpoint=cp)
        candidates = [r for r in claims if r['from_generation'] == active['generation'] and r['at'] >= active['since']]
        ids = {r['id'] for r in candidates}
        activation_times = [r['at'] for r in activations if r['claim'] in ids]
        if activation_times and any(r['at'] <= min(activation_times) for r in candidates):
            candidates = [r for r in candidates if r['at'] <= min(activation_times)]
        if not candidates:
            return {**report, 'state': 'active'}
        if len(candidates) != 1:
            return {**report, 'state': 'claim_disputed', 'claims': [r['id'] for r in candidates]}
        candidate = candidates[0]
        confirmed = [r for r in activations if r['claim'] == candidate['id']]
        when = min((r['at'] for r in confirmed), default=at)
        prepare_result = prepare(candidate, spec, active, checkpoints, restores, when)
        # Before activation the commitment is judged at the prepare/restore
        # boundary.  Once activation evidence exists it must be re-judged at the
        # query time: a later placement revision cannot be grandfathered by an
        # older commitment.
        commitment = capacity_verdict(view, candidate, at if confirmed else when)
        if not confirmed:
            if (prepare_result['state'] == 'resume_prepared' and commitment is not None
                    and commitment['state'] in _CAPACITY_PENDING):
                return {**report, 'state': 'resume_capacity_pending',
                        'prepared': prepare_result, 'capacity': commitment}
            return {**report, 'state': prepare_result['state'],
                    'prepared': prepare_result,
                    **({'capacity': commitment} if commitment else {})}
        if (prepare_result['state'] != 'resume_prepared'
                or any(r['client'] != spec['client'] or r['at'] < prepare_result['restored_at'] for r in confirmed)):
            return {**report, 'state': 'activation_disputed', 'prepared': prepare_result}
        if commitment is not None and commitment['state'] in _CAPACITY_PENDING:
            # A placement revision (new admission or scale-down) after prepare
            # means the old proof cannot carry through to activation: wait for
            # a commitment that is still honorable at this exact time.
            return {**report, 'state': 'activation_capacity_pending',
                    'prepared': prepare_result, 'capacity': commitment}
        history.append({**prepare_result, 'activated_at': when,
                        'activation_evidence': {r['id']: r['rev'] for r in confirmed},
                        **({'capacity': commitment} if commitment else {})})
        active = {'cohort': candidate['target'], 'generation': candidate['to_generation'], 'since': when}
