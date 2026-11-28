"""Exercise synthetic ingress backup and reconciliation operations."""
import argparse
import json
from pathlib import Path
from .reconcile import reconcile
from .restore import restore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = {'restore': restore, 'reconcile': reconcile}
    parser.add_argument('operation', choices=commands)
    parser.add_argument('file', type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.file.read_text(encoding='utf-8'))
        result = commands[args.operation](data)
    except (KeyError, TypeError, ValueError) as error:
        parser.exit(2, f'{error}\n')
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
