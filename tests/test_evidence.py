from ingress_drain.evidence import audit, seal
from ingress_drain.service import VALIDATORS, dispatch
from support import Baseline, OTHER, attest


class EvidenceTests(Baseline):
    def test_replays_raw_receipts_and_pre_and_post_dispute_decisions(self):
        query = ['disposition', 'request-1', 'move-1', 45, 'resume']
        self.assertEqual(seal(self.db, query, dispatch)['result']['state'], 'offer_resume')
        self.fixture('checkpoint-dispute')
        self.assertEqual(seal(self.db, query, dispatch)['result']['state'], 'await_resume_proof')
        self.assertEqual(audit(self.db, VALIDATORS, dispatch), {'verified': True, 'receipts': 2, 'decisions': 2})
        self.db.execute("UPDATE decisions SET result='{}' WHERE seq=2")
        with self.assertRaisesRegex(ValueError, 'decision replay mismatch'):
            audit(self.db, VALIDATORS, dispatch)

    def test_original_bytes_idempotent_and_revision_conflict_rolls_back_batch(self):
        self.assertTrue(self.fixture('negotiated')['duplicate'])
        new = attest('extra-checkpoint', 'client', 45, offset=70)
        conflicting = attest('app-42', 'application', 37, digest=OTHER)
        with self.assertRaisesRegex(ValueError, 'revision collision'):
            self.append(new, conflicting)
        self.assertEqual(self.decide()['state'], 'offer_resume')
        self.assertEqual(audit(self.db, VALIDATORS, dispatch)['receipts'], 1)

    def test_detects_original_byte_tampering_before_using_projection(self):
        self.db.execute("UPDATE receipts SET raw=CAST('[]' AS BLOB)")
        with self.assertRaisesRegex(ValueError, 'receipt hash mismatch'):
            audit(self.db, VALIDATORS, dispatch)
