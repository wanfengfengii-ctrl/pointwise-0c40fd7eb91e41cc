"""Endpoint business functions for the monitor-switch protocol.

Every function receives an open SQLite connection inside the HTTP write
transaction and mirrors the signatures declared in TAKE_MONITOR.md.
"""
import json
import sqlite3

from monitor.station import get_station, open_station
from program.alignment import Excerpt, align_excerpt, validate_range
from program.publish import get_frozen_program
from monitor.settings import apply_settings, get_plan
from switch import docs
from switch.docs import (
    KIND_CUT, KIND_DECISION, KIND_HOLD, KIND_INTENT, KIND_OPEN, KIND_SEND,
    envelope, send_document,
)
from switch.policy import POLICY_MAIN, POLICY_STATION, resolve_policy
from switch.store import (
    find_switch_take, find_take_switch, get_switch_request, get_switch_take,
    list_sends, query_payload, switch_coverage, uncovered_positions,
)
from take.meter import validate_meter_samples
from workshop import WorkshopError, coordinate, identifier, integer, integer_samples, text


# ---------------------------------------------------------------------------
# POST /switch-takes  (main desk opens one single-mic switch-enabled trial)
# ---------------------------------------------------------------------------

def _program_material(program):
    return {
        'program_id': program.id,
        'start': program.start,
        'stop': program.stop,
        'samples': list(program.samples),
    }


def _open_document(row):
    material = json.loads(row['program_material'])
    return envelope(
        KIND_OPEN, row['take_id'],
        open_request_id=row['open_request_id'],
        policy=row['policy'],
        station={'station_id': row['station_id'], 'shift': row['shift'], 'position': row['position']},
        start=row['start'], stop=row['stop'],
        effective_offset=row['effective_offset'],
        program=material,
    )


def open_switch_take(db, request_id, station_id, program_id, start, stop, effective_offset):
    text(request_id, 'request_id')
    station_pk = identifier(station_id, 'station_id')
    program_pk = identifier(program_id, 'program_id')
    coordinate(start, 'start')
    coordinate(stop, 'stop')
    integer(effective_offset, 'effective_offset')

    # References must exist on the main desk database.
    station = get_station(db, station_pk)
    program = get_frozen_program(db, program_pk)
    validate_range(start, stop, program.start, program.stop)
    if start >= stop:
        raise WorkshopError('invalid_range', 'The trial interval must be nonempty', 422,
                            start=start, stop=stop)

    existing = db.execute(
        'SELECT * FROM switch_takes WHERE open_request_id = ?', (request_id,)
    ).fetchone()
    if existing is not None:
        same = (
            existing['station_id'] == station_pk
            and existing['program_id'] == program_pk
            and existing['start'] == start
            and existing['stop'] == stop
            and existing['effective_offset'] == effective_offset
        )
        if not same:
            raise WorkshopError('request_conflict',
                                'The open request id was already used with different parameters',
                                409, request_id=request_id)
        return {'take_id': existing['take_id'], 'documents': [_open_document(existing)]}

    plan = get_plan(db, station_pk)
    cursor = db.execute(
        '''INSERT INTO monitor_runs (station_id, program_id, start, stop, planned_offset)
           VALUES (?, ?, ?, ?, ?)''',
        (station_pk, program_pk, start, stop, json.dumps(plan.offset)),
    )
    run_id = cursor.lastrowid
    excerpt = align_excerpt(
        Excerpt(program.start, program.stop, program.samples), start, stop
    )
    actual = apply_settings(excerpt, effective_offset)
    db.execute(
        'INSERT INTO readbacks (run_id, start, stop, samples) VALUES (?, ?, ?, ?)',
        (run_id, actual.start, actual.stop, json.dumps(actual.samples)),
    )
    take_cursor = db.execute(
        "INSERT INTO takes (run_id, start, stop, state) VALUES (?, ?, ?, 'open')",
        (run_id, start, stop),
    )
    take_id = take_cursor.lastrowid
    policy = resolve_policy(db)
    db.execute(
        '''INSERT INTO switch_takes
           (take_id, open_request_id, station_id, shift, position, program_id,
            program_material, effective_offset, start, stop, policy, state, meta)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', '{}')''',
        (take_id, request_id, station_pk, station.shift, station.position, program_pk,
         json.dumps(_program_material(program)), effective_offset, start, stop, policy),
    )
    row = get_switch_take(db, take_id)
    return {'take_id': take_id, 'documents': [_open_document(row)]}


# ---------------------------------------------------------------------------
# POST /monitor-switches and GET /monitor-switches
# ---------------------------------------------------------------------------

def register_switch(db, request_id, take_id, program_id, effective_offset, earliest):
    text(request_id, 'request_id')
    tid = identifier(take_id, 'take_id')
    replacement_pk = identifier(program_id, 'program_id')
    integer(effective_offset, 'effective_offset')
    coordinate(earliest, 'earliest')

    take = get_switch_take(db, tid)
    program = get_frozen_program(db, replacement_pk)
    if not (take['start'] <= earliest < take['stop']):
        raise WorkshopError('invalid_range',
                            'earliest must be a coordinate inside the trial interval', 422,
                            earliest=earliest, start=take['start'], stop=take['stop'])

    existing = db.execute(
        'SELECT * FROM switch_requests WHERE request_id = ?', (request_id,)
    ).fetchone()
    if existing is not None:
        same = (
            existing['take_id'] == tid
            and existing['program_id'] == replacement_pk
            and existing['effective_offset'] == effective_offset
            and existing['earliest'] == earliest
        )
        if not same:
            raise WorkshopError('request_conflict',
                                'The switch request id was already used with different parameters',
                                409, request_id=request_id)
        return query_payload(db, request_id)

    other = find_take_switch(db, tid)
    if other is not None:
        raise WorkshopError('switch_exists', 'This trial already has a switch intent', 409,
                            request_id=other['request_id'])

    policy = resolve_policy(db)
    intent = envelope(
        KIND_INTENT, tid,
        request_id=request_id,
        program=_program_material(program),
        effective_offset=effective_offset,
        earliest=earliest,
        policy=policy,
    )
    db.execute(
        '''INSERT INTO switch_requests
           (request_id, take_id, program_id, program_material, effective_offset,
            earliest, policy, status, cut, hold, document, outbound_document)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, ?, NULL)''',
        (request_id, tid, replacement_pk, json.dumps(_program_material(program)),
         effective_offset, earliest, policy, docs.dumps(intent)),
    )
    return query_payload(db, request_id)


def query_switch(db, request_id):
    text(request_id, 'request_id')
    return query_payload(db, request_id)


# ---------------------------------------------------------------------------
# POST /monitor-decisions  (main policy only in the field, but always served)
# ---------------------------------------------------------------------------

def decide_switch(db, request_id, take_id, approve):
    text(request_id, 'request_id')
    tid = identifier(take_id, 'take_id')
    if type(approve) is not bool:
        raise WorkshopError('invalid_value', 'approve must be a boolean', 400)

    stored = db.execute(
        'SELECT * FROM switch_decisions WHERE request_id = ?', (request_id,)
    ).fetchone()
    if stored is not None:
        if stored['take_id'] != tid or bool(stored['approve']) != approve:
            raise WorkshopError('request_conflict',
                                 'The decision request id was reused with different parameters',
                                 409, request_id=request_id)
        return json.loads(stored['response'])

    get_switch_take(db, tid)
    switch = find_take_switch(db, tid)
    if switch is None:
        raise WorkshopError('switch_not_registered',
                            'No switch intent is registered for this take yet', 409)

    # The held-point basis is reported by the monitor desk via an exchange
    # original.  Until it arrives the decision can be retried with same params.
    if switch['status'] == 'pending' and switch['hold'] is None and switch['policy'] == POLICY_MAIN:
        raise WorkshopError(
            'switch_pending',
            'The monitor desk has not reported the held next unsent point yet',
            202, reason='hold_not_received', take_id=tid, request_id=switch['request_id'],
        )
    if switch['status'] != 'pending':
        raise WorkshopError('switch_decided', 'The switch intent already reached a conclusion', 409,
                            status=switch['status'], cut=switch['cut'])

    cut = switch['hold'] if switch['hold'] is not None else switch['cut']
    if cut is None:
        raise WorkshopError('switch_pending', 'The confirmed cut is not available yet', 202,
                            reason='cut_not_confirmed', take_id=tid,
                            request_id=switch['request_id'])

    status = 'approved' if approve else 'refused'
    db.execute('UPDATE switch_requests SET status = ?, cut = ? WHERE request_id = ?',
                (status, cut, switch['request_id']))
    document = envelope(
        KIND_DECISION, tid,
        request_id=request_id,
        switch_request_id=switch['request_id'],
        approve=approve,
        cut=cut,
        policy=switch['policy'],
    )
    response = {
        'request_id': request_id,
        'take_id': tid,
        'approve': approve,
        'status': status,
        'cut': cut,
        'switch_request_id': switch['request_id'],
        'documents': [document],
    }
    db.execute(
        '''INSERT INTO switch_decisions
           (request_id, take_id, approve, switch_request_id, cut, response)
           VALUES (?, ?, ?, ?, ?, ?)''',
        (request_id, tid, 1 if approve else 0, switch['request_id'], cut,
         json.dumps(response)),
    )
    return response


# ---------------------------------------------------------------------------
# POST /monitor-sends  (monitor desk actually sends one contiguous segment)
# ---------------------------------------------------------------------------

def _select_bed(db, take, start, stop):
    """Return (material, effective_offset, program_id) for a new send.

    Raises 202 when the segment reaches a point still awaiting a main decision
    and 409 when it crosses an already confirmed switch cut.
    """
    opening = json.loads(take['program_material'])
    switch = find_take_switch(db, take['take_id'])
    if switch is None:
        return opening, take['effective_offset'], opening['program_id']

    if switch['status'] == 'pending':
        hold = switch['hold']
        if hold is not None and stop > hold:
            pending_positions = [p for p in range(max(start, hold), stop)]
            raise WorkshopError(
                'switch_pending',
                'The held interval is waiting for the main desk decision',
                202, request_id=switch['request_id'], hold=hold,
                pending_positions=pending_positions,
            )
        return opening, take['effective_offset'], opening['program_id']

    if switch['status'] == 'approved' and switch['cut'] is not None:
        cut = switch['cut']
        if start < cut < stop:
            raise WorkshopError(
                'cut_crossed',
                'A send segment crosses the confirmed switch point; send the two sides separately',
                409, cut=cut, start=start, stop=stop,
            )
        if start >= cut:
            replacement = json.loads(switch['program_material'])
            return replacement, switch['effective_offset'], switch['program_id']
        return opening, take['effective_offset'], opening['program_id']

    # Refused: the original bed continues from the held point, so there is no
    # program boundary to enforce.  Already sent coordinates stay fixed.
    return opening, take['effective_offset'], opening['program_id']


def send_monitor_segment(db, take_id, send_id, start, stop):
    tid = identifier(take_id, 'take_id')
    text(send_id, 'send_id')
    coordinate(start, 'start')
    coordinate(stop, 'stop')
    take = get_switch_take(db, tid)
    validate_range(start, stop, take['start'], take['stop'])

    existing = db.execute(
        'SELECT * FROM switch_sends WHERE take_id = ? AND send_id = ?', (tid, send_id)
    ).fetchone()
    if existing is not None:
        if existing['start'] != start or existing['stop'] != stop:
            raise WorkshopError('send_conflict',
                                'The send id was already used for a different segment',
                                409, send_id=send_id)
        receipt = docs.receipt_dict(existing)
        return {'receipt': receipt, 'documents': [send_document(receipt)]}

    for old in list_sends(db, tid):
        if start < old['stop'] and old['start'] < stop:
            raise WorkshopError(
                'send_overlap', 'The segment overlaps an already actually sent coordinate',
                409, send_id=send_id, conflicting_send_id=old['send_id'],
                position=max(start, old['start']),
            )

    material, offset, program_id = _select_bed(db, take, start, stop)
    excerpt = align_excerpt(
        Excerpt(material['start'], material['stop'], tuple(material['samples'])),
        start, stop,
    )
    actual = apply_settings(excerpt, offset)
    samples = list(actual.samples)

    sequence_row = db.execute(
        'SELECT COALESCE(MAX(sequence), 0) + 1 AS next_sequence FROM switch_sends WHERE take_id = ?',
        (tid,),
    ).fetchone()
    sequence = sequence_row['next_sequence']
    try:
        db.execute(
            '''INSERT INTO switch_sends
               (take_id, send_id, sequence, program_id, start, stop, samples, effective_offset)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            (tid, send_id, sequence, program_id, start, stop, json.dumps(samples), offset),
        )
    except sqlite3.IntegrityError as exc:
        raise WorkshopError('send_sequence_conflict', 'Send sequence conflict', 409) from exc

    receipt = {
        'take_id': tid,
        'send_id': send_id,
        'program_id': program_id,
        'start': start,
        'stop': stop,
        'samples': samples,
        'sequence': sequence,
    }
    return {'receipt': receipt, 'documents': [send_document(receipt)]}


# ---------------------------------------------------------------------------
# POST /switch-meter  (main desk receives contiguous meter header blocks)
# ---------------------------------------------------------------------------

def receive_switch_meter(db, take_id, send_id, start, samples):
    tid = identifier(take_id, 'take_id')
    text(send_id, 'send_id')
    values = validate_meter_samples(samples)
    coordinate(start, 'start')
    stop = start + len(values)
    take = get_switch_take(db, tid)
    if take['state'] == 'sealed':
        raise WorkshopError('take_closed', 'The switch take is already sealed', 409, take_id=tid)
    validate_range(start, stop, take['start'], take['stop'])

    existing_rows = db.execute(
        'SELECT position, value, send_id FROM switch_meter WHERE take_id = ? AND position >= ? AND position < ?',
        (tid, start, stop),
    ).fetchall()
    existing = {row['position']: row for row in existing_rows}
    new_rows = []
    for position, value in enumerate(values, start):
        old = existing.get(position)
        if old is None:
            new_rows.append((tid, position, value, send_id))
            continue
        if old['value'] != value:
            raise WorkshopError('sample_conflict', 'Overlapping meter value differs', 409,
                                position=position)
        if old['send_id'] != send_id:
            raise WorkshopError(
                'meter_send_conflict',
                'The same meter coordinate is bound to a different send id',
                409, position=position, existing_send_id=old['send_id'], send_id=send_id,
            )
    db.executemany(
        'INSERT INTO switch_meter (take_id, position, value, send_id) VALUES (?, ?, ?, ?)',
        new_rows,
    )
    return {'take_id': tid, 'coverage': switch_coverage(db, tid)}


# ---------------------------------------------------------------------------
# POST /monitor-exchange  (relay one peer original into this database)
# ---------------------------------------------------------------------------

def _validated_material(value, label):
    if not isinstance(value, dict):
        raise WorkshopError('invalid_document', f'{label} must be an object', 400)
    program_id = identifier(value.get('program_id'), 'program_id')
    start = coordinate(value.get('start'), f'{label}.start')
    stop = coordinate(value.get('stop'), f'{label}.stop')
    samples = integer_samples(value.get('samples'), f'{label}.samples')
    if stop <= start or len(samples) != stop - start:
        raise WorkshopError('invalid_document', f'{label} span and samples disagree', 400)
    return {'program_id': program_id, 'start': start, 'stop': stop, 'samples': list(samples)}


def ingest_open(db, tid, document):
    station_info = document.get('station')
    if not isinstance(station_info, dict):
        raise WorkshopError('invalid_document', 'open document requires station binding', 400)
    shift = text(station_info.get('shift'), 'shift')
    position = text(station_info.get('position'), 'position')
    material = _validated_material(document.get('program'), 'program')
    start = coordinate(document.get('start'), 'start')
    stop = coordinate(document.get('stop'), 'stop')
    if start >= stop:
        raise WorkshopError('invalid_document', 'open document interval is empty', 400)
    offset = integer(document.get('effective_offset'), 'effective_offset')
    open_request_id = text(document.get('open_request_id'), 'open_request_id')
    policy = document.get('policy') if document.get('policy') in ('station', 'main') else resolve_policy(db)

    existing = find_switch_take(db, tid)
    if existing is not None:
        if existing['open_request_id'] != open_request_id:
            raise WorkshopError('document_take_mismatch',
                                'The open original belongs to a different trial opening', 409)
        return {'take_id': tid, 'ingested': KIND_OPEN, 'documents': []}

    local_station = open_station(db, shift, position)
    db.execute(
        '''INSERT INTO switch_takes
           (take_id, open_request_id, station_id, shift, position, program_id,
            program_material, effective_offset, start, stop, policy, state, meta)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', '{}')''',
        (tid, open_request_id, local_station.id, shift, position, material['program_id'],
         json.dumps(material), offset, start, stop, policy),
    )
    return {'take_id': tid, 'ingested': KIND_OPEN, 'documents': []}


def ingest_intent(db, take, document):
    tid = take['take_id']
    request_id = text(document.get('request_id'), 'request_id')
    material = _validated_material(document.get('program'), 'program')
    offset = integer(document.get('effective_offset'), 'effective_offset')
    earliest = coordinate(document.get('earliest'), 'earliest')
    if not (take['start'] <= earliest < take['stop']):
        raise WorkshopError('invalid_range', 'earliest is outside the trial interval', 422,
                            earliest=earliest)
    policy = document.get('policy') if document.get('policy') in ('station', 'main') else take['policy']

    existing = db.execute(
        'SELECT * FROM switch_requests WHERE request_id = ?', (request_id,)
    ).fetchone()
    if existing is not None:
        outbound = [json.loads(existing['outbound_document'])] if existing['outbound_document'] else []
        return {'take_id': tid, 'ingested': KIND_INTENT, 'request_id': request_id,
                'status': existing['status'], 'cut': existing['cut'], 'hold': existing['hold'],
                'documents': outbound}

    other = find_take_switch(db, tid)
    if other is not None:
        raise WorkshopError('switch_exists', 'This trial already has a switch intent', 409,
                            request_id=other['request_id'])

    unsent = uncovered_positions(db, tid)
    eligible = [position for position in unsent if position >= earliest]
    if not eligible:
        raise WorkshopError(
            'switch_disqualified',
            'The segment was fully actually sent before the intent arrived; the switch is disqualified',
            409, request_id=request_id, earliest=earliest,
        )
    point = eligible[0]

    if policy == POLICY_STATION:
        status, cut, hold = 'approved', point, None
        outbound = envelope(KIND_CUT, tid, request_id=request_id, cut=point, policy=policy)
    else:
        status, cut, hold = 'pending', None, point
        outbound = envelope(KIND_HOLD, tid, request_id=request_id, hold=point, policy=policy)

    db.execute(
        '''INSERT INTO switch_requests
           (request_id, take_id, program_id, program_material, effective_offset,
            earliest, policy, status, cut, hold, document, outbound_document)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
        (request_id, tid, material['program_id'], json.dumps(material), offset, earliest,
         policy, status, cut, hold, docs.dumps(document), docs.dumps(outbound)),
    )
    return {'take_id': tid, 'ingested': KIND_INTENT, 'request_id': request_id,
            'status': status, 'cut': cut, 'hold': hold, 'documents': [outbound]}


def ingest_hold(db, take, document):
    tid = take['take_id']
    request_id = text(document.get('request_id'), 'request_id')
    hold = coordinate(document.get('hold'), 'hold')
    switch = get_switch_request(db, request_id)
    if switch['take_id'] != tid:
        raise WorkshopError('document_take_mismatch', 'Hold original belongs to another trial', 409)
    if not (take['start'] <= hold < take['stop']):
        raise WorkshopError('invalid_range', 'hold point is outside the trial interval', 422)
    if switch['hold'] is None:
        db.execute('UPDATE switch_requests SET hold = ? WHERE request_id = ?', (hold, request_id))
    elif switch['hold'] != hold:
        raise WorkshopError('hold_conflict', 'The held point was already reported differently', 409,
                            hold=switch['hold'], reported_hold=hold)
    return {'take_id': tid, 'ingested': KIND_HOLD, 'documents': []}


def ingest_cut(db, take, document):
    tid = take['take_id']
    request_id = text(document.get('request_id'), 'request_id')
    cut = coordinate(document.get('cut'), 'cut')
    switch = get_switch_request(db, request_id)
    if switch['take_id'] != tid:
        raise WorkshopError('document_take_mismatch', 'Cut original belongs to another trial', 409)
    if not (take['start'] <= cut < take['stop']) or cut < switch['earliest']:
        raise WorkshopError('cut_binding_invalid', 'Confirmed cut is before the reported earliest', 409,
                            cut=cut, earliest=switch['earliest'])
    if switch['status'] == 'pending':
        db.execute("UPDATE switch_requests SET cut = ?, status = 'approved' WHERE request_id = ?",
                   (cut, request_id))
    elif switch['status'] == 'approved':
        if switch['cut'] != cut:
            raise WorkshopError('cut_conflict', 'The confirmed cut was already fixed differently', 409)
    else:
        raise WorkshopError('switch_decided', 'The switch already has a refusal conclusion', 409)
    return {'take_id': tid, 'ingested': KIND_CUT, 'documents': []}


def ingest_decision(db, take, document):
    tid = take['take_id']
    switch_request_id = text(document.get('switch_request_id'), 'switch_request_id')
    approve = document.get('approve')
    if type(approve) is not bool:
        raise WorkshopError('invalid_document', 'decision approve must be a boolean', 400)
    cut = coordinate(document.get('cut'), 'cut')
    switch = db.execute(
        'SELECT * FROM switch_requests WHERE request_id = ?', (switch_request_id,)
    ).fetchone()
    if switch is None:
        raise WorkshopError('switch_request_not_found',
                            'Decision references an unknown switch request', 404)
    if switch['take_id'] != tid:
        raise WorkshopError('document_take_mismatch', 'Decision belongs to another trial', 409)

    expected_status = 'approved' if approve else 'refused'
    if switch['status'] != 'pending':
        if switch['status'] != expected_status or switch['cut'] != cut:
            raise WorkshopError('decision_conflict',
                                'A delivered decision conflicts with the recorded conclusion', 409)
        return {'take_id': tid, 'ingested': KIND_DECISION, 'documents': []}

    if switch['hold'] is not None and cut != switch['hold']:
        raise WorkshopError('decision_binding_mismatch',
                           'Decision cut does not match the held next unsent point', 409,
                           hold=switch['hold'], cut=cut)
    db.execute('UPDATE switch_requests SET status = ?, cut = ? WHERE request_id = ?',
               (expected_status, cut, switch_request_id))
    return {'take_id': tid, 'ingested': KIND_DECISION, 'status': expected_status, 'cut': cut,
            'documents': []}


def ingest_send(db, take, document):
    tid = take['take_id']
    receipt = document.get('receipt')
    if not isinstance(receipt, dict):
        raise WorkshopError('invalid_document', 'send document requires a receipt', 400)
    if receipt.get('take_id') != tid or document.get('take_id') != tid:
        raise WorkshopError('document_take_mismatch',
                            'The send original belongs to a different trial', 409)
    send_id = text(receipt.get('send_id'), 'send_id')
    program_id = identifier(receipt.get('program_id'), 'program_id')
    start = coordinate(receipt.get('start'), 'start')
    stop = coordinate(receipt.get('stop'), 'stop')
    sequence = identifier(receipt.get('sequence'), 'sequence')
    samples = integer_samples(receipt.get('samples'), 'receipt samples')
    if stop - start != len(samples):
        raise WorkshopError('invalid_document', 'Receipt sample count does not match its interval', 400)
    validate_range(start, stop, take['start'], take['stop'])
    # The program ids are the main desk's frozen versions carried in originals.
    get_frozen_program(db, program_id)

    existing = db.execute(
        'SELECT * FROM switch_sends WHERE take_id = ? AND send_id = ?', (tid, send_id)
    ).fetchone()
    incoming = {
        'take_id': tid, 'send_id': send_id, 'program_id': program_id,
        'start': start, 'stop': stop, 'samples': list(samples), 'sequence': sequence,
    }
    if existing is not None:
        if docs.receipt_dict(existing) != incoming:
            raise WorkshopError('send_conflict',
                                'A re-delivered send original carries different facts', 409,
                                send_id=send_id)
        return {'take_id': tid, 'ingested': KIND_SEND, 'send_id': send_id, 'documents': []}

    try:
        db.execute(
            '''INSERT INTO switch_sends
               (take_id, send_id, sequence, program_id, start, stop, samples, effective_offset)
               VALUES (?, ?, ?, ?, ?, ?, ?, NULL)''',
            (tid, send_id, sequence, program_id, start, stop, json.dumps(list(samples))),
        )
    except sqlite3.IntegrityError as exc:
        raise WorkshopError('send_sequence_conflict', 'Send sequence already used', 409) from exc
    return {'take_id': tid, 'ingested': KIND_SEND, 'send_id': send_id, 'documents': []}


def exchange_document(db, take_id, document):
    document = docs.as_document(document)
    tid = identifier(take_id, 'take_id')
    if document['take_id'] != tid:
        raise WorkshopError('document_take_mismatch',
                            'The original belongs to a different trial than the handling take',
                            409, document_take_id=document['take_id'], take_id=tid)
    kind = document['kind']
    if kind == KIND_OPEN:
        return ingest_open(db, tid, document)
    take = get_switch_take(db, tid)
    if kind == KIND_INTENT:
        return ingest_intent(db, take, document)
    if kind == KIND_HOLD:
        return ingest_hold(db, take, document)
    if kind == KIND_CUT:
        return ingest_cut(db, take, document)
    if kind == KIND_DECISION:
        return ingest_decision(db, take, document)
    if kind == KIND_SEND:
        return ingest_send(db, take, document)
    raise WorkshopError('invalid_document', 'Unknown monitor document kind', 400)
