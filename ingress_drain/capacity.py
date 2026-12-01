"""Dual-resource capacity commitments for listener handover.

A ``ready`` listener only proves that the target cohort accepts new
connections; it says nothing about whether spare connection slots and
recovery memory actually cover a migration.  Every commitment here is
recomputed from evidence at query time and binds a cohort generation, a
time interval and a business phase.

Phase accounting on the target cohort:

* ``prepared`` (restore receipt proven, client not yet activated): the target
  reserves ``prepare_memory`` only.  No connection slot is consumed and the
  source connection is never released early.
* ``release_pending`` (activation evidence present, source release missing):
  neither side may change occupancy yet, so the prepare reservation stands.
* ``active`` (activation and source release both evidenced): the target holds
  ``active_slots`` / ``active_memory`` and the source side is released.

Backup memory may be shared between migrations only when the declared fault
model proves they can only start in mutually exclusive single-fault
scenarios.  Simultaneously possible migrations can never reuse one quota.
"""

from . import sessions
from .fields import choices, number, one_of, shape, text

MAX_APPROVED_SCENARIOS = 2


def profile(body):
    shape(body, cohort=text, generation=number(1), at=number(),
          slots=number(1), memory=number(1))


def occupancy(body):
    shape(body, stream=text, cohort=text, generation=number(1), at=number(),
          slots=number(1), memory=number(1),
          state=one_of('established', 'released'))


def footprint(body):
    shape(body, claim=text, prepare_memory=number(1), active_slots=number(1),
          active_memory=number(1), reserve=one_of('independent', 'shared'))


def fault_scenario(body):
    shape(body, at=number(), starts=choices)


def source_release(body):
    shape(body, claim=text, at=number())


def effective_profile(view, cohort, generation, at):
    rows = [r for r in view.entries('capacity_profile', cohort=cohort, generation=generation)
            if r['at'] <= at]
    if not rows:
        return None
    row = max(rows, key=lambda r: (r['rev'], r['at']))
    return {'cohort': cohort, 'generation': generation, 'slots': row['slots'],
            'memory': row['memory'], 'effective_at': row['at'],
            'evidence': {row['id']: row['rev']}}


def effective_scenarios(view, at):
    latest = {}
    for row in view.entries('fault_scenario'):
        if row['at'] <= at and (row['id'] not in latest or row['rev'] > latest[row['id']]['rev']):
            latest[row['id']] = row
    scenarios = sorted(latest.values(), key=lambda r: r['id'])
    return scenarios, len(scenarios) > MAX_APPROVED_SCENARIOS


def live_occupants(view, cohort, generation, at):
    timeline = {}
    for row in view.entries('stream_occupancy', cohort=cohort, generation=generation):
        if row['at'] <= at:
            timeline.setdefault(row['stream'], []).append(row)
    live, disputes = [], []
    for stream, rows in sorted(timeline.items()):
        rows.sort(key=lambda r: (r['at'], r['rev']))
        states = [r['state'] for r in rows]
        reopen_at = states.index('released') + 1 if 'released' in states else len(states)
        if states[0] != 'established' or 'established' in states[reopen_at:]:
            disputes.append({'stream': stream, 'reason': 'occupancy_timeline_disputed',
                             'evidence': {r['id']: r['rev'] for r in rows}})
            continue
        last = rows[-1]
        if last['state'] == 'established':
            live.append({'stream': stream, 'slots': last['slots'], 'memory': last['memory'],
                         'at': last['at'], 'evidence': {r['id']: r['rev'] for r in rows}})
    return live, disputes


def target_claims(view, cohort, generation):
    return [c for c in view.entries('resume_claim')
            if c['target'] == cohort and c['to_generation'] == generation]


def _binds_target(claim, cohort, generation):
    return bool(claim) and claim['target'] == cohort and claim['to_generation'] == generation


def claim_stage(view, claim, at):
    """Real phase of one migration on its target cohort at ``at``."""
    spec = view.get('session_agreement', claim['session'])
    foot = view.get('migration_footprint', claim['id'])
    if not spec or not foot or spec['opened'] > at:
        return {'stage': 'undeclared', 'footprint': foot}
    origin = {'cohort': claim['source'], 'generation': claim['from_generation'],
              'since': spec['opened']}
    checkpoints = list(view.entries('checkpoint_attestation', session=claim['session']))
    restores = list(view.entries('restore_receipt', session=claim['session']))
    prepared = sessions.prepare(claim, spec, origin, checkpoints, restores, at)
    info = {'stage': 'unprepared', 'prepared': prepared, 'footprint': foot}
    if prepared['state'] != 'resume_prepared':
        return info
    activations = [r for r in view.entries('resume_activation', session=claim['session'])
                   if r['claim'] == claim['id'] and r['at'] <= at]
    releases = [r for r in view.entries('source_release', claim=claim['id']) if r['at'] <= at]
    info['restored_at'] = prepared['restored_at']
    info['restore_evidence'] = prepared['restore_evidence']
    if activations and releases:
        info['stage'] = 'active'
        info['activation'] = min(activations, key=lambda r: r['at'])
        info['release'] = min(releases, key=lambda r: r['at'])
    elif activations:
        info['stage'] = 'release_pending'
        info['activation'] = min(activations, key=lambda r: r['at'])
    else:
        info['stage'] = 'prepared'
    return info


def _shared_conflicts(scenarios, shared_ids):
    """Pairs of shared claims that can start inside one fault scenario."""
    conflicts = set()
    for scenario in scenarios:
        members = sorted(shared_ids & set(scenario['starts']))
        for i, left in enumerate(members):
            for right in members[i + 1:]:
                conflicts.add((left, right))
    return conflicts


def _share_proof(claim_id, scenarios, conflicts, too_many_scenarios):
    if too_many_scenarios:
        return {'usable': False, 'reason': 'too_many_fault_scenarios'}
    if not scenarios:
        return {'usable': False, 'reason': 'fault_model_unproven'}
    if not any(claim_id in s['starts'] for s in scenarios):
        return {'usable': False, 'reason': 'fault_model_unproven'}
    if any(claim_id in pair for pair in conflicts):
        return {'usable': False, 'reason': 'fault_model_disputed'}
    return {'usable': True, 'reason': 'mutually_exclusive_single_fault'}


def _verify_claim(profile, totals, scenarios, claim, foot, phase):
    """One promised load checked individually against each single fault.

    Real honored load (including the single shared backup pool, sized at the
    largest mutually-exclusive prepare reservation) must fit every scenario.
    """
    verdict = []
    for scenario in scenarios:
        listed = claim['id'] in scenario['starts']
        verdict.append({'scenario': scenario['id'], 'listed': listed,
                        'slots': totals['slots'], 'memory': totals['memory'],
                        'fits': totals['slots'] <= profile['slots']
                        and totals['memory'] <= profile['memory']})
    return verdict


def _ledger_totals(base, records, extra=None):
    """Real target occupancy implied by honored commitments.

    Independent prepare reservations each consume their own memory.  Shared
    prepare reservations draw from one pool whose size is the largest single
    reservation (they can only start in mutually exclusive faults).  Active
    holds consume real slots and memory on top.
    """
    items = records + ([extra] if extra else [])
    active = [d for d in items if d.get('honored') and d['phase'] == 'active']
    preparing = [d for d in items if d.get('honored') and d['phase'] == 'prepare']
    independent = [d for d in preparing if d['reserve'] == 'independent']
    shared = [d for d in preparing if d['reserve'] == 'shared']
    # Only active holds consume a real connection slot; a prepare reservation
    # consumes recovery memory alone while the source connection stays open.
    slots = base['slots'] + sum(d['requested']['slots'] for d in active)
    memory = (base['memory']
              + sum(d['requested']['memory'] for d in active)
              + sum(d['prepare_memory'] for d in independent)
              + max((d['prepare_memory'] for d in shared), default=0))
    return {'slots': slots, 'memory': memory}


def admissions(view, cohort, generation, at):
    """Ordered admission of every migration holding or requesting capacity."""
    profile = effective_profile(view, cohort, generation, at)
    if profile is None:
        return None
    occupants, occupancy_disputes = live_occupants(view, cohort, generation, at)
    scenarios, too_many_scenarios = effective_scenarios(view, at)
    base = {'slots': sum(o['slots'] for o in occupants),
            'memory': sum(o['memory'] for o in occupants)}
    candidates = []
    for claim in target_claims(view, cohort, generation):
        info = claim_stage(view, claim, at)
        if info['stage'] in ('prepared', 'release_pending', 'active'):
            candidates.append((claim, info))
    candidates.sort(key=lambda pair: (pair[1]['restored_at'], pair[0]['id']))
    shared_ids = {claim['id'] for claim, info in candidates
                  if info['footprint']['reserve'] == 'shared'}
    conflicts = _shared_conflicts(scenarios, shared_ids)
    decisions = []
    for claim, info in candidates:
        foot = info['footprint']
        common = {'claim': claim['id'], 'session': claim['session'],
                  'cohort': cohort, 'generation': generation,
                  'reserve': foot['reserve'], 'stage': info['stage'],
                  'restored_at': info['restored_at'],
                  'restore_evidence': info['restore_evidence']}
        if info['stage'] == 'active':
            phase, interval_from = 'active', max(info['activation']['at'], info['release']['at'])
            requested = {'slots': foot['active_slots'], 'memory': foot['active_memory']}
            evidence = {**info['restore_evidence'],
                        info['activation']['id']: info['activation']['rev'],
                        info['release']['id']: info['release']['rev']}
        else:
            # Prepared, or activated while the source release is still missing:
            # neither side may move, so the prepare reservation still stands.
            phase, interval_from = 'prepare', info['restored_at']
            requested = {'slots': 0, 'memory': foot['prepare_memory']}
            evidence = dict(info['restore_evidence'])
            if info['stage'] == 'release_pending':
                evidence[info['activation']['id']] = info['activation']['rev']
        prospective = {**common, 'phase': phase, 'honored': True,
                       'prepare_memory': foot['prepare_memory'], 'requested': requested}
        totals = _ledger_totals(base, decisions, prospective)
        reasons = {}
        if totals['slots'] > profile['slots']:
            reasons['slots'] = {'limit': profile['slots'], 'projected': totals['slots']}
        if totals['memory'] > profile['memory']:
            reasons['memory'] = {'limit': profile['memory'], 'projected': totals['memory']}
        share_proof = None
        if foot['reserve'] == 'shared':
            share_proof = _share_proof(claim['id'], scenarios, conflicts, too_many_scenarios)
            if not share_proof['usable']:
                reasons['fault_model'] = share_proof['reason']
        scenario_verdict = _verify_claim(profile, totals, scenarios, claim, foot, phase)
        honored = not reasons and all(v['fits'] for v in scenario_verdict)
        if not honored:
            # Rejected requests reserve nothing; totals reflect honored load only.
            totals = _ledger_totals(base, decisions)
        decision = {**common, 'state': None, 'phase': phase, 'honored': honored,
                    'prepare_memory': foot['prepare_memory'], 'requested': requested,
                    'projected': totals, 'reasons': reasons,
                    'interval': {'from': interval_from, 'to': None},
                    'evidence': evidence, 'scenario_verdict': scenario_verdict}
        if share_proof is not None:
            decision['share_proof'] = share_proof
        if info['stage'] == 'release_pending':
            decision['state'] = ('source_release_pending' if honored
                                 else 'commitment_revised_awaiting')
        else:
            decision['state'] = _decision_state(info['stage'], honored, foot, share_proof)
        decisions.append(decision)
    held = _ledger_totals(base, decisions)
    scenario_peaks = []
    for scenario in scenarios:
        starters = [cid for cid in scenario['starts']
                    if _binds_target(view.get('resume_claim', cid), cohort, generation)]
        scenario_peaks.append({'scenario': scenario['id'], 'at': scenario['at'],
                               'starters': starters, 'slots': held['slots'], 'memory': held['memory'],
                               'fits': held['slots'] <= profile['slots']
                               and held['memory'] <= profile['memory'],
                               'evidence': {scenario['id']: scenario['rev']}})
    return {'profile': profile,
            'baseline': {'slots': base['slots'], 'memory': base['memory'], 'streams': occupants},
            'scenarios': scenario_peaks,
            'fault_model_disputed': too_many_scenarios or bool(conflicts),
            'shared_conflicts': sorted(conflicts),
            'occupancy_disputes': occupancy_disputes,
            'commitments': decisions,
            'totals': held,
            'within_limits': {'slots': held['slots'] <= profile['slots'],
                              'memory': held['memory'] <= profile['memory']},
            'headroom': {'slots': profile['slots'] - held['slots'],
                         'memory': profile['memory'] - held['memory']}}


def _decision_state(stage, honored, foot, share_proof):
    if honored:
        return 'active_committed' if stage == 'active' else 'prepare_committed'
    if stage == 'active':
        return 'commitment_revised_awaiting'
    if foot['reserve'] == 'shared' and share_proof is not None and not share_proof['usable']:
        return 'shared_backup_unproven'
    return 'prepare_denied'


def evaluate_claim(view, key, at):
    claim = view.get('resume_claim', key)
    if not claim or claim['at'] > at:
        return {'state': 'claim_missing', 'claim': key}
    profile = effective_profile(view, claim['target'], claim['to_generation'], at)
    if profile is None:
        return {'state': 'capacity_contract_absent', 'claim': key,
                'cohort': claim['target'], 'generation': claim['to_generation']}
    foot = view.get('migration_footprint', key)
    if not foot:
        return {'state': 'capacity_need_undeclared', 'claim': key,
                'cohort': claim['target'], 'generation': claim['to_generation']}
    info = claim_stage(view, claim, at)
    if info['stage'] == 'undeclared':
        return {'state': 'capacity_need_undeclared', 'claim': key}
    if info['stage'] == 'unprepared':
        return {'state': 'capacity_not_requested', 'claim': key,
                'reason': info['prepared']['state']}
    ledger = admissions(view, claim['target'], claim['to_generation'], at)
    decision = next((d for d in ledger['commitments'] if d['claim'] == key), None)
    if decision is None:
        return {'state': 'capacity_not_requested', 'claim': key}
    return decision


def cohort_report(view, cohort, at):
    row = view.get('listener_cohort', cohort)
    if not row:
        return {'state': 'cohort_missing', 'cohort': cohort, 'at': at}
    generation = row['generation']
    profile = effective_profile(view, cohort, generation, at)
    if profile is None:
        return {'state': 'capacity_contract_absent', 'cohort': cohort,
                'generation': generation, 'at': at}
    ledger = admissions(view, cohort, generation, at)
    prepared = [d for d in ledger['commitments'] if d['phase'] == 'prepare']
    active = [d for d in ledger['commitments'] if d['phase'] == 'active']
    return {'state': 'capacity_report', 'cohort': cohort, 'generation': generation, 'at': at,
            'profile': profile, 'baseline': ledger['baseline'],
            'prepared': prepared, 'active': active,
            'scenarios': ledger['scenarios'],
            'fault_model_disputed': ledger['fault_model_disputed'],
            'shared_conflicts': ledger['shared_conflicts'],
            'occupancy_disputes': ledger['occupancy_disputes'],
            'commitments': ledger['commitments'],
            'totals': ledger['totals'], 'headroom': ledger['headroom'],
            'within_limits': ledger['within_limits']}
