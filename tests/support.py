import hashlib
import json
from pathlib import Path
import unittest

from ingress_drain.evidence import ingest, load, open_db, read
from ingress_drain.service import VALIDATORS, dispatch

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'
DIGEST = hashlib.sha256(b'feed/stream-1/42').hexdigest()
OTHER = hashlib.sha256(b'other').hexdigest()


def event(kind, key, rev=1, **body):
    return {'kind': kind, 'id': key, 'rev': rev, 'body': body or None}


def attest(key, side, at, offset=42, digest=DIGEST, cohort='blue', generation=1, rev=1):
    return event('checkpoint_attestation', key, rev, session='stream-1', side=side, at=at,
                 offset=offset, digest=digest, cohort=cohort, generation=generation)


def observation(key, state, at, request='request-1', offset=42, digest=DIGEST, cohort='blue', generation=1, rev=1):
    return event('request_observation', key, rev, request=request, state=state, at=at,
                 offset=offset, digest=digest, cohort=cohort, generation=generation)


def claim(key, at, source='blue', target='green', generation=1, offset=42, digest=DIGEST):
    return event('resume_claim', key, session='stream-1', client='reader-7', source=source, target=target,
                 from_generation=generation, to_generation=generation+1, at=at, offset=offset, digest=digest)


def restore(key, at, state='restored', cohort='green', generation=2, claim_id='transfer-1', digest=DIGEST):
    return event('restore_receipt', key, session='stream-1', claim=claim_id, cohort=cohort,
                 generation=generation, at=at, offset=42, digest=digest, state=state)


class Baseline(unittest.TestCase):
    def setUp(self):
        self.db = open_db(':memory:', VALIDATORS)
        self.addCleanup(self.db.close)
        self.fixture('negotiated')

    def fixture(self, name):
        return load(self.db, FIXTURES / f'{name}.json', VALIDATORS)

    def append(self, *rows):
        return ingest(self.db, json.dumps(rows).encode(), VALIDATORS)

    def op(self, name, *args, at=45, cutoff=None, route='resume'):
        query = [name, *args, at]
        if name == 'disposition':
            query.append(route)
        return read(self.db, query, dispatch, cutoff)

    def decide(self, at=45, request='request-1', route='resume', cutoff=None):
        return self.op('disposition', request, 'move-1', at=at, route=route, cutoff=cutoff)
