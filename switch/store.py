"""SQLite schema and read/coverage helpers for the switch protocol."""
import json

from switch.policy import resolve_policy
from workshop import WorkshopError, identifier


def init_switch_tables(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS workshop_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    ''')
    # One switch-enabled single-mic trial per main-issued take_id.  The same
    # id is used as the correlation key on the independent monitor database,
    # where the row is created from the relayed ``open`` original.
    db.execute('''
        CREATE TABLE IF NOT EXISTS switch_takes (
            take_id INTEGER PRIMARY KEY,
            open_request_id TEXT NOT NULL UNIQUE,
            station_id INTEGER NOT NULL,
            shift TEXT NOT NULL,
            position TEXT NOT NULL,
            program_id INTEGER NOT NULL,
            program_material TEXT NOT NULL,
            effective_offset INTEGER NOT NULL,
            start INTEGER NOT NULL,
            stop INTEGER NOT NULL CHECK (stop > start),
            policy TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'open',
            meta TEXT NOT NULL DEFAULT '{}'
        )
    ''')
    # At most one switch intent per take.  request_id is the main-registered
    # switch request number and is the idempotency key for POST /monitor-switches.
    db.execute('''
        CREATE TABLE IF NOT EXISTS switch_requests (
            request_id TEXT PRIMARY KEY,
            take_id INTEGER NOT NULL REFERENCES switch_takes(take_id),
            program_id INTEGER NOT NULL,
            program_material TEXT NOT NULL,
            effective_offset INTEGER NOT NULL,
            earliest INTEGER NOT NULL,
            policy TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'refused')),
            cut INTEGER,
            hold INTEGER,
            document TEXT NOT NULL,
            outbound_document TEXT
        )
    ''')
    # Actual send receipts known to this database (originals kept verbatim).
    db.execute('''
        CREATE TABLE IF NOT EXISTS switch_sends (
            take_id INTEGER NOT NULL REFERENCES switch_takes(take_id),
            send_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            program_id INTEGER NOT NULL,
            start INTEGER NOT NULL,
            stop INTEGER NOT NULL CHECK (stop > start),
            samples TEXT NOT NULL,
            effective_offset INTEGER,
            PRIMARY KEY (take_id, send_id),
            UNIQUE (take_id, sequence)
        )
    ''')
    db.execute('CREATE INDEX IF NOT EXISTS switch_sends_range ON switch_sends (take_id, start, stop)')
    # Meter header positions, each bound to the send id declared by its block.
    db.execute('''
        CREATE TABLE IF NOT EXISTS switch_meter (
            take_id INTEGER NOT NULL REFERENCES switch_takes(take_id),
            position INTEGER NOT NULL,
            value INTEGER NOT NULL CHECK (value BETWEEN -10 AND 10),
            send_id TEXT NOT NULL,
            PRIMARY KEY (take_id, position)
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS switch_decisions (
            request_id TEXT PRIMARY KEY,
            take_id INTEGER NOT NULL REFERENCES switch_takes(take_id),
            approve INTEGER NOT NULL CHECK (approve IN (0, 1)),
            switch_request_id TEXT NOT NULL,
            cut INTEGER NOT NULL,
            response TEXT NOT NULL
        )
    ''')


def get_switch_take(db, take_id):
    identifier(take_id, 'take_id')
    row = db.execute('SELECT * FROM switch_takes WHERE take_id = ?', (take_id,)).fetchone()
    if row is None:
        raise WorkshopError('switch_take_not_found', 'Switch take not found', 404)
    return row


def find_switch_take(db, take_id):
    identifier(take_id, 'take_id')
    return db.execute('SELECT * FROM switch_takes WHERE take_id = ?', (take_id,)).fetchone()


def get_switch_request(db, request_id):
    row = db.execute('SELECT * FROM switch_requests WHERE request_id = ?', (request_id,)).fetchone()
    if row is None:
        raise WorkshopError('switch_request_not_found', 'Monitor switch request not found', 404)
    return row


def find_take_switch(db, take_id):
    """The unique switch intent of a take (at most one switch per trial)."""
    return db.execute(
        'SELECT * FROM switch_requests WHERE take_id = ? ORDER BY rowid LIMIT 1',
        (take_id,),
    ).fetchone()


def list_sends(db, take_id):
    return db.execute(
        'SELECT * FROM switch_sends WHERE take_id = ? ORDER BY sequence, rowid',
        (take_id,),
    ).fetchall()


def send_covers(send_row, position):
    return send_row['start'] <= position < send_row['stop']


def coordinate_owners(db, take_id):
    """Map coordinate -> send_id for every coordinate covered by known sends.

    Returns (owners, overlaps) where overlaps lists coordinates covered by two
    distinct send ids (the same coordinate may only be actually sent once).
    """
    owners = {}
    overlaps = []
    for send in list_sends(db, take_id):
        for position in range(send['start'], send['stop']):
            previous = owners.get(position)
            if previous is None:
                owners[position] = send['send_id']
            elif previous != send['send_id'] and position not in overlaps:
                overlaps.append(position)
    return owners, overlaps


def switch_coverage(db, take_id):
    take = get_switch_take(db, take_id)
    positions = list(range(take['start'], take['stop']))
    meter_rows = {
        row['position']: row
        for row in db.execute(
            'SELECT position, value, send_id FROM switch_meter WHERE take_id = ?', (take_id,)
        )
    }
    owners, overlaps = coordinate_owners(db, take_id)
    missing_meter = [p for p in positions if p not in meter_rows]
    missing_sends = []
    for position in positions:
        meter = meter_rows.get(position)
        if meter is None:
            continue
        if owners.get(position) != meter['send_id']:
            missing_sends.append({'position': position, 'send_id': meter['send_id']})
    covered = set(owners)
    missing_send_positions = [p for p in positions if p not in covered]
    return {
        'take_id': take['take_id'],
        'start': take['start'],
        'stop': take['stop'],
        'kind': 'switch',
        'count': len(meter_rows),
        'missing': missing_meter,
        'missing_meter': missing_meter,
        'missing_sends': missing_sends,
        'missing_send_positions': missing_send_positions,
        'send_overlaps': overlaps,
    }


def uncovered_positions(db, take_id):
    take = get_switch_take(db, take_id)
    owners, _ = coordinate_owners(db, take_id)
    return [p for p in range(take['start'], take['stop']) if p not in owners]


def policy_for(db, take_row=None, document_policy=None):
    if document_policy in ('station', 'main'):
        return document_policy
    if take_row is not None and take_row['policy'] in ('station', 'main'):
        return take_row['policy']
    return resolve_policy(db)


def query_payload(db, request_id):
    """Build the GET /monitor-switches (and POST registration) response body."""
    row = get_switch_request(db, request_id)
    take = get_switch_take(db, row['take_id'])
    coverage = switch_coverage(db, take['take_id'])
    sends = [dict(_receipt_from_row(s)) for s in list_sends(db, take['take_id'])]
    documents = []
    if row['document']:
        documents.append(json.loads(row['document']))
    return {
        'request_id': row['request_id'],
        'take_id': take['take_id'],
        'policy': row['policy'],
        'status': row['status'],
        'cut': row['cut'],
        'missing': coverage['missing_send_positions'],
        'sends': sends,
        'documents': documents,
    }


def _receipt_from_row(row):
    return {
        'take_id': row['take_id'],
        'send_id': row['send_id'],
        'program_id': row['program_id'],
        'start': row['start'],
        'stop': row['stop'],
        'samples': list(json.loads(row['samples'])),
        'sequence': row['sequence'],
    }
