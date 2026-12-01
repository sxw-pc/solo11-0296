import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .evidence import audit, encode, load, open_db, read, seal
from .service import VALIDATORS, dispatch

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'


def demo(db):
    if db.execute('SELECT 1 FROM receipts LIMIT 1').fetchone():
        raise ValueError('demo requires an empty database')

    def decide(request, at, route):
        return seal(db, ['disposition', request, 'move-1', at, route], dispatch)

    load(db, FIXTURES / 'negotiated.json', VALIDATORS)
    reports = {'resume_offer': decide('request-1', 45, 'resume'),
               'source_drain': decide('request-1', 45, 'drain'),
               'at_grace': decide('request-2', 60, 'resume')}
    load(db, FIXTURES / 'checkpoint-dispute.json', VALIDATORS)
    reports['checkpoint_disputed'] = decide('request-1', 45, 'resume')
    load(db, FIXTURES / 'activated.json', VALIDATORS)
    reports['continued'] = decide('request-1', 48, 'resume')
    load(db, FIXTURES / 'delivered.json', VALIDATORS)
    reports['delivered'] = decide('request-1', 50, 'resume')
    return reports


def parser():
    root = argparse.ArgumentParser(description='Offline ingress session and request continuity adjudication')
    root.add_argument('--db', required=True)
    commands = root.add_subparsers(dest='command', required=True)
    commands.add_parser('ingest').add_argument('file')
    commands.add_parser('demo')
    commands.add_parser('audit')
    inputs = {'session': ('session',), 'placement': ('app', 'region', 'protocol'),
              'handover': ('handover',), 'request': ('request',), 'disposition': ('request', 'handover'),
              'capacity': ('cohort',)}
    for op, names in inputs.items():
        cmd = commands.add_parser(op)
        cmd.set_defaults(inputs=names)
        for name in names:
            cmd.add_argument(name)
        cmd.add_argument('at', type=int)
        if op == 'disposition':
            cmd.add_argument('--route', choices=('resume', 'drain'), default='resume')
        mode = cmd.add_mutually_exclusive_group()
        mode.add_argument('--cutoff', type=int)
        mode.add_argument('--seal', action='store_true')
    return root


def main():
    args = parser().parse_args()
    try:
        with closing(open_db(args.db, VALIDATORS)) as db:
            if args.command == 'ingest':
                result = load(db, args.file, VALIDATORS)
            elif args.command == 'demo':
                result = demo(db)
            elif args.command == 'audit':
                result = audit(db, VALIDATORS, dispatch)
            else:
                query = [args.command, *(getattr(args, name) for name in args.inputs), args.at]
                if args.command == 'disposition':
                    query.append(args.route)
                result = seal(db, query, dispatch) if args.seal else read(db, query, dispatch, args.cutoff)
            print(encode(result))
        return 0
    except (ValueError, OSError, sqlite3.Error) as err:
        print(encode({'error': str(err)}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
