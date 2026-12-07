"""Self-defined original documents (原件) relayed between the two desks.

Every document is a plain JSON object.  The courier (test driver or operator)
takes the objects from one response's ``documents`` list and hands them to the
peer via ``POST /monitor-exchange``.  Both services run this same code, so the
envelope format is shared by construction.

Kinds:

* ``open``     main -> monitor: opening trial binding and original bed material;
* ``intent``   main -> monitor: switch intent with replacement bed material;
* ``hold``     monitor -> main: main-policy held next unsent point;
* ``cut``      monitor -> main: station-policy self-confirmed cut;
* ``decision`` main -> monitor: approve/refuse verdict;
* ``send``     monitor -> main: one actual send receipt (the 原执).
"""
import json

from workshop import WorkshopError

FORMAT = 'pointwise-monitor-original'

KIND_OPEN = 'open'
KIND_INTENT = 'intent'
KIND_HOLD = 'hold'
KIND_CUT = 'cut'
KIND_DECISION = 'decision'
KIND_SEND = 'send'
KINDS = (KIND_OPEN, KIND_INTENT, KIND_HOLD, KIND_CUT, KIND_DECISION, KIND_SEND)


def envelope(kind, take_id, **fields):
    document = {'format': FORMAT, 'kind': kind, 'take_id': take_id}
    document.update(fields)
    return document


def as_document(value):
    if not isinstance(value, dict):
        raise WorkshopError('invalid_document', 'A monitor document must be a JSON object', 400)
    if value.get('kind') not in KINDS:
        raise WorkshopError('invalid_document', 'Unknown monitor document kind', 400)
    take_id = value.get('take_id')
    if type(take_id) is not int or take_id < 1:
        raise WorkshopError('invalid_document', 'Document take_id must be a positive integer', 400)
    return value


def dumps(document):
    return json.dumps(document, ensure_ascii=True, sort_keys=True)


def loads(text):
    try:
        value = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise WorkshopError('invalid_document', 'Stored monitor document is not valid JSON', 409) from exc
    return as_document(value)


def receipt_dict(row):
    """Build the exact receipt shape returned by POST /monitor-sends."""
    return {
        'take_id': row['take_id'],
        'send_id': row['send_id'],
        'program_id': row['program_id'],
        'start': row['start'],
        'stop': row['stop'],
        'samples': list(json.loads(row['samples'])),
        'sequence': row['sequence'],
    }


def send_document(receipt):
    return envelope(KIND_SEND, receipt['take_id'], receipt=receipt)
