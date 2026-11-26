from support import Baseline, OTHER, attest, event, observation


class RequestDispositionTests(Baseline):
    def journal(self, at=45, request='request-1'):
        return self.op('request', request, at=at)

    def test_same_prepared_boundary_supports_resume_offer_and_affine_drain(self):
        resume, drain = self.decide(), self.decide(route='drain')
        self.assertEqual((resume['state'], resume['checkpoint_offset'], drain['state']), ('offer_resume', 42, 'keep_source'))
        self.assertEqual(resume['session']['active'], drain['session']['active'])
        self.assertEqual(resume['session']['active']['generation'], 1)
        self.append(event('handover_plan', 'move-1', 2, app='feed', region='north', source='blue',
                          source_generation=4, target='green', target_generation=5, start=40,
                          deadline=60, routes=['drain']))
        self.assertEqual(self.decide()['state'], 'route_ungranted')
        self.assertEqual(self.decide(route='drain')['state'], 'keep_source')

    def test_checkpoint_dispute_withholds_offer_until_repair_and_activation(self):
        self.assertEqual(self.decide()['state'], 'offer_resume')
        self.fixture('checkpoint-dispute')
        blocked = self.decide()
        self.assertEqual((blocked['state'], blocked['session']['checkpoint']['state']),
                         ('await_resume_proof', 'checkpoint_disputed'))
        self.assertEqual(blocked['request']['state'], 'committed_undelivered')
        self.fixture('activated')
        active = self.decide(at=48)
        self.assertEqual((active['state'], active['session']['active']['generation']), ('resume_committed', 2))
        self.assertEqual(self.decide(cutoff=1)['state'], 'offer_resume')

    def test_commit_boundary_must_match_exact_digest_or_later_joint_prefix(self):
        self.append(observation('request-commit', 'committed', 34, offset=43, rev=2))
        self.assertEqual(self.decide()['state'], 'await_resume_proof')
        self.append(observation('request-commit', 'committed', 34, digest=OTHER, rev=3))
        self.assertEqual(self.decide()['state'], 'await_resume_proof')
        self.append(observation('request-commit', 'committed', 34, offset=41, digest=OTHER, rev=4))
        self.assertEqual(self.decide()['state'], 'offer_resume')

    def test_later_commit_behind_claim_watermark_does_not_inherit_its_proof(self):
        self.append(observation('request-commit', 'committed', 43, offset=41, rev=2))
        self.assertEqual(self.decide()['state'], 'await_resume_proof')
        self.fixture('activated')
        self.assertEqual(self.decide(at=48)['state'], 'continuity_disputed')

    def test_destination_delivery_requires_committed_prefix_and_current_activation(self):
        self.fixture('delivered')
        result = self.decide(at=50)
        self.assertEqual((result['state'], result['request']['excluded']['request-delivery']),
                         ('offer_resume', 'unbound_generation'))
        self.fixture('activated')
        result = self.decide(at=50)
        self.assertEqual((result['state'], result['request']['state']), ('complete', 'delivered'))
        self.assertEqual(self.journal(at=50)['state'], 'committed_undelivered')
        self.append(observation('preactivation-delivery', 'delivered', 46, cohort='green', generation=2))
        self.assertEqual(self.decide(at=50)['request']['excluded']['preactivation-delivery'], 'unbound_generation')
        self.append(observation('request-delivery', 'delivered', 49, digest=OTHER, cohort='green', generation=2, rev=2))
        self.assertEqual(self.decide(at=50)['state'], 'request_evidence_disputed')

    def test_origin_delivery_has_separate_activation_and_grace_fences(self):
        self.append(observation('old-after-grace', 'delivered', 60))
        late = self.decide(at=60)
        self.assertEqual((late['state'], late['request']['excluded']['old-after-grace']),
                         ('committed_delivery_unknown', 'source_authority_ended'))
        self.fixture('activated')
        self.append(observation('old-after-activation', 'delivered', 47))
        result = self.decide(at=48)
        self.assertEqual((result['state'], result['request']['excluded']['old-after-activation']),
                         ('resume_committed', 'source_authority_ended'))
        self.append(observation('old-on-time', 'delivered', 46))
        self.assertEqual(self.decide(at=48)['state'], 'complete')

    def test_commitment_conflict_and_foreign_generation_are_distinct(self):
        self.append(observation('foreign-rollback', 'not_committed', 38, generation=2))
        self.assertEqual(self.journal()['state'], 'committed_undelivered')
        self.assertEqual(self.journal()['excluded'], {'foreign-rollback': 'unbound_generation'})
        self.append(observation('same-gen-rollback', 'not_committed', 38))
        self.assertEqual(self.journal()['state'], 'commitment_disputed')
        self.assertEqual(self.decide()['state'], 'request_evidence_disputed')

    def test_grace_cutoff_separates_unknown_mutation_from_rollback_retry(self):
        self.assertEqual(self.decide(at=59,request='request-2',route='drain')['state'], 'keep_source')
        self.assertEqual(self.decide(at=60,request='request-2',route='drain')['state'], 'commitment_unknown')
        self.append(observation('rollback-2', 'not_committed', 59, request='request-2'))
        self.assertEqual(self.decide(at=60,request='request-2')['state'], 'retry_target')
        self.append(event('listener_event', 'green-fence', cohort='green', generation=5, at=60, state='fenced'))
        self.assertEqual(self.decide(at=60,request='request-2')['state'], 'retry_wait_target')

    def test_replay_safe_request_can_retry_at_grace_without_mutation_rollback(self):
        self.append(event('stream_request', 'request-2', 2, session='stream-1', cohort='blue', generation=1,
                          started=28, semantics='replay_safe'))
        self.assertEqual(self.decide(at=60,request='request-2')['state'], 'retry_target')

    def test_listener_reconstruction_as_of_activation_blocks_unverified_delivery(self):
        self.fixture('activated')
        self.fixture('delivered')
        self.assertEqual(self.decide(at=50)['state'], 'complete')
        self.append(event('listener_event', 'green-ready', 2, cohort='green', generation=5, at=48, state='ready'))
        self.assertEqual(self.decide(at=50)['state'], 'continuity_disputed')
        self.assertEqual(self.decide(at=50,cutoff=3)['state'], 'complete')
