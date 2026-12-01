import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def open_db(path, validators):
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE IF NOT EXISTS receipts (
            seq INTEGER PRIMARY KEY, hash TEXT UNIQUE NOT NULL, raw BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS decisions (
            seq INTEGER PRIMARY KEY, cutoff INTEGER NOT NULL, query TEXT NOT NULL,
            result TEXT NOT NULL, previous TEXT NOT NULL, hash TEXT NOT NULL
        );
        """)
        for kind in validators:
            db.execute(f"""CREATE TABLE IF NOT EXISTS {kind} (
                id TEXT NOT NULL, rev INTEGER NOT NULL, receipt INTEGER NOT NULL
                    REFERENCES receipts(seq), body TEXT NOT NULL, PRIMARY KEY(id, rev)
            )""")
    except BaseException:
        db.close()
        raise
    return db


def atomic(db, operation):
    db.execute("BEGIN IMMEDIATE")
    try:
        result = operation()
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def ingest(db, raw, validators):
    events = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=unique_pairs)
    if not isinstance(events, list) or not events:
        raise ValueError("receipt must contain a nonempty event array")
    checksum = digest(raw)

    def apply():
        prior = db.execute("SELECT seq FROM receipts WHERE hash = ?", (checksum,)).fetchone()
        if prior:
            return {"receipt": prior['seq'], "added": 0, "duplicate": True}
        seq = db.execute("INSERT INTO receipts(hash, raw) VALUES (?, ?)", (checksum, raw)).lastrowid
        seen = set()
        added = 0
        for event in events:
            if not isinstance(event, dict) or set(event) != {'kind', 'id', 'rev', 'body'}:
                raise ValueError("event must contain kind, id, rev, body")
            kind, key, rev, body = (event[k] for k in ('kind', 'id', 'rev', 'body'))
            if not isinstance(kind, str) or kind not in validators:
                raise ValueError("unknown entity kind")
            if not isinstance(key, str) or not key.strip() or type(rev) != int or rev < 1:
                raise ValueError("invalid identity or revision")
            if (kind, key, rev) in seen:
                raise ValueError(f"repeated revision in receipt: {kind}/{key}/{rev}")
            seen.add((kind, key, rev))
            if body is not None:
                validators[kind](body)
            value = encode(body)
            old = db.execute(f"SELECT body FROM {kind} WHERE id = ? AND rev = ?", (key, rev)).fetchone()
            if old:
                if value != old['body']:
                    raise ValueError(f"revision collision: {kind}/{key}/{rev}")
                continue
            db.execute(f"INSERT INTO {kind} VALUES (?, ?, ?, ?)", (key, rev, seq, value))
            added += 1
        return {"receipt": seq, "added": added, "duplicate": False}

    return atomic(db, apply)


class View:
    def __init__(self, db, cutoff=None):
        self.db = db
        latest = db.execute("SELECT COALESCE(MAX(seq), 0) FROM receipts").fetchone()[0]
        self.cutoff = latest if cutoff is None else cutoff
        if self.cutoff < 0 or self.cutoff > latest:
            raise ValueError("invalid receipt cutoff")

    def entries(self, kind, **filters):
        rows = self.db.execute(f"""
            SELECT id, rev, body FROM (
                SELECT id, rev, body, ROW_NUMBER() OVER (PARTITION BY id ORDER BY rev DESC) AS rank
                FROM {kind} WHERE receipt <= ?
            ) WHERE rank = 1 ORDER BY id
        """, (self.cutoff,))
        for row in rows:
            body = json.loads(row['body'])
            if body is not None and all(body.get(k) == v for k, v in filters.items()):
                yield {**body, 'id': row['id'], 'rev': row['rev']}

    def get(self, kind, key):
        return next((row for row in self.entries(kind) if row['id'] == key), None)

    def receipt(self, kind, key, rev):
        row = self.db.execute(
            f"SELECT receipt FROM {kind} WHERE id = ? AND rev = ? AND receipt <= ?",
            (key, rev, self.cutoff)).fetchone()
        return row['receipt'] if row else self.cutoff


def read(db, query, dispatch, cutoff=None):
    db.execute("BEGIN")
    try:
        return dispatch(View(db, cutoff), query)
    finally:
        db.rollback()


def seal(db, query, dispatch):
    def apply():
        view = View(db)
        body = dispatch(view, query)
        last = db.execute("SELECT seq, hash FROM decisions ORDER BY seq DESC LIMIT 1").fetchone()
        seq, previous = (last['seq'] + 1, last['hash']) if last else (1, '')
        checksum = digest(encode([seq, view.cutoff, query, body, previous]).encode())
        db.execute("INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?)",
                   (seq, view.cutoff, encode(query), encode(body), previous, checksum))
        return {"decision": seq, "cutoff": view.cutoff, "result": body}

    return atomic(db, apply)


def audit(db, validators, dispatch):
    db.execute("BEGIN")
    try:
        return replay(db, validators, dispatch)
    finally:
        db.rollback()


def replay(db, validators, dispatch):
    with closing(open_db(':memory:', validators)) as copy:
        receipts = list(db.execute("SELECT seq, hash, raw FROM receipts ORDER BY seq"))
        for record in receipts:
            if digest(record['raw']) != record['hash']:
                raise ValueError(f"receipt hash mismatch: {record['seq']}")
            if ingest(copy, record['raw'], validators)['receipt'] != record['seq']:
                raise ValueError("receipt sequence mismatch")
        for kind in validators:
            sql = f"SELECT * FROM {kind} ORDER BY id, rev"
            if list(db.execute(sql)) != list(copy.execute(sql)):
                raise ValueError(f"projection mismatch: {kind}")
        previous = ''
        decisions = list(db.execute("SELECT * FROM decisions ORDER BY seq"))
        last_cutoff = 0
        for seq, row in enumerate(decisions, 1):
            query = json.loads(row['query'])
            body = dispatch(View(copy, row['cutoff']), query)
            checksum = digest(encode([seq, row['cutoff'], query, body, previous]).encode())
            if (row['seq'] != seq or row['cutoff'] < last_cutoff or row['previous'] != previous
                    or row['hash'] != checksum or row['result'] != encode(body)):
                raise ValueError(f"decision replay mismatch: {seq}")
            previous, last_cutoff = checksum, row['cutoff']
        return {"verified": True, "receipts": len(receipts), "decisions": len(decisions)}


def load(db, path, validators):
    return ingest(db, Path(path).read_bytes(), validators)
