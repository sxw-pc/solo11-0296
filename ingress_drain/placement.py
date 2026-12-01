import hashlib
import json

from .fields import choices, number, one_of, ordered, shape, text
from .sessions import inspect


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


def pool(body):
    shape(body, app=text, region=text, members=choices, capacity=number(1), protocols=choices,
          routes=choices, start=number(), end=number())
    ordered(body, 'start', 'end')
    if set(body['routes']) - {'resume', 'drain', 'migrate'}:
        raise ValueError('pool grants only resume, drain and migrate')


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


def leases(view, subscription, at, visiting=frozenset(), exclude=frozenset()):
    """Actual holders, taken only from each session's activation chain.

    Suggestions, claims and restore receipts never move a session here, so an
    unapplied recommendation can neither free a source slot nor fill a target one.
    """
    result = {member: [] for member in subscription['members']}
    for spec in view.entries('session_agreement', app=subscription['app']):
        if spec['id'] in exclude:
            continue
        active = inspect(view, spec['id'], at, _visiting=visiting).get('active')
        if active and active['cohort'] in result:
            result[active['cohort']].append(spec['id'])
    return result


def subscription(view, app, region, protocol, at):
    found = [row for row in _effective_pools(view, app, at)
             if row['region'] == region and protocol in row['protocols']]
    if not found:
        return None
    if len(found) != 1:
        return {'id': None, 'state': 'pool_disputed', 'pools': sorted(row['id'] for row in found)}
    body = found[0]
    for member in body['members']:
        row = view.get('listener_cohort', member)
        if (not row or row['app'] != app or row['region'] != region
                or protocol not in row['protocols']):
            return {'id': body['id'], 'state': 'pool_unbound', 'member': member}
    return body


def _cohorts(view, app, region, protocol, at):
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
            valid.append(row)
        else:
            reasons[row['id']] = state
    return valid, reasons


def _ranked(view, app, region, protocol, at):
    valid, reasons = _cohorts(view, app, region, protocol, at)
    ready = sorted(valid, key=lambda row: (row['priority'], -row['generation'], row['id']))
    return ready, reasons


def _hash(member):
    return hashlib.sha256(member.encode()).hexdigest()


def _authorized(view, subscription, session, source, target, at):
    spec = view.get('session_agreement', session)
    if not spec or spec['app'] != subscription['app'] or 'resume' not in spec['routes']:
        return False
    if source not in subscription['members'] or target not in subscription['members']:
        return False
    active = inspect(view, session, at).get('active')
    return bool(active and active['cohort'] == source)


def _granted(view, subscription, spec, claim, at):
    """A move is authorized by the pool's migrate grant or a planned handover.

    Rebalancing needs the pool's migrate route on both sides; a planned handover
    is authorized by its own plan routes. Capacity and readiness are checked
    separately and apply either way.
    """
    if {'migrate'} <= set(subscription['routes']) and 'migrate' in spec['routes']:
        return True
    return any(p['source'] == claim['source'] and p['target'] == claim['target']
               and p['source_generation'] == claim['from_generation']
               and p['target_generation'] == claim['to_generation']
               and 'resume' in p['routes'] and p['start'] <= at < p['deadline']
               for p in view.entries('handover_plan', app=spec['app']))


def _stable_key(member):
    """Stable hash tie-break among members that already passed authorization and capacity.

    Hashing selects among eligible members; it is never used to discard an
    overloaded or unauthorized one.
    """
    return hashlib.sha256(member.encode()).hexdigest()


def _pool_versions(view):
    """Latest body per (id, rev), including withdrawn (null) revisions.

    `View.entries` yields only the latest non-withdrawn body, which cannot tell a
    never-pooled deployment apart from one withdrawn before activation. Revisions
    are keyed by id, and the pool in force at a business instant is the highest
    revision whose lease covers that instant.
    """
    rows = view.db.execute(
        "SELECT id, rev, body FROM listener_pool WHERE receipt <= ? ORDER BY id, rev",
        (view.cutoff,))
    versions = {}
    for row in rows:
        versions.setdefault(row['id'], {})[row['rev']] = json.loads(row['body'])
    return versions


def _effective_pools(view, app, at):
    result = []
    for key, revisions in _pool_versions(view).items():
        rev, body = max(revisions.items())
        if body is None or body.get('app') != app or not body['start'] <= at < body['end']:
            continue
        result.append({**body, 'id': key, 'rev': rev})
    return result


def _governed(view, app, protocol, source, target, at):
    versions = _pool_versions(view)
    governed_before = any(
        body.get('app') == app and protocol in body['protocols']
        and (source in body['members'] or target in body['members'])
        for revisions in versions.values() for body in revisions.values() if body is not None)
    relevant = [row for row in _effective_pools(view, app, at)
                if protocol in row['protocols']
                and source in row['members'] and target in row['members']]
    if not relevant:
        # A pool that once governed this pair and is now withdrawn, out of lease,
        # or no longer listing both members cannot authorize the move. A pair
        # that was never governed by a pool is left to the ordinary rules.
        if governed_before:
            return {'id': None, 'state': 'pool_not_authorized', 'source': source, 'target': target}
        return None
    if len(relevant) != 1:
        return {'id': None, 'state': 'pool_disputed', 'pools': sorted(row['id'] for row in relevant)}
    return relevant[0]


def placement(view, app, region, protocol, at):
    ready, reasons = _ranked(view, app, region, protocol, at)
    if not ready:
        return {'state': 'no_listener', 'excluded': reasons}
    sub = subscription(view, app, region, protocol, at)
    if sub and sub.get('state'):
        return {**sub, 'excluded': reasons}
    best = ready[0]
    ties = [r['id'] for r in ready if (r['priority'], r['generation']) == (best['priority'], best['generation'])]
    if sub and 'migrate' not in sub['routes']:
        # A declared pool without a migration grant is not a substitutable
        # contract; ordinary same-level ambiguity must still dispute.
        if len(ties) > 1:
            return {'state': 'placement_disputed', 'candidates': ties, 'excluded': reasons}
        return {'state': 'placed', 'cohort': best['id'], 'generation': best['generation'],
                'listener': best['listener'], 'excluded': reasons}
    if sub:
        # A declared substitutable pool: authorization and slot limits are
        # checked before any stable-key spread. Overloaded members are
        # reported, never silently dropped after hashing, and a preference
        # level that touches anything outside the contract keeps the ordinary
        # dispute instead of borrowing the pool key.
        holding = leases(view, sub, at)
        hosting = {member: sorted(holding[member]) for member in sub['members']}
        key = (best['priority'], best['generation'])
        members = [row['id'] for row in ready if (row['priority'], row['generation']) == key]
        inside = [member for member in members if member in sub['members']]
        excluded_members = {}
        eligible = []
        if len(members) > 1 and len(inside) < len(members):
            # A tie touching anything outside the substitutable contract keeps
            # the ordinary dispute rather than borrowing the pool's stable key.
            return {'state': 'placement_disputed', 'candidates': members, 'excluded': reasons}
        if not inside:
            # A uniquely top-ranked listener outside the pool is placed by the
            # ordinary order; the contract has no say over it.
            return {'state': 'placed', 'cohort': best['id'], 'generation': best['generation'],
                    'listener': best['listener'], 'excluded': reasons}
        for member in members:
            if member not in sub['members']:
                excluded_members[member] = 'not_authorized'
            elif len(holding[member]) + 1 > sub['capacity']:
                excluded_members[member] = 'at_capacity'
            else:
                eligible.append(member)
        if not eligible:
            return {'state': 'pool_at_capacity', 'pool': sub['id'], 'capacity': sub['capacity'],
                    'candidates': members, 'excluded_members': excluded_members,
                    'hosting': hosting, 'excluded': reasons}
        chosen = min(eligible, key=_stable_key)
        row = view.get('listener_cohort', chosen)
        return {'state': 'placed', 'cohort': chosen, 'generation': row['generation'],
                'listener': row['listener'], 'pool': sub['id'], 'capacity': sub['capacity'],
                'excluded_members': excluded_members, 'hosting': hosting, 'excluded': reasons}
    if len(ties) > 1:
        return {'state': 'placement_disputed', 'candidates': ties, 'excluded': reasons}
    return {'state': 'placed', 'cohort': best['id'], 'generation': best['generation'],
            'listener': best['listener'], 'excluded': reasons}


def pool_plan(view, subscription, assigned, at):
    """Offer the least-reconnect plan and, when granted, the real rebalance move.

    Every connection consumes one slot. The minimal option moves no session; the
    explicit balance option proposes exactly one authorized A→B migration that
    makes the stored sessions even. Both are checked against member limits and
    migrate authority. The plan is advisory: `hosting` remains the actual layout
    until a session's activation chain moves it, and the incoming connection is
    only reasoned about, never applied here.
    """
    holding = leases(view, subscription, at)
    hosting = {member: sorted(holding[member]) for member in subscription['members']}
    counts = {member: len(holding[member]) for member in subscription['members']}
    capacity = subscription['capacity']
    minimal = {'state': 'planned', 'moves': 0, 'reconnect': None, 'new_connection': assigned,
               'sessions': counts, 'capacity': capacity, 'applied': False, 'enforced': False}
    if any(count > capacity for count in counts.values()):
        return {'state': 'over_capacity', 'hosting': hosting, 'minimal': None,
                'suggestion': None, 'migration': None, 'capacity': capacity}
    if counts[assigned] + 1 > capacity:
        return {'state': 'over_capacity', 'hosting': hosting, 'minimal': None,
                'suggestion': None, 'migration': None, 'capacity': capacity}
    if max(counts.values()) - min(counts.values()) <= 1:
        return {'state': 'planned', 'hosting': hosting, 'minimal': minimal,
                'suggestion': None, 'migration': None}
    target = min(subscription['members'], key=lambda member: (counts[member], _hash(member), member))
    if counts[target] + 1 > capacity:
        return {'state': 'planned', 'hosting': hosting, 'minimal': minimal,
                'suggestion': None, 'migration': None}
    candidates = []
    for source in sorted(subscription['members']):
        if source == target:
            continue
        for session in sorted(holding[source]):
            if _authorized(view, subscription, session, source, target, at):
                candidates.append((counts[source], session, source))
    if not candidates:
        return {'state': 'planned', 'hosting': hosting, 'minimal': minimal,
                'suggestion': None, 'migration': None}
    _, session, source = min(candidates)
    after = {**counts, source: counts[source] - 1, target: counts[target] + 1}
    if any(count > capacity for count in after.values()):
        return {'state': 'planned', 'hosting': hosting, 'minimal': minimal,
                'suggestion': None, 'migration': None}
    suggestion = {'state': 'proposed', 'session': session, 'source': source, 'target': target,
                  'moves': 1, 'capacity': capacity, 'applied': False, 'enforced': False,
                  'sessions': after}
    migration = {'state': 'required', 'session': session, 'source': source, 'target': target,
                 'authority': 'pool_migrate', 'reconnect_responsibility': 'source_listener',
                 'capacity': capacity, 'enforced': False, 'before': counts, 'after': after}
    return {'state': 'planned', 'hosting': hosting, 'minimal': minimal,
            'suggestion': suggestion, 'migration': migration}


def place(view, app, region, protocol, at):
    outcome = placement(view, app, region, protocol, at)
    if outcome['state'] != 'placed' or 'pool' not in outcome:
        return outcome
    sub = subscription(view, app, region, protocol, at)
    plan = pool_plan(view, sub, outcome['cohort'], at)
    if plan['state'] == 'over_capacity':
        return {**outcome, 'state': 'over_capacity', 'pool': sub['id'],
                'hosting': plan['hosting'], 'capacity': plan['capacity']}
    return {**outcome, 'hosting': plan['hosting'], 'minimal': plan['minimal'],
            'suggestion': plan['suggestion'], 'migration': plan['migration']}


def activation_check(view, spec, claim, at, current=None, visiting=frozenset()):
    """Re-read pool grant, listener readiness, capacity and load at activation time.

    A recommendation cached from an earlier placement is never a grant; this is
    evaluated against the evidence visible at the activation instant. `current`
    is the session's binding just before this activation, passed in by the
    activation chain so the check cannot re-enter its own activation.
    """
    governed = _governed(view, spec['app'], spec['protocol'], claim['source'], claim['target'], at)
    if governed is None:
        return {'state': 'no_pool'}
    if governed.get('state'):
        return governed
    sub = governed
    if not _granted(view, sub, spec, claim, at):
        return {'state': 'migrate_ungranted', 'pool': sub['id']}
    target = claim['target']
    if (current is None or current['cohort'] != claim['source']
            or current['generation'] != claim['from_generation']):
        return {'state': 'source_not_held', 'pool': sub['id'], 'source': claim['source']}
    ready, reasons = _ranked(view, spec['app'], sub['region'], spec['protocol'], at)
    if target not in {row['id'] for row in ready}:
        return {'state': 'target_not_ready', 'pool': sub['id'], 'target': target,
                'target_state': reasons.get(target, 'not_ready')}
    holding = leases(view, sub, at, visiting | {claim['session']}, exclude={claim['session']})
    target_load = holding[target]
    if len(target_load) + 1 > sub['capacity']:
        return {'state': 'pool_at_capacity', 'pool': sub['id'], 'target': target,
                'load': len(target_load), 'capacity': sub['capacity']}
    return {'state': 'pool_activation_ready', 'pool': sub['id'], 'capacity': sub['capacity'],
            'target_load': len(target_load), 'load': holding}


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
