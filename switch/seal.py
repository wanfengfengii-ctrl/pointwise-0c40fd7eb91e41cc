"""First sealing for switch-enabled takes.

A switch take is verified segment by segment against the actual send receipts
known to the main desk: every meter coordinate must be covered by exactly one
send original, the meter block's send id must match that receipt, and the
meter value must be compatible with the actual sent bed (same feasibility
check as the ordinary seal).  The seal stores meter and actual ordered by
coordinate and ``provenance.segments`` lists the covering send receipts.
"""
import json
from dataclasses import asdict

from switch.store import get_switch_take, list_sends, switch_coverage
from take.meter import VOICE_MAX, VOICE_MIN, clip_sample
from workshop import WorkshopError


def freeze_switch_take(db, take_id):
    from seal.lookup import get_seal, get_seal_for_take

    existing = get_seal_for_take(db, take_id)
    if existing is not None:
        return existing

    take = get_switch_take(db, take_id)
    coverage = switch_coverage(db, take_id)
    if coverage['missing_meter'] or coverage['missing_sends'] or coverage['send_overlaps']:
        raise WorkshopError(
            'evidence_pending',
            'Switch take is missing meter headers or send originals; continue submitting evidence',
            202,
            missing_meter=coverage['missing_meter'],
            missing_sends=coverage['missing_sends'],
            send_overlaps=coverage['send_overlaps'],
        )

    meter_rows = {
        row['position']: row
        for row in db.execute(
            'SELECT position, value, send_id FROM switch_meter WHERE take_id = ? ORDER BY position',
            (take_id,),
        )
    }
    sends = list_sends(db, take_id)

    # Coordinate -> (send row, actual sample at that coordinate).
    coordinate_actual = {}
    for send in sends:
        samples = json.loads(send['samples'])
        if len(samples) != send['stop'] - send['start']:
            raise WorkshopError('send_malformed', 'A send receipt has incomplete samples', 409,
                                send_id=send['send_id'])
        for offset, position in enumerate(range(send['start'], send['stop'])):
            coordinate_actual[position] = (send, samples[offset])

    meter_values = []
    actual_values = []
    for position in range(take['start'], take['stop']):
        meter = meter_rows.get(position)
        if meter is None:  # covered by coverage check, defensive
            raise WorkshopError('evidence_pending', 'Missing meter coordinate', 202,
                                missing_meter=[position])
        bound = coordinate_actual.get(position)
        if bound is None:
            raise WorkshopError('evidence_pending', 'Missing send receipt for coordinate', 202,
                                missing_sends=[{'position': position, 'send_id': meter['send_id']}])
        send, bed = bound
        if meter['send_id'] != send['send_id']:
            raise WorkshopError(
                'meter_send_mismatch',
                'Meter coordinate is bound to a send id that does not cover it; '
                'a same-valued original from another attempt cannot fill the slot',
                409, position=position, meter_send_id=meter['send_id'],
                actual_send_id=send['send_id'],
            )
        if not (clip_sample(VOICE_MIN + bed) <= meter['value'] <= clip_sample(VOICE_MAX + bed)):
            raise WorkshopError('inconsistent_meter',
                                'Meter cannot result from the segment actual monitor', 409,
                                position=position)
        meter_values.append(meter['value'])
        actual_values.append(bed)

    switch = db.execute(
        'SELECT * FROM switch_requests WHERE take_id = ? ORDER BY rowid LIMIT 1', (take_id,)
    ).fetchone()
    legacy_take = db.execute('SELECT run_id FROM takes WHERE id = ?', (take_id,)).fetchone()
    run_id = legacy_take['run_id'] if legacy_take is not None else None

    segments = []
    for send in sorted(sends, key=lambda row: (row['start'], row['sequence'])):
        segments.append({
            'take_id': send['take_id'],
            'send_id': send['send_id'],
            'program_id': send['program_id'],
            'start': send['start'],
            'stop': send['stop'],
            'samples': list(json.loads(send['samples'])),
            'sequence': send['sequence'],
        })

    provenance = {
        'kind': 'switch',
        'take_id': take_id,
        'run_id': run_id,
        'station_id': take['station_id'],
        'shift': take['shift'],
        'position': take['position'],
        'open_request_id': take['open_request_id'],
        'policy': take['policy'],
        'switch_request_id': switch['request_id'] if switch is not None else None,
        'status': switch['status'] if switch is not None else None,
        'cut': switch['cut'] if switch is not None else None,
        'segments': segments,
    }

    db.execute("UPDATE takes SET state = 'closed' WHERE id = ?", (take_id,))
    db.execute("UPDATE switch_takes SET state = 'sealed' WHERE take_id = ?", (take_id,))
    cursor = db.execute(
        '''INSERT INTO seals (take_id, start, stop, provenance, meter, actual)
           VALUES (?, ?, ?, ?, ?, ?)''',
        (take_id, take['start'], take['stop'], json.dumps(provenance),
         json.dumps(meter_values), json.dumps(actual_values)),
    )
    return get_seal(db, cursor.lastrowid)
