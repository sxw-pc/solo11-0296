from support import Baseline, event


class PlacementTests(Baseline):
    def place(self, at=45, protocol='event-v1'):
        return self.op('placement', 'feed', 'north', protocol, at=at)

    def test_target_readiness_staged_until_source_fence(self):
        original = self.place(at=39)
        self.assertEqual((original['cohort'], original['excluded']['green']), ('blue', 'target_gated'))
        at_cutover = self.place(at=40)
        self.assertEqual((at_cutover['cohort'], at_cutover['excluded']['blue']), ('green', 'fenced'))
        handover = self.op('handover', 'move-1', at=40)
        self.assertTrue(handover['source_available'])
        self.assertTrue(handover['target_available'])
        self.assertEqual(self.place(protocol='other-v2')['state'], 'no_listener')

    def test_fence_retraction_reverses_new_admission_and_resume_offer(self):
        self.assertEqual(self.decide()['state'], 'offer_resume')
        self.append(event('listener_event', 'blue-fence', 2))
        self.assertEqual(self.place()['cohort'], 'blue')
        self.assertEqual(self.op('handover', 'move-1')['state'], 'handover_wait')
        self.assertEqual(self.decide()['state'], 'await_resume_proof')
        self.assertEqual(self.decide(route='drain')['state'], 'keep_source')
        self.assertEqual(self.place(at=60)['state'], 'no_listener')

    def test_old_listener_generation_and_regressive_ready_do_not_unfence(self):
        self.append(event('listener_event', 'wrong-gen', cohort='blue', generation=3, at=43, state='ready'))
        self.assertEqual(self.place()['cohort'], 'green')
        self.append(event('listener_event', 'regressive', cohort='blue', generation=4, at=43, state='ready'))
        self.assertEqual(self.place()['excluded']['blue'], 'listener_disputed')
        self.assertEqual(self.decide()['state'], 'await_resume_proof')

    def test_equally_preferred_ready_cohorts_report_dispute(self):
        self.append(event('listener_cohort', 'orange', app='feed', region='north', listener='orange-in',
                          generation=5, protocols=['event-v1'], priority=1, start=35, end=110),
                    event('listener_event', 'orange-ready', cohort='orange', generation=5, at=39, state='ready'))
        self.assertEqual(self.place()['candidates'], ['green', 'orange'])

    def test_two_grace_plans_cannot_both_own_source_generation(self):
        self.append(event('handover_plan', 'competing', app='feed', region='north', source='blue', source_generation=4,
                          target='orange', target_generation=6, start=44, deadline=70, routes=['resume']))
        result = self.op('handover', 'move-1')
        self.assertEqual((result['state'], result['other_plans']), ('handover_disputed', ['competing']))
        self.assertEqual(self.decide()['state'], 'handover_unresolved')
