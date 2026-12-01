from . import capacity
from .fields import choices, number, one_of, ordered, shape, text


def cohort(body):
    shape(body, app=text, region=text, listener=text, generation=number(1), protocols=choices,
          priority=number(), start=number(), end=number())
    ordered(body, 'start', 'end')


def listener_event(body):
    shape(body, cohort=text, generation=number(1), at=number(), state=one_of('ready', 'fenced', 'closed'))


def plan(body):
    shape(body, app=text, region=text, source=text, source_generation=number(1), target=text,
          target_generation=number(1), start=number(), deadline=number(), routes=choices)
    ordered(body, 'start', 'deadline')
    if (body['source'] == body['target'] or body['source_generation'] >= body['target_generation']
            or set(body['routes']) - {'resume', 'drain'}):
        raise ValueError('handover requires newer distinct target and supported route grants')


def listener(view, cohort, at):
    if not cohort['start'] <= at < cohort['end']:
        return {'state': 'outside_lease', 'evidence': {}}
    reports = [row for row in view.entries('listener_event', cohort=cohort['id'], generation=cohort['generation'])
               if cohort['start'] <= row['at'] <= at]
    proof = {row['id']: row['rev'] for row in reports}
    timeline = {}
    for row in reports:
        timeline.setdefault(row['at'], set()).add(row['state'])
    current = 'unattested'
    order = {'unattested': 0, 'ready': 1, 'fenced': 2, 'closed': 3}
    first = {}
    for when, witnesses in sorted(timeline.items()):
        if len(witnesses) != 1:
            return {'state': 'listener_disputed', 'evidence': proof}
        state = next(iter(witnesses))
        if order[state] < order[current] or (current == 'unattested' and state != 'ready'):
            return {'state': 'listener_disputed', 'evidence': proof}
        current = state
        first.setdefault(state, when)
    return {'state': current, 'effective_at': first, 'evidence': proof}


def capacity_gate(view, row, at):
    """Return an exclusion reason if a capacity contract cannot be honored.

    Cohorts without a capacity contract are unaffected (legacy inputs).  A
    cohort that has lost room for its own promised load after a placement
    revision (new concurrent admission or scale-down) stops admitting new
    connections; already activated commitments keep their reserved capacity.
    """
    if capacity.effective_profile(view, row['id'], row['generation'], at) is None:
        return None
    report = capacity.cohort_report(view, row['id'], at)
    if report['fault_model_disputed'] or report['occupancy_disputes'] \
            or not all(report['within_limits'].values()) \
            or any(not d['honored'] for d in report['commitments']):
        return 'capacity_overcommitted'
    return None


def place(view, app, region, protocol, at):
    cohorts = list(view.entries('listener_cohort', app=app, region=region))
    plans = list(view.entries('handover_plan', app=app, region=region))
    reasons = {}
    valid = []
    for row in cohorts:
        state = listener(view, row, at)['state'] if protocol in row['protocols'] else 'protocol_mismatch'
        incoming = [p for p in plans if p['target'] == row['id']
                    and p['target_generation'] == row['generation']]
        expired = any(p['source'] == row['id'] and p['source_generation'] == row['generation']
                      and p['deadline'] <= at for p in plans)
        if state == 'ready' and expired:
            state = 'source_grace_ended'
        if state == 'ready' and incoming and (len(incoming) != 1
                                               or not handover(view, incoming[0]['id'], at)['target_available']):
            state = 'target_gated'
        if state == 'ready':
            state = capacity_gate(view, row, at) or state
        if state == 'ready':
            valid.append(row)
        else:
            reasons[row['id']] = state
    ready = sorted(valid, key=lambda row: (row['priority'], -row['generation'], row['id']))
    if not ready:
        return {'state': 'no_listener', 'excluded': reasons}
    best = ready[0]
    ties = [r['id'] for r in ready if (r['priority'], r['generation']) == (best['priority'], best['generation'])]
    if len(ties) > 1:
        return {'state': 'placement_disputed', 'candidates': ties, 'excluded': reasons}
    return {'state': 'placed', 'cohort': best['id'], 'generation': best['generation'],
            'listener': best['listener'], 'excluded': reasons}


def handover(view, key, at):
    plan = view.get('handover_plan', key)
    if not plan:
        return {'state': 'handover_missing'}
    base = {'plan': key, 'revision': plan['rev'], 'app': plan['app'], 'region': plan['region'],
            'source': plan['source'], 'target': plan['target'], 'start': plan['start'],
            'deadline': plan['deadline'], 'routes': plan['routes'], 'source_available': False,
            'target_available': False}
    if at < plan['start']:
        return {**base, 'state': 'not_started'}
    source, target = (view.get('listener_cohort', plan[name]) for name in ('source', 'target'))
    for name, row in (('source', source), ('target', target)):
        if (not row or row['generation'] != plan[name+'_generation'] or row['app'] != plan['app']
                or row['region'] != plan['region']):
            return {**base, 'state': 'cohort_binding_unresolved'}
    overlaps = [p['id'] for p in view.entries('handover_plan', source=source['id'])
                if p['id'] != key and p['source_generation'] == source['generation']
                and p['start'] < plan['deadline'] and plan['start'] < p['deadline'] and p['start'] <= at]
    if overlaps:
        return {**base, 'state': 'handover_disputed', 'other_plans': overlaps}
    old, new = listener(view, source, at), listener(view, target, at)
    source_proof = listener(view, source, min(at, source['end'] - 1))
    deadline = min(plan['deadline'], source['end'])
    fenced = source_proof['state'] in ('fenced', 'closed') and 'fenced' in source_proof['effective_at']
    base.update(source_state=old, target_state=new, deadline=deadline, target_protocols=target['protocols'],
                source_available=old['state'] in ('ready', 'fenced') and at < deadline,
                target_available=fenced and new['state'] == 'ready')
    if at >= deadline:
        return {**base, 'state': 'grace_ended'}
    if base['target_available']:
        return {**base, 'state': 'cutover_ready'}
    return {**base, 'state': 'handover_wait'}
