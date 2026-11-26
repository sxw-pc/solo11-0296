from .fields import number, one_of, shape, text
from .sessions import fingerprint, matches


def request(body):
    shape(body, session=text, cohort=text, generation=number(1), started=number(),
          semantics=one_of('mutation', 'replay_safe'))


def observation(body):
    shape(body, request=text, cohort=text, generation=number(1), at=number(), offset=number(),
          digest=fingerprint, state=one_of('committed', 'delivered', 'not_committed'))


def examine(view, key, at, source_before=None, transfer=None):
    task = view.get('stream_request', key)
    if not task or task['started'] > at:
        return {'state': 'request_missing'}
    own = []
    onward = []
    excluded = {}
    for r in view.entries('request_observation', request=key):
        if r['at'] > at:
            continue
        if r['at'] < task['started']:
            excluded[r['id']] = 'before_request'
        elif (r['cohort'], r['generation']) == (task['cohort'], task['generation']):
            if source_before is not None and r['at'] >= source_before:
                excluded[r['id']] = 'source_authority_ended'
            else:
                own.append(r)
        elif (transfer and r['state'] == 'delivered' and r['at'] >= transfer['activated_at']
              and (r['cohort'], r['generation']) == (transfer['target'], transfer['to_generation'])):
            onward.append(r)
        else:
            excluded[r['id']] = 'unbound_generation'
    base = {'request': key, 'session': task['session'], 'cohort': task['cohort'], 'generation': task['generation'],
            'started': task['started'], 'semantics': task['semantics'], 'excluded': excluded,
            'evidence': {r['id']: r['rev'] for r in own + onward}}
    commits = [r for r in own if r['state'] == 'committed']
    rollbacks = [r for r in own if r['state'] == 'not_committed']
    deliveries = [r for r in own + onward if r['state'] == 'delivered']
    if len({(r['offset'], r['digest']) for r in commits}) > 1 or (commits and rollbacks):
        return {**base, 'state': 'commitment_disputed'}
    if not commits:
        if deliveries:
            return {**base, 'state': 'delivery_disputed'}
        return {**base, 'state': 'not_committed' if rollbacks else 'unobserved'}
    first = min(commits, key=lambda r: r['at'])
    commit = {'offset': first['offset'], 'digest': first['digest'], 'at': first['at']}
    if any(r['at'] < first['at'] or not matches(r, first) for r in deliveries):
        return {**base, 'state': 'delivery_disputed', 'commit': commit}
    state = 'delivered' if deliveries else 'committed_undelivered'
    return {**base, 'state': state, 'commit': commit}
