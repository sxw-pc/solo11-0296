from .commitment import examine
from .placement import handover
from .sessions import inspect, matches


def covers(proof, commit):
    cp = proof['checkpoint']
    return (commit['at'] <= proof['claimed_at'] and (cp['offset'] > commit['offset'] or matches(cp, commit)))


def same_move(proof, request, move, when):
    return (proof['source'] == move['source'] and proof['target'] == move['target']
            and proof['from_generation'] == request['generation'] and move['start'] <= when < move['deadline'])


def verified_at(view, key, proof, request, move, protocol):
    when = proof['activated_at']
    if not same_move(proof, request, move, when):
        return False
    at_activation = handover(view, key, when)
    return at_activation['target_available'] and protocol in at_activation.get('target_protocols', [])


def decide(view, request, key, at, route='resume'):
    journal = examine(view, request, at)
    move = handover(view, key, at)
    result = {'route': route, 'request': journal, 'handover': move}
    if journal['state'] == 'request_missing':
        return {**result, 'state': 'request_missing'}
    if move['state'] == 'handover_missing':
        return {**result, 'state': 'handover_missing'}
    session = inspect(view, journal['session'], at)
    origin = inspect(view, journal['session'], journal['started'])
    result['session'] = session
    binding = origin.get('active', {})
    if (binding.get('cohort') != journal['cohort'] or binding.get('generation') != journal['generation']
            or origin.get('app') != move.get('app') or journal['cohort'] != move.get('source')
            or origin['state'] in ('claim_disputed', 'activation_disputed')):
        return {**result, 'state': 'request_binding_unresolved'}
    if route not in move['routes'] or route not in session['routes']:
        return {**result, 'state': 'route_ungranted'}
    if move['state'] in ('cohort_binding_unresolved', 'handover_disputed'):
        return {**result, 'state': 'handover_unresolved'}
    protocol = session['protocol']
    protocol_ok = protocol in move.get('target_protocols', [])
    target = protocol_ok and move['target_available']
    proof = next((p for p in session['history'] if p['from_generation'] == journal['generation']), None)
    on_source = session['active']['cohort'] == move['source'] and session['active']['generation'] == journal['generation']
    certified = proof and verified_at(view, key, proof, journal, move, protocol)
    source_before = min(move['deadline'], proof['activated_at']) if certified else move['deadline']
    journal = examine(view, request, at, source_before)
    result['request'] = journal
    if journal['state'] == 'delivered':
        return {**result, 'state': 'complete'}
    if journal['state'] in ('commitment_disputed', 'delivery_disputed'):
        return {**result, 'state': 'request_evidence_disputed'}
    if move['state'] == 'not_started':
        return {**result, 'state': 'handover_not_started'}
    if certified and 'commit' in journal and covers(proof, journal['commit']):
        linked = examine(view, request, at, source_before, proof)
        result['request'] = linked
        if linked['state'] != 'committed_undelivered':
            return {**result, 'state': 'complete' if linked['state'] == 'delivered' else 'request_evidence_disputed'}
        if (session['active']['cohort'] == move['target']
                and session['active']['generation'] == proof['to_generation'] and target):
            return {**result, 'state': 'resume_committed', 'checkpoint_offset': proof['checkpoint']['offset']}
    if move['state'] == 'grace_ended':
        if journal['state'] == 'not_committed' or journal['semantics'] == 'replay_safe':
            return {**result, 'state': 'retry_target' if target else 'retry_wait_target'}
        return {**result, 'state': 'commitment_unknown' if journal['state'] == 'unobserved' else 'committed_delivery_unknown'}
    if session['state'] in ('claim_disputed', 'activation_disputed') or not on_source:
        return {**result, 'state': 'continuity_disputed'}
    if route == 'drain':
        # Draining keeps the source connection and never reserves target
        # capacity, so the dual-resource commitment does not gate it.
        return {**result, 'state': 'keep_source' if move['source_available'] else 'await_grace_disposition'}
    if session['state'] in ('resume_capacity_pending', 'activation_capacity_pending'):
        # The restore evidence is proven but the dual-resource commitment is
        # not currently honorable: wait for a still-honorable commitment.
        return {**result, 'state': 'await_capacity_commitment',
                'capacity': session['capacity']}
    prepared = session.get('prepared')
    if (target and prepared and prepared['state'] == 'resume_prepared'
            and same_move(prepared, journal, move, at) and 'commit' in journal and covers(prepared, journal['commit'])):
        return {**result, 'state': 'offer_resume', 'checkpoint_offset': prepared['checkpoint']['offset']}
    return {**result, 'state': 'await_resume_proof'}
