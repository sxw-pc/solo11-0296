"""Stable, authorized placement inside a substitutable listener pool.

The fixed scenario uses two listeners, four sessions and a single pool revision:
A ("blue", generation 4) holds three sessions, B ("green", generation 4) holds
one, each member carries three slots, and the pool explicitly grants mutual
substitution including migration.

`hosting` is always derived from the sessions' activation chains, never from a
suggestion, so "balanced on paper" is distinguished from a real reconnect.
"""

from support import Baseline, DIGEST, event
from ingress_drain.evidence import open_db
from ingress_drain.service import VALIDATORS


def cohort(key, listener, generation, priority=1, start=10, end=120):
    return event('listener_cohort', key, app='feed', region='north', listener=listener,
                 generation=generation, protocols=['event-v1'], priority=priority,
                 start=start, end=end)


def ready(key, key_cohort, generation, at=12):
    return event('listener_event', key, cohort=key_cohort, generation=generation, at=at,
                 state='ready')


def agreement(session, key_cohort='blue', generation=1, opened=15,
              routes=('resume', 'drain', 'migrate'), rev=1):
    return event('session_agreement', session, rev, app='feed', client=f'{session}-client',
                 protocol='event-v1', cohort=key_cohort, generation=generation,
                 opened=opened, checkpoint_age=60, routes=list(routes))


def checkpoint(key, side, session, at, key_cohort, generation):
    return event('checkpoint_attestation', key, session=session, side=side, at=at,
                 offset=42, digest=DIGEST, cohort=key_cohort, generation=generation)


def pool(rev=1, members=('blue', 'green'), capacity=3, routes=('resume', 'drain', 'migrate')):
    return event('listener_pool', 'pool', rev, app='feed', region='north', members=list(members),
                 capacity=capacity, protocols=['event-v1'], routes=list(routes),
                 start=10, end=120)


class PooledBaseline(Baseline):
    """A3/B1 over a mutually substitutable pool with a three-slot limit."""

    declared = True

    def setUp(self):
        # Independent of the shipped handover fixtures: exactly two listeners,
        # four sessions and one pool revision of its own.
        self.db = open_db(':memory:', VALIDATORS)
        self.addCleanup(self.db.close)
        rows = [cohort('blue', 'blue-in', 4), cohort('green', 'green-in', 4),
                ready('blue-ready', 'blue', 4), ready('green-ready', 'green', 4),
                agreement('s-a1'), agreement('s-a2'), agreement('s-a3'), agreement('s-b1', 'green')]
        if self.declared:
            rows.append(pool())
        self.append(*rows)

    def place(self, at=45):
        return self.op('placement', 'feed', 'north', 'event-v1', at=at)

    def migrate(self, session, at=45, source='blue', target='green'):
        """Apply a real reconnect: matching checkpoints, claim, restore and activation.

        Session generations are their own axis: every agreement starts at
        generation 1, so a move advances that session from 1 to 2.
        """
        prefix = f'{session}-{source}-{target}'
        self.append(
            checkpoint(f'{prefix}-c', 'client', session, at - 1, source, 1),
            checkpoint(f'{prefix}-a', 'application', session, at - 1, source, 1),
            event('resume_claim', f'{prefix}-claim', session=session, client=f'{session}-client',
                  source=source, target=target, from_generation=1, to_generation=2,
                  at=at, offset=42, digest=DIGEST),
            event('restore_receipt', f'{prefix}-restore', session=session, claim=f'{prefix}-claim',
                  cohort=target, generation=2, at=at, offset=42,
                  digest=DIGEST, state='restored'),
            event('resume_activation', f'{prefix}-activate', session=session,
                  claim=f'{prefix}-claim', client=f'{session}-client', at=at))


class StablePoolPlacementTests(PooledBaseline):
    def test_3_to_1_layout_is_legal_and_admits_a_new_connection(self):
        result = self.place()
        self.assertEqual(result['state'], 'placed')
        self.assertEqual(result['pool'], 'pool')
        self.assertEqual(result['capacity'], 3)
        # Actual holders come from activation chains: A holds three, B one.
        self.assertEqual(result['hosting'], {'blue': ['s-a1', 's-a2', 's-a3'],
                                             'green': ['s-b1']})
        # A is full, so the slot limit — not a priority dispute and not a
        # report reassignment — sends the new connection to B.
        self.assertEqual(result['cohort'], 'green')
        self.assertEqual(result['excluded_members'], {'blue': 'at_capacity'})
        self.assertEqual(result['hosting']['blue'], ['s-a1', 's-a2', 's-a3'])

    def test_stable_key_breaks_the_tie_inside_the_declared_pool(self):
        # Before any session has opened, both members are equally preferred and
        # both have room. The declared substitutable contract resolves that with
        # the stable key instead of a dispute; sha256('blue') sorts first.
        outcome = self.place(at=12)
        self.assertEqual(outcome['state'], 'placed')
        self.assertEqual(outcome['cohort'], 'blue')
        self.assertEqual(outcome['hosting'], {'blue': [], 'green': []})
        self.assertEqual(outcome['excluded_members'], {})

    def test_stable_key_satisfies_authorization_and_capacity_together(self):
        result = self.place()
        self.assertIn(result['cohort'], result['hosting'])
        self.assertLessEqual(len(result['hosting'][result['cohort']]) + 1, result['capacity'])
        # No member is dropped from the report; capacity is surfaced, not hidden.
        self.assertEqual(set(result['hosting']), {'blue', 'green'})
        self.assertEqual(result['excluded_members'], {'blue': 'at_capacity'})

    def test_minimal_plan_moves_nothing_but_balance_plan_has_one_real_a_to_b(self):
        outcome = self.place()
        minimal = outcome['minimal']
        self.assertEqual((minimal['moves'], minimal['reconnect']), (0, None))
        self.assertEqual(minimal['sessions'], {'blue': 3, 'green': 1})
        self.assertEqual(outcome['hosting']['blue'], ['s-a1', 's-a2', 's-a3'])

        migration = outcome['migration']
        self.assertEqual((migration['source'], migration['target']), ('blue', 'green'))
        self.assertIn(migration['session'], ['s-a1', 's-a2', 's-a3'])
        self.assertEqual(migration['authority'], 'pool_migrate')
        self.assertEqual(migration['reconnect_responsibility'], 'source_listener')
        self.assertEqual(migration['before'], {'blue': 3, 'green': 1})
        self.assertEqual(migration['after'], {'blue': 2, 'green': 2})
        for count in migration['after'].values():
            self.assertLessEqual(count, migration['capacity'])
        self.assertEqual(outcome['suggestion']['session'], migration['session'])
        self.assertEqual((outcome['suggestion']['source'], outcome['suggestion']['target']),
                         ('blue', 'green'))
        self.assertFalse(outcome['suggestion']['applied'])
        self.assertFalse(outcome['suggestion']['enforced'])

    def test_pending_suggestion_frees_no_slot_and_places_no_session(self):
        outcome = self.place()
        session = outcome['suggestion']['session']
        # The suggestion is not applied: A is still full and B still hosts one.
        self.assertEqual(outcome['hosting']['blue'], ['s-a1', 's-a2', 's-a3'])
        self.assertEqual(outcome['hosting']['green'], ['s-b1'])
        self.assertNotIn(session, outcome['hosting']['green'])
        # A new connection therefore cannot borrow the proposed source seat.
        self.assertEqual(outcome['excluded_members'].get('blue'), 'at_capacity')
        self.assertEqual(outcome['cohort'], 'green')
        self.assertEqual(self.op('session', session, at=45)['active'],
                         {'cohort': 'blue', 'generation': 1, 'since': 15})

    def test_completed_reconnect_moves_real_ownership_and_keeps_history(self):
        session = self.place()['suggestion']['session']
        self.migrate(session, at=50)
        after = self.place(at=52)
        self.assertEqual(after['hosting']['blue'],
                         sorted([s for s in ['s-a1', 's-a2', 's-a3'] if s != session]))
        self.assertEqual(after['hosting']['green'], sorted(['s-b1', session]))
        self.assertEqual(len(after['hosting']['blue']), 2)
        self.assertEqual(len(after['hosting']['green']), 2)
        self.assertIsNone(after['migration'])
        self.assertIsNone(after['suggestion'])

        history = self.op('session', session, at=52)
        self.assertEqual(history['active'], {'cohort': 'green', 'generation': 2, 'since': 50})
        self.assertEqual(history['history'][0]['source'], 'blue')
        self.assertEqual(history['history'][0]['target'], 'green')
        self.assertEqual(history['history'][0]['activated_at'], 50)
        self.assertEqual(history['history'][0]['pool_activation'], 'pool')

    def test_retracted_pool_before_activation_blocks_the_move(self):
        session = self.place()['suggestion']['session']
        # Withdraw the only pool revision before any reconnect evidence exists.
        self.append({'kind': 'listener_pool', 'id': 'pool', 'rev': 2, 'body': None})
        self.migrate(session, at=49)
        blocked = self.op('session', session, at=52)
        self.assertEqual(blocked['state'], 'activation_disputed')
        self.assertEqual(blocked['activation_gate']['state'], 'pool_not_authorized')
        self.assertEqual(blocked['active'], {'cohort': 'blue', 'generation': 1, 'since': 15})
        # All three sessions remain on A; nothing is pre-reported as balanced.
        for key in ('s-a1', 's-a2', 's-a3'):
            self.assertEqual(self.op('session', key, at=52)['active']['cohort'], 'blue')

    def test_pool_revision_that_drops_the_target_blocks_activation(self):
        session = self.place()['suggestion']['session']
        self.append(pool(rev=2, members=['blue']))
        self.migrate(session, at=49)
        blocked = self.op('session', session, at=52)
        self.assertEqual(blocked['state'], 'activation_disputed')
        self.assertEqual(blocked['activation_gate']['state'], 'pool_not_authorized')
        self.assertEqual(blocked['active']['cohort'], 'blue')

    def test_target_withdrawn_before_activation_blocks_the_move(self):
        session = self.place()['suggestion']['session']
        self.append(event('listener_event', 'green-closed', cohort='green', generation=4,
                          at=48, state='closed'))
        self.migrate(session, at=49)
        blocked = self.op('session', session, at=52)
        self.assertEqual(blocked['state'], 'activation_disputed')
        self.assertEqual(blocked['activation_gate']['state'], 'target_not_ready')
        self.assertEqual(blocked['active']['cohort'], 'blue')

    def test_capacity_is_rechecked_at_activation_not_just_at_suggestion(self):
        session = self.place()['suggestion']['session']
        # Unrelated sessions arrive on B, filling its three slots.
        self.append(agreement('s-b2', 'green', 1), agreement('s-b3', 'green', 1))
        self.migrate(session, at=49)
        blocked = self.op('session', session, at=52)
        self.assertEqual(blocked['state'], 'activation_disputed')
        self.assertEqual(blocked['activation_gate']['state'], 'pool_at_capacity')
        self.assertEqual(blocked['activation_gate']['load'], 3)
        self.assertEqual(blocked['active']['cohort'], 'blue')

    def test_overloaded_member_is_reported_not_hashed_away(self):
        # A already exceeds its three slots; placement must refuse rather than
        # hash the tie and silently drop the overloaded member.
        self.append(agreement('s-a4'), agreement('s-b2', 'green'), agreement('s-b3', 'green'))
        full = self.place(at=60)
        self.assertEqual(full['state'], 'pool_at_capacity')
        self.assertEqual(full['candidates'], ['blue', 'green'])
        self.assertEqual(full['excluded_members'],
                         {'blue': 'at_capacity', 'green': 'at_capacity'})
        self.assertEqual(full['hosting'],
                         {'blue': ['s-a1', 's-a2', 's-a3', 's-a4'],
                          'green': ['s-b1', 's-b2', 's-b3']})

    def test_pool_without_migrate_grant_keeps_the_ordinary_dispute(self):
        self.append(pool(rev=2, routes=['resume', 'drain']))
        outcome = self.place()
        self.assertEqual(outcome['state'], 'placement_disputed')
        self.assertEqual(outcome['candidates'], ['blue', 'green'])
        self.assertNotIn('suggestion', outcome)


class OrdinaryDisputeTests(PooledBaseline):
    declared = False

    def test_same_level_ambiguity_without_declared_pool_still_disputes(self):
        outcome = self.place()
        self.assertEqual(outcome['state'], 'placement_disputed')
        self.assertEqual(outcome['candidates'], ['blue', 'green'])
        self.assertNotIn('hosting', outcome)


class ForeignListenerTests(PooledBaseline):
    def test_pool_contract_cannot_reach_an_unlisted_listener(self):
        self.append(cohort('amber', 'amber-in', 4), ready('amber-ready', 'amber', 4, at=20))
        outcome = self.place()
        self.assertEqual(outcome['state'], 'placement_disputed')
        self.assertEqual(outcome['candidates'], ['amber', 'blue', 'green'])


class HistoryImmutableTests(PooledBaseline):
    def test_later_load_and_new_ratio_do_not_rewrite_the_activation(self):
        session = self.place()['suggestion']['session']
        self.migrate(session, at=50)
        first = self.op('session', session, at=52)
        self.assertEqual(first['active'], {'cohort': 'green', 'generation': 2, 'since': 50})
        recorded = first['history'][0]
        # Later traffic, a new balance ratio and even a pool withdrawal cannot
        # change what actually happened at activation time.
        self.append(agreement('s-a4'), agreement('s-b2', 'green'),
                    pool(rev=2, capacity=2, members=['blue', 'green']))
        later = self.op('session', session, at=70)
        self.assertEqual(later['active'], first['active'])
        self.assertEqual(later['history'][0]['activated_at'], 50)
        self.assertEqual(later['history'][0]['source'], 'blue')
        self.assertEqual(later['history'][0]['target'], 'green')
        self.assertEqual(later['history'][0]['checkpoint'], recorded['checkpoint'])
        self.assertEqual(later['history'][0]['activation_evidence'],
                         recorded['activation_evidence'])

    def test_activation_seen_before_withdrawal_survives_it(self):
        session = self.place()['suggestion']['session']
        self.migrate(session, at=50)
        self.append({'kind': 'listener_pool', 'id': 'pool', 'rev': 2, 'body': None})
        after = self.op('session', session, at=52)
        self.assertEqual(after['active'], {'cohort': 'green', 'generation': 2, 'since': 50})
        self.assertEqual(after['history'][0]['activated_at'], 50)
        self.assertEqual(after['history'][0]['pool_activation'], 'pool')
