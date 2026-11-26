from support import Baseline, OTHER, attest, claim, event, restore


class SessionTests(Baseline):
    def session(self, at=45):
        return self.op('session', 'stream-1', at=at)

    def test_one_sided_higher_cursor_does_not_replace_joint_frontier(self):
        self.append(attest('client-ahead', 'client', 43, offset=43))
        self.assertEqual(self.session()['checkpoint']['offset'], 42)
        self.assertEqual(self.session()['state'], 'resume_prepared')
        self.append(attest('app-ahead', 'application', 44, offset=43))
        self.assertEqual(self.session()['state'], 'checkpoint_superseded_or_stale')

    def test_checkpoint_expiry_is_inclusive_and_preserves_source_generation(self):
        self.assertEqual(self.session(at=56)['state'], 'resume_prepared')
        late = self.session(at=57)
        self.assertEqual((late['state'], late['active']['generation']), ('checkpoint_superseded_or_stale', 1))

    def test_two_same_generation_claims_remain_disputed(self):
        self.append(claim('fork-1', 43, target='orange'))
        self.assertEqual(self.session()['claims'], ['fork-1', 'transfer-1'])
        self.assertEqual(self.decide(route='drain')['state'], 'continuity_disputed')

    def test_wrong_restore_generation_or_hash_cannot_activate(self):
        self.append(restore('foreign-generation', 44, generation=3, digest=OTHER))
        self.assertEqual(self.session()['state'], 'restore_disputed')
        self.assertEqual(self.decide()['state'], 'await_resume_proof')
        self.fixture('activated')
        result = self.session(at=48)
        self.assertEqual((result['state'], result['active']['generation']), ('activation_disputed', 1))
        self.assertEqual(self.decide(at=48, route='drain')['state'], 'continuity_disputed')

    def test_pre_restore_activation_is_disputed(self):
        self.append(event('resume_activation', 'early', session='stream-1', claim='transfer-1',
                          client='reader-7', at=43))
        self.assertEqual(self.session()['state'], 'activation_disputed')

    def test_later_reject_and_old_claim_do_not_reopen_active_source(self):
        self.fixture('activated')
        self.append(restore('later-rejection', 48, state='rejected'), claim('old-source-after-fence', 49, target='orange'))
        result = self.session(at=50)
        self.assertEqual(result['active'], {'cohort': 'green', 'generation': 2, 'since': 47})
        self.assertEqual(self.decide(at=50, route='drain')['state'], 'resume_committed')

    def test_subsequent_generation_requires_new_two_sided_proof(self):
        self.fixture('activated')
        self.append(claim('transfer-2', 50, source='green', target='amber', generation=2),
                    restore('amber-restore', 51, cohort='amber', generation=3, claim_id='transfer-2'))
        self.assertEqual(self.session(at=52)['state'], 'claim_unproven')
        self.append(attest('client-gen2', 'client', 49, cohort='green', generation=2),
                    attest('app-gen2', 'application', 50, cohort='green', generation=2),
                    event('resume_activation', 'confirm-2', session='stream-1', claim='transfer-2',
                          client='reader-7', at=52))
        result = self.session(at=52)
        self.assertEqual([p['to_generation'] for p in result['history']], [2, 3])
        self.assertEqual(result['active']['cohort'], 'amber')
