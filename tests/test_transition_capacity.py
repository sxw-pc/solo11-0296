import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from ingress_drain.evidence import ingest, open_db, read
from ingress_drain.service import VALIDATORS, dispatch


def digest(name):
    return hashlib.sha256(name.encode()).hexdigest()


def ev(kind, key, rev=1, **body):
    return {'kind': kind, 'id': key, 'rev': rev, 'body': body or None}


def cohorts(db):
    # Two listener cohorts: blue generation 1 (source), green generation 2 (target).
    ingest(db, json.dumps([
        ev('listener_cohort', 'blue', app='feed', region='north', listener='blue-in',
           generation=1, protocols=['event-v1'], priority=0, start=0, end=200),
        ev('listener_cohort', 'green', app='feed', region='north', listener='green-in',
           generation=2, protocols=['event-v1'], priority=1, start=0, end=200),
        ev('listener_event', 'blue-ready', cohort='blue', generation=1, at=5, state='ready'),
        ev('listener_event', 'green-ready', cohort='green', generation=2, at=5, state='ready'),
    ]).encode(), VALIDATORS)


def agreement(db, stream, cohort='blue', generation=1):
    ingest(db, json.dumps([ev(
        'session_agreement', stream, app='feed', client=f'{stream}-client', protocol='event-v1',
        cohort=cohort, generation=generation, opened=6, checkpoint_age=100,
        routes=['resume', 'drain'])]).encode(), VALIDATORS)


def checkpoints(db, stream, at, offset, cohort='blue', generation=1):
    d = digest(f'{stream}/{offset}')
    ingest(db, json.dumps([
        ev('checkpoint_attestation', f'{stream}-cp-c', session=stream, side='client', at=at,
           offset=offset, digest=d, cohort=cohort, generation=generation),
        ev('checkpoint_attestation', f'{stream}-cp-a', session=stream, side='application', at=at + 1,
           offset=offset, digest=d, cohort=cohort, generation=generation),
    ]).encode(), VALIDATORS)
    return d


def claim(db, stream, cid, at, offset, source='blue', target='green', generation=1):
    d = digest(f'{stream}/{offset}')
    ingest(db, json.dumps([ev(
        'resume_claim', cid, session=stream, client=f'{stream}-client', source=source,
        target=target, from_generation=generation, to_generation=generation + 1,
        at=at, offset=offset, digest=d)]).encode(), VALIDATORS)
    return d


def restore(db, stream, cid, at, d):
    ingest(db, json.dumps([ev(
        'restore_receipt', f'{cid}-restore', session=stream, claim=cid, cohort='green',
        generation=2, at=at, offset=42, digest=d, state='restored')]).encode(), VALIDATORS)


def activate(db, stream, cid, at):
    ingest(db, json.dumps([ev(
        'resume_activation', f'{cid}-activate', session=stream, claim=cid,
        client=f'{stream}-client', at=at)]).encode(), VALIDATORS)


def release_source(db, cid, at):
    ingest(db, json.dumps([ev('source_release', f'{cid}-release', claim=cid, at=at)]).encode(),
           VALIDATORS)


def footprint(db, cid, prepare_memory, active_slots, active_memory, reserve='independent'):
    ingest(db, json.dumps([ev(
        'migration_footprint', cid, claim=cid, prepare_memory=prepare_memory,
        active_slots=active_slots, active_memory=active_memory, reserve=reserve)]).encode(),
        VALIDATORS)


def profile(db, at, slots, memory, cohort='green', generation=2, key='green-cap', rev=1):
    ingest(db, json.dumps([ev(
        'capacity_profile', key, rev, cohort=cohort, generation=generation, at=at,
        slots=slots, memory=memory)]).encode(), VALIDATORS)


def occupant(db, key, stream, at, slots, memory, state, cohort='green', generation=2, rev=1):
    ingest(db, json.dumps([ev(
        'stream_occupancy', key, rev, stream=stream, cohort=cohort, generation=generation, at=at,
        slots=slots, memory=memory, state=state)]).encode(), VALIDATORS)


def scenario(db, key, at, starts, rev=1):
    ingest(db, json.dumps([ev('fault_scenario', key, rev, at=at, starts=starts)]).encode(),
           VALIDATORS)


class CapacityCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        self.tmp.close()
        self.addCleanup(lambda: Path(self.tmp.name).unlink(missing_ok=True))
        self.db = open_db(self.tmp.name, VALIDATORS)
        self.addCleanup(self.db.close)

    def append(self, *rows):
        return ingest(self.db, json.dumps(list(rows)).encode(), VALIDATORS)

    def op(self, name, *args, at):
        return read(self.db, [name, *args, at], dispatch)

    def capacity(self, cohort='green', at=100):
        return self.op('capacity', cohort, at=at)

    def session(self, stream, at):
        return self.op('session', stream, at=at)

    def placement(self, at):
        return self.op('placement', 'feed', 'north', 'event-v1', at=at)

    def stream_migration(self, db, stream, cid, restore_at, offset=42, claim_at=None):
        agreement(db, stream)
        checkpoints(db, stream, 30, offset)
        d = claim(db, stream, cid, claim_at or restore_at - 2, offset)
        restore(db, stream, cid, restore_at, d)
        return d

    def claim_verdict(self, cid, at):
        from ingress_drain import capacity as cap
        from ingress_drain.evidence import View
        view = View(self.db)
        return cap.evaluate_claim(view, cid, at)


class PrepareOverlapTests(CapacityCase):
    """Real dual-resource overlap while neither migration has activated."""

    def build(self):
        cohorts(self.db)
        profile(self.db, 10, slots=4, memory=6)
        # Two flows already live on the target: 2 slots / 2 memory.
        occupant(self.db, 'occ-x', 'flow-x', 11, slots=1, memory=2, state='established')
        # Two source streams, each prepares a migration needing 3 prepare memory;
        # after activation each holds 1 slot / 2 memory.
        self.stream_migration(self.db, 'stream-a', 'move-a', restore_at=43)
        self.stream_migration(self.db, 'stream-b', 'move-b', restore_at=44)
        footprint(self.db, 'move-a', prepare_memory=3, active_slots=1, active_memory=2)
        footprint(self.db, 'move-b', prepare_memory=3, active_slots=1, active_memory=2)

    def test_second_prepare_is_denied_while_first_holds_real_memory(self):
        self.build()
        report = self.capacity(at=45)
        by_claim = {d['claim']: d for d in report['commitments']}
        a, b = by_claim['move-a'], by_claim['move-b']
        # A is admitted on real headroom: 2 baseline + 3 prepare = 5 <= 6.
        self.assertEqual((a['state'], a['phase'], a['honored']),
                         ('prepare_committed', 'prepare', True))
        # B cannot count A as already switched: 5 + 3 = 8 > 6, and slots are
        # checked too (prepare takes no slot but the limit still applies).
        self.assertEqual((b['state'], b['phase'], b['honored']),
                         ('prepare_denied', 'prepare', False))
        self.assertEqual(b['reasons']['memory'], {'limit': 6, 'projected': 8})
        self.assertEqual(report['totals'], {'slots': 1, 'memory': 5})
        self.assertEqual(report['headroom'], {'slots': 3, 'memory': 1})
        # A ready cohort that cannot honor B's request stops new admission.
        self.assertEqual(self.placement(at=45)['excluded']['green'], 'capacity_overcommitted')
        # Session B waits on a capacity commitment; session A stays prepared.
        self.assertEqual(self.session('stream-a', 45)['state'], 'resume_prepared')
        pending = self.session('stream-b', 45)
        self.assertEqual(pending['state'], 'resume_capacity_pending')
        self.assertEqual(pending['capacity']['state'], 'prepare_denied')

    def test_activation_and_source_release_then_old_flow_exit_reopen_admission(self):
        self.build()
        self.assertEqual(self.claim_verdict('move-b', 45)['state'], 'prepare_denied')
        # Real activation of A plus source-side release evidence.
        activate(self.db, 'stream-a', 'move-a', 46)
        release_source(self.db, 'move-a', 47)
        # Only after BOTH activation and source release may occupancy move:
        # target now holds 1 slot / 2 memory for A on top of the baseline 1/2.
        mid = self.capacity(at=47)
        a = next(d for d in mid['commitments'] if d['claim'] == 'move-a')
        self.assertEqual((a['state'], a['phase']), ('active_committed', 'active'))
        self.assertEqual(mid['totals'], {'slots': 2, 'memory': 4})
        # B still does not fit: 4 + 3 = 7 > 6, so the old proof cannot carry.
        self.assertEqual(self.claim_verdict('move-b', 47)['state'], 'prepare_denied')
        # An old target flow exits, freeing real memory; only active A holds a slot.
        occupant(self.db, 'occ-x-release', 'flow-x', 48, slots=1, memory=2, state='released')
        report = self.capacity(at=48)
        by_claim = {d['claim']: d for d in report['commitments']}
        self.assertEqual((by_claim['move-a']['state'], by_claim['move-b']['state']),
                         ('active_committed', 'prepare_committed'))
        # Active A (1 slot/2 memory) plus B's prepare-only reservation (3 memory).
        self.assertEqual(report['totals'], {'slots': 1, 'memory': 5})
        self.assertEqual(self.session('stream-b', 48)['state'], 'resume_prepared')

    def test_activation_without_source_release_keeps_prepare_reservation(self):
        self.build()
        activate(self.db, 'stream-a', 'move-a', 46)
        verdict = self.claim_verdict('move-a', 46)
        self.assertEqual(verdict['state'], 'source_release_pending')
        # Neither side moved: prepare memory still reserved, no slot consumed.
        report = self.capacity(at=46)
        self.assertEqual(report['totals'], {'slots': 1, 'memory': 5})
        self.assertEqual(self.session('stream-a', 46)['state'], 'activation_capacity_pending')


class BackupReserveTests(CapacityCase):
    """Independent reservation vs proven shared backup (target has 3 memory)."""

    def _world(self, reserve):
        cohorts(self.db)
        profile(self.db, 10, slots=4, memory=3)
        self.stream_migration(self.db, 'stream-a', 'move-a', restore_at=43)
        self.stream_migration(self.db, 'stream-b', 'move-b', restore_at=44)
        footprint(self.db, 'move-a', 3, 1, 2, reserve=reserve)
        footprint(self.db, 'move-b', 3, 1, 2, reserve=reserve)

    def test_independent_reservation_commits_only_one(self):
        self._world('independent')
        report = self.capacity(at=45)
        states = {d['claim']: d['state'] for d in report['commitments']}
        self.assertEqual(states, {'move-a': 'prepare_committed', 'move-b': 'prepare_denied'})
        denied = next(d for d in report['commitments'] if d['claim'] == 'move-b')
        self.assertEqual(denied['reasons']['memory'], {'limit': 3, 'projected': 6})

    def test_shared_backup_under_mutex_fault_proof_commits_both(self):
        self._world('shared')
        # Each recovery task starts only in its own exclusive single fault.
        scenario(self.db, 'fault-a', 20, ['move-a'])
        scenario(self.db, 'fault-b', 21, ['move-b'])
        report = self.capacity(at=45)
        states = {d['claim']: d['state'] for d in report['commitments']}
        self.assertEqual(states, {'move-a': 'prepare_committed', 'move-b': 'prepare_committed'})
        for d in report['commitments']:
            self.assertEqual(d['share_proof'],
                             {'usable': True, 'reason': 'mutually_exclusive_single_fault'})
            self.assertTrue(all(v['fits'] for v in d['scenario_verdict']))
        # Real held memory is still only one prepare reservation (3 <= 3).
        self.assertEqual(report['totals'], {'slots': 0, 'memory': 3})
        # Audit shows each fault declaration together with its starter list.
        peaks = {p['scenario']: p for p in report['scenarios']}
        self.assertEqual(peaks['fault-a']['starters'], ['move-a'])
        self.assertEqual(peaks['fault-b']['starters'], ['move-b'])
        # The single shared pool is already reserved, so both projected peaks
        # hold the same real memory and stay within the 3-unit limit.
        self.assertTrue(all(p['fits'] for p in report['scenarios']))

    def test_simultaneously_possible_migrations_cannot_share_the_quota(self):
        self._world('shared')
        scenario(self.db, 'fault-a', 20, ['move-a'])
        scenario(self.db, 'fault-b', 21, ['move-b'])
        # A revision of the fault model puts both migrations in one fault:
        # the shared quota is no longer backed by a mutual-exclusion proof.
        scenario(self.db, 'fault-a', 22, ['move-a', 'move-b'], rev=2)
        report = self.capacity(at=45)
        self.assertTrue(report['fault_model_disputed'])
        self.assertEqual(report['shared_conflicts'], [('move-a', 'move-b')])
        states = {d['claim']: d['state'] for d in report['commitments']}
        self.assertEqual(set(states.values()), {'shared_backup_unproven'})
        for d in report['commitments']:
            self.assertFalse(d['honored'])
            self.assertEqual(d['reasons']['fault_model'], 'fault_model_disputed')
        self.assertEqual(self.placement(at=45)['excluded']['green'], 'capacity_overcommitted')

    def test_more_than_two_approved_scenarios_is_a_fault_model_dispute(self):
        self._world('shared')
        scenario(self.db, 'fault-a', 20, ['move-a'])
        scenario(self.db, 'fault-b', 21, ['move-b'])
        scenario(self.db, 'fault-c', 22, ['move-a'])
        report = self.capacity(at=45)
        self.assertTrue(report['fault_model_disputed'])
        self.assertTrue(all(d['reasons'].get('fault_model') == 'too_many_fault_scenarios'
                            for d in report['commitments']))


class PlacementRevisionTests(CapacityCase):
    """Revisions after prepare flip the activation verdict; active holds win."""

    def build(self):
        cohorts(self.db)
        # 4 slots / 6 memory; one baseline flow uses 1 slot / 2 memory.
        profile(self.db, 10, slots=4, memory=6)
        occupant(self.db, 'occ-x', 'flow-x', 11, slots=1, memory=2, state='established')
        self.stream_migration(self.db, 'stream-a', 'move-a', restore_at=43)
        footprint(self.db, 'move-a', prepare_memory=1, active_slots=1, active_memory=2)
        # B has a claim but no restore receipt yet, so it holds no capacity.
        agreement(self.db, 'stream-b')
        checkpoints(self.db, 'stream-b', 31, 42)
        claim(self.db, 'stream-b', 'move-b', 42, 42)
        footprint(self.db, 'move-b', prepare_memory=2, active_slots=1, active_memory=2)

    def test_scale_down_after_prepare_blocks_activation_until_revised_back(self):
        self.build()
        # A prepared against 2 baseline + 1 prepare = 3 memory.
        self.assertEqual(self.claim_verdict('move-a', 43)['state'], 'prepare_committed')
        # A placement revision scales the target down before activation:
        # baseline flow-x (1/2) plus active A (1/2) would need 4 memory,
        # but the new limit is 3 — the old proof cannot carry through.
        profile(self.db, 44, slots=4, memory=3, rev=2)
        activate(self.db, 'stream-a', 'move-a', 45)
        release_source(self.db, 'move-a', 45)
        blocked = self.session('stream-a', 45)
        self.assertEqual(blocked['state'], 'activation_capacity_pending')
        self.assertEqual(blocked['capacity']['state'], 'commitment_revised_awaiting')
        self.assertEqual(blocked['capacity']['reasons']['memory'],
                         {'limit': 3, 'projected': 4})
        self.assertEqual(self.placement(at=45)['excluded']['green'], 'capacity_overcommitted')
        # Revision reversed: capacity is restored and the same evidence activates.
        profile(self.db, 46, slots=4, memory=6, rev=3)
        active = self.session('stream-a', 46)
        self.assertEqual(active['state'], 'active')
        self.assertEqual(active['active'], {'cohort': 'green', 'generation': 2, 'since': 45})
        cap = next(p for p in active['history'] if p['claim'] == 'move-a')['capacity']
        self.assertEqual(cap['state'], 'active_committed')
        # The activation record binds cohort generation, interval and phase.
        self.assertEqual((cap['cohort'], cap['generation'], cap['phase']),
                         ('green', 2, 'active'))
        self.assertEqual(cap['interval']['from'], 45)

    def test_activated_commitment_is_not_stolen_by_later_prepare(self):
        self.build()
        activate(self.db, 'stream-a', 'move-a', 45)
        release_source(self.db, 'move-a', 45)
        self.assertEqual(self.session('stream-a', 45)['active']['generation'], 2)
        # B now completes its prepare and asks for the remaining room.
        d = digest('stream-b/42')
        restore(self.db, 'stream-b', 'move-b', 46, d)
        # Target holds baseline flow-x (1/2) + active A (1/2) = 2 slots/4 memory;
        # B needs 2 prepare memory: 4 + 2 = 6 fits exactly.
        ok = self.capacity(at=46)
        b = next(x for x in ok['commitments'] if x['claim'] == 'move-b')
        self.assertEqual((b['state'], b['honored']), ('prepare_committed', True))
        # A later admission must wait rather than evict A: a new flow consumes
        # the remaining headroom so B no longer fits, but A stays committed.
        occupant(self.db, 'occ-y', 'flow-y', 47, slots=1, memory=1, state='established')
        report = self.capacity(at=47)
        states = {x['claim']: x['state'] for x in report['commitments']}
        self.assertEqual(states['move-a'], 'active_committed')
        self.assertEqual(states['move-b'], 'prepare_denied')
        denied = next(x for x in report['commitments'] if x['claim'] == 'move-b')
        # baseline flow-x (2) + new flow-y (1) + active A (2) + B prepare (2)
        # = 7 > 6; A's committed share is never reclaimed.
        self.assertEqual(denied['reasons']['memory'], {'limit': 6, 'projected': 7})
        # A's reserved slot/memory are untouched inside the real ledger.
        a = next(x for x in report['active'] if x['claim'] == 'move-a')
        self.assertEqual(a['requested'], {'slots': 1, 'memory': 2})
        self.assertEqual(self.placement(at=47)['excluded']['green'], 'capacity_overcommitted')


class LegacyAndAuditTests(CapacityCase):
    def test_inputs_without_capacity_contract_keep_legacy_behavior(self):
        cohorts(self.db)
        self.stream_migration(self.db, 'stream-a', 'move-a', restore_at=43)
        activate(self.db, 'stream-a', 'move-a', 46)
        release_source(self.db, 'move-a', 47)
        # No capacity_profile anywhere: every capacity query is transparent.
        self.assertEqual(self.capacity(at=47)['state'], 'capacity_contract_absent')
        session = self.session('stream-a', 47)
        self.assertEqual(session['state'], 'active')
        self.assertNotIn('capacity', session['history'][0])
        # Placement still works purely on readiness/priority.
        self.assertEqual(self.placement(at=47)['state'], 'placed')

    def test_audit_query_sees_real_phases_not_just_planned_numbers(self):
        cohorts(self.db)
        profile(self.db, 10, slots=4, memory=6)
        occupant(self.db, 'occ-x', 'flow-x', 11, slots=1, memory=2, state='established')
        self.stream_migration(self.db, 'stream-a', 'move-a', restore_at=43)
        footprint(self.db, 'move-a', prepare_memory=3, active_slots=1, active_memory=2)
        scenario(self.db, 'fault-a', 20, ['move-a'])
        activate(self.db, 'stream-a', 'move-a', 46)
        release_source(self.db, 'move-a', 47)
        report = self.capacity(at=47)
        # Baseline stream evidence ids, not a bare planned figure.
        baseline = report['baseline']['streams'][0]
        self.assertEqual(baseline['stream'], 'flow-x')
        self.assertIn('occ-x', baseline['evidence'])
        commitment = report['commitments'][0]
        self.assertEqual(commitment['interval'], {'from': 47, 'to': None})
        self.assertEqual(commitment['cohort'], 'green')
        self.assertEqual(commitment['generation'], 2)
        # The commitment carries the real restore, activation and release proof.
        self.assertIn('move-a-restore', commitment['evidence'])
        self.assertIn('move-a-activate', commitment['evidence'])
        self.assertIn('move-a-release', commitment['evidence'])
        # Scenario audit retains the fault declaration evidence.
        self.assertEqual(report['scenarios'][0]['evidence'], {'fault-a': 1})
        # Profile revision evidence is exposed.
        self.assertIn('green-cap', report['profile']['evidence'])

    def test_occupancy_timeline_dispute_is_surfaced(self):
        cohorts(self.db)
        profile(self.db, 10, slots=4, memory=6)
        occupant(self.db, 'occ-x-1', 'flow-x', 11, slots=1, memory=2, state='established')
        occupant(self.db, 'occ-x-2', 'flow-x', 12, slots=1, memory=2, state='released')
        occupant(self.db, 'occ-x-3', 'flow-x', 13, slots=1, memory=2, state='established')
        report = self.capacity(at=47)
        self.assertEqual(report['occupancy_disputes'][0]['stream'], 'flow-x')
        self.assertEqual(self.placement(at=47)['excluded']['green'], 'capacity_overcommitted')

    def test_released_stream_frees_real_capacity_through_timeline(self):
        cohorts(self.db)
        profile(self.db, 10, slots=4, memory=6)
        occupant(self.db, 'occ-x-1', 'flow-x', 11, slots=1, memory=2, state='established')
        before = self.capacity(at=12)
        self.assertEqual(before['baseline']['slots'], 1)
        occupant(self.db, 'occ-x-2', 'flow-x', 13, slots=1, memory=2, state='released')
        after = self.capacity(at=14)
        self.assertEqual(after['baseline']['streams'], [])
        self.assertEqual(after['totals'], {'slots': 0, 'memory': 0})


class DispositionCapacityTests(CapacityCase):
    def test_resume_offer_waits_when_commitment_not_honorable_but_drain_keeps_source(self):
        from ingress_drain.evidence import read as read_query
        cohorts(self.db)
        profile(self.db, 10, slots=4, memory=4)
        # Baseline alone already consumes the whole memory budget.
        occupant(self.db, 'occ-x', 'flow-x', 11, slots=1, memory=4, state='established')
        self.stream_migration(self.db, 'stream-a', 'move-a', restore_at=43)
        footprint(self.db, 'move-a', prepare_memory=3, active_slots=1, active_memory=2)
        self.append(ev('handover_plan', 'move-a', app='feed', region='north', source='blue',
                       source_generation=1, target='green', target_generation=2,
                       start=40, deadline=90, routes=['resume', 'drain']),
                    ev('listener_event', 'blue-fence', cohort='blue', generation=1,
                       at=40, state='fenced'),
                    ev('stream_request', 'req-a', session='stream-a', cohort='blue',
                       generation=1, started=30, semantics='mutation'),
                    ev('request_observation', 'req-commit', request='req-a', cohort='blue',
                       generation=1, at=34, offset=42, digest=digest('stream-a/42'),
                       state='committed'))
        blocked = read_query(self.db, ['disposition', 'req-a', 'move-a', 45, 'resume'], dispatch)
        self.assertEqual(blocked['state'], 'await_capacity_commitment')
        self.assertEqual(blocked['capacity']['state'], 'prepare_denied')
        # The drain route never needed target capacity and keeps the source.
        drained = read_query(self.db, ['disposition', 'req-a', 'move-a', 45, 'drain'], dispatch)
        self.assertEqual(drained['state'], 'keep_source')
        # Once an old flow exits, the same evidence produces a resume offer.
        occupant(self.db, 'occ-x-off', 'flow-x', 46, slots=1, memory=4, state='released')
        offered = read_query(self.db, ['disposition', 'req-a', 'move-a', 46, 'resume'], dispatch)
        self.assertEqual(offered['state'], 'offer_resume')


if __name__ == '__main__':
    unittest.main()
