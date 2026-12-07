"""Workshop-wide fixed switch fixing policy.

The whole workshop publishes exactly one policy, returned as ``policy`` in
``GET /monitor-switches``:

* ``station`` - the monitor desk fixes the cut itself at the first unsent
  coordinate not earlier than the reported earliest point;
* ``main``    - the monitor desk holds the next unsent point and the main desk
  approves or refuses it.

The policy is deployment configuration.  Precedence: an explicit CLI value,
then the ``POINTWISE_MONITOR_POLICY`` / ``MONITOR_POLICY`` environment
variables, then a database setting, then the workshop default.
"""
import os

from workshop import WorkshopError

POLICY_STATION = 'station'
POLICY_MAIN = 'main'
POLICIES = (POLICY_STATION, POLICY_MAIN)

ENV_NAMES = (
    'POINTWISE_MONITOR_POLICY',
    'WORKSHOP_MONITOR_POLICY',
    'MONITOR_POLICY',
    'SWITCH_MONITOR_POLICY',
)

# Set by the serve entry points when --policy is passed on the command line.
_cli_policy = None


def set_cli_policy(value):
    if value is None:
        return
    if value not in POLICIES:
        raise WorkshopError('invalid_policy',
                            f'policy must be one of {", ".join(POLICIES)}', 400)
    global _cli_policy
    _cli_policy = value


def _database_policy(db):
    if db is None:
        return None
    try:
        row = db.execute(
            "SELECT value FROM workshop_settings WHERE key = 'monitor_policy'"
        ).fetchone()
    except Exception:
        return None
    return None if row is None else row['value']


def resolve_policy(db=None):
    if _cli_policy is not None:
        return _cli_policy
    for name in ENV_NAMES:
        value = os.environ.get(name)
        if value:
            if value not in POLICIES:
                raise WorkshopError(
                    'invalid_policy',
                    f'{name} must be one of {", ".join(POLICIES)}', 400,
                )
            return value
    stored = _database_policy(db)
    if stored in POLICIES:
        return stored
    return POLICY_STATION
