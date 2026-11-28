"""Plan reconciliation of owned resources against desired fields."""
from .inventory import catalog


def reconcile(document):
    actual = catalog(document['actual'])
    desired = catalog(document['desired'])
    operations = []
    for name, item in sorted(desired.items()):
        current = actual.get(name)
        if current is None:
            operations.append({'name': name, 'action': 'create', 'fields': item['fields']})
        elif current['uid'] != item['uid']:
            operations.append({'name': name, 'action': 'foreign_instance', 'uid': current['uid']})
        elif current['fields'] != item['fields']:
            operations.append({'name': name, 'action': 'replace_fields', 'uid': current['uid'], 'fields': item['fields']})
    return {'operations': operations}
