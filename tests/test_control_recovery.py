import unittest

from control_recovery.reconcile import reconcile
from control_recovery.restore import restore


class ControlRecoveryTests(unittest.TestCase):
    def test_revision_chain_rebuilds_namespace(self):
        sample = {'snapshot': {'revision': 4, 'items': {'feed': {'type': 'route', 'pool': 'store'}}},
                  'changes': [{'revision': 5, 'key': 'store', 'item': {'type': 'pool', 'members': ['east']}}],
                  'restore_revision': 5}
        self.assertEqual(restore(sample)['routes'], {'feed': ['east']})
        sample['restore_revision'] = 4
        self.assertEqual(restore(sample)['broken'], {'feed': 'store'})
        sample['restore_revision'] = 6
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            restore(sample)

    def test_reconciliation_distinguishes_new_instance_from_drift(self):
        desired = {'name': 'feed', 'uid': 'u1', 'fields': {'port': 8001}}
        actual = {'name': 'feed', 'uid': 'u1', 'fields': {'port': 8002}}
        document = {'desired': [desired], 'actual': [actual]}
        self.assertEqual(reconcile(document)['operations'][0]['action'], 'replace_fields')
        actual['uid'] = 'u2'
        self.assertEqual(reconcile(document)['operations'][0]['action'], 'foreign_instance')
