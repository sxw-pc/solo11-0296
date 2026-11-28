"""Index the currently observed instances of managed ingress resources."""


def catalog(rows):
    result = {}
    for row in rows:
        key = row['name']
        if key in result:
            raise ValueError('duplicate resource name')
        if not row['uid'] or not isinstance(row['fields'], dict):
            raise ValueError('invalid resource')
        result[key] = row
    return result
