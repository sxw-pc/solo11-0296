"""Read one local control-plane snapshot and its ordered namespace revisions."""


def state_at(document, target):
    snapshot = document['snapshot']
    if target < snapshot['revision']:
        raise ValueError('target precedes snapshot')
    last = snapshot['revision']
    state = dict(snapshot['items'])
    for change in document['changes']:
        revision = change['revision']
        if revision > target:
            break
        if revision != last + 1:
            raise ValueError('delta chain has a gap')
        last = revision
        if change['item'] is None:
            state.pop(change['key'], None)
        else:
            state[change['key']] = change['item']
    if last != target:
        raise ValueError('target revision unavailable')
    return state
