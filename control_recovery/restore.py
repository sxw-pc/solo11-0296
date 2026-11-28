"""Rebuild an ingress namespace and report safe endpoint-pool references."""
from .snapshots import state_at


def restore(document):
    items = state_at(document, document['restore_revision'])
    routes = {}
    broken = {}
    for key, item in sorted(items.items()):
        if item['type'] != 'route':
            continue
        pool = items.get(item['pool'])
        if pool and pool['type'] == 'pool' and pool['members']:
            routes[key] = pool['members']
        else:
            broken[key] = item['pool']
    return {'items': items, 'routes': routes, 'broken': broken}
