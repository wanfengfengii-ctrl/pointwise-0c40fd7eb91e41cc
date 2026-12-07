"""In-take monitor switch (录中换返听) support.

The workshop runs two independent services (main desk and monitor desk), each
with its own SQLite database.  The modules in this package implement the
document-relayed protocol described in TAKE_MONITOR.md:

* ``switch_takes``   - a single-mic trial opened by the main desk;
* ``switch_requests``- the one bed switch intent per trial (station/main policy);
* ``switch_sends``   - actual monitor send receipts (原执) known to a database;
* ``switch_meter``   - meter header blocks bound to a send id per coordinate;
* ``switch_decisions`` - main-policy approve/refuse requests.

Documents are self-defined JSON originals carried between the two services via
``POST /monitor-exchange`` and the ``documents`` lists of the API responses.
"""
