from .fields import choices, number, one_of, shape, text


def fingerprint(value, key):
    if (not isinstance(value, str) or len(value) != 64
            or any(ch not in '0123456789abcdef' for ch in value)):
        raise ValueError(f'{key} must be a lowercase SHA-256 digest')


def agreement(body):
    shape(body, app=text, client=text, protocol=text, cohort=text, generation=number(1), opened=number(),
          checkpoint_age=number(1), routes=choices)
    if set(body['routes']) - {'resume', 'drain', 'migrate'}:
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


def inspect(view, session, at, enforce=True, _visiting=frozenset()):
    spec = view.get('session_agreement', session)
    if not spec or spec['opened'] > at:
        return {'state': 'session_missing'}
    enforce = enforce and session not in _visiting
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
        if not confirmed:
            return {**report, 'state': prepare_result['state'], 'prepared': prepare_result}
        if (prepare_result['state'] != 'resume_prepared'
                or any(r['client'] != spec['client'] or r['at'] < prepare_result['restored_at'] for r in confirmed)):
            return {**report, 'state': 'activation_disputed', 'prepared': prepare_result}
        # Governance is re-read at the activation instant, never carried over from
        # the suggestion: current pool grant, member capacity and load all apply.
        if enforce:
            from .evidence import View
            from .placement import activation_check
            # Judge governance as of the receipt that carries this activation:
            # a withdrawal or new pool revision recorded later must neither
            # authorize nor rewrite a move that already entered evidence.
            seen_at = max((view.receipt('resume_activation', r['id'], r['rev']) for r in confirmed),
                          default=view.cutoff)
            historic = view if seen_at == view.cutoff else View(view.db, seen_at)
            gate = activation_check(historic, spec, candidate, when, active, _visiting | {session})
            if gate['state'] not in ('pool_activation_ready', 'no_pool'):
                return {**report, 'state': 'activation_disputed', 'prepared': prepare_result,
                        'activation_gate': gate}
        else:
            gate = {}
        history.append({**prepare_result, 'activated_at': when,
                        'activation_evidence': {r['id']: r['rev'] for r in confirmed},
                        'pool_activation': gate.get('pool')})
        active = {'cohort': candidate['target'], 'generation': candidate['to_generation'], 'since': when}
