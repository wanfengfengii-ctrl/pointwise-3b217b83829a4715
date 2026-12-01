"""Station-local reduction records and ledger movement.

A station only knows its own reduction order record.  The console drives the
order through idempotent actions:

* ``reserve`` with the station's planned share withholds copies (balance debit)
  and leaves a ``pending`` record;
* ``commit`` turns a held reserve into the station's final ``applied`` result;
* ``release`` restores a held reserve (or records a void tombstone) and leaves
  ``released`` with ``deducted == 0``.

Terminal records make every late duplicate or delayed delivery harmless: an
old order number can never debit the station twice, and an order already voided
blocks any late deduction.
"""
from protocol import Problem, dump, found, identity, units as validate_units
from station.balance import available_units, change_available_units
from station.load import get_loaded_issue


def initialize_station_reduction_store(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS reductions (
        issue_no TEXT NOT NULL,
        reduction_no TEXT NOT NULL,
        class_id TEXT NOT NULL,
        units TEXT NOT NULL,
        share TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'applied', 'released')),
        body TEXT NOT NULL,
        PRIMARY KEY (issue_no, reduction_no)
    )''')


def _view(station_id, issue_no, reduction_no, status, effect, deducted=None):
    view = {
        'station_id': station_id,
        'issue_no': issue_no,
        'reduction_no': reduction_no,
        'status': status,
        'effect': effect,
    }
    if status == 'applied':
        view['deducted'] = int(deducted)
    elif status == 'released':
        view['deducted'] = 0
    return view


def local_reduction(conn, station_id, issue_no, reduction_no):
    """Public station query used by /reduction/local (also offline)."""
    identity(issue_no)
    identity(reduction_no)
    row = conn.execute(
        'SELECT status, share FROM reductions WHERE issue_no = ? AND reduction_no = ?',
        (issue_no, reduction_no),
    ).fetchone()
    if row is None:
        raise Problem(404, 'reduction_not_found')
    status = row['status']
    view = {
        'station_id': station_id,
        'issue_no': issue_no,
        'reduction_no': reduction_no,
        'status': status,
    }
    if status == 'applied':
        view['deducted'] = int(row['share'])
    elif status == 'released':
        view['deducted'] = 0
    # pending reports only the four documented fields.
    return view


def _load_order_issue(conn, station_id, class_id, issue_no):
    issue = found(get_loaded_issue(conn, class_id), 'class_not_loaded')
    if issue['issue_no'] != issue_no or station_id not in issue['allocation']:
        raise Problem(409, 'reduction_issue_mismatch')
    return issue


def settle_reduction(conn, station_id, class_id, issue_no, reduction_no,
                      order_units, share, action):
    identity(class_id)
    identity(issue_no)
    identity(reduction_no)
    identity(action)
    validate_units(order_units, minimum=1)
    validate_share(share)
    if action not in ('reserve', 'commit', 'release'):
        raise Problem(400, 'invalid_reduction_action')
    _load_order_issue(conn, station_id, class_id, issue_no)

    order_units = int(order_units)
    share = int(share)
    row = conn.execute(
        'SELECT status, units, share FROM reductions WHERE issue_no = ? AND reduction_no = ?',
        (issue_no, reduction_no),
    ).fetchone()

    if row is not None:
        if int(row['units']) != order_units or int(row['share']) != share:
            raise Problem(409, 'reduction_conflict')
        status = row['status']
        if action == 'reserve':
            if status == 'pending':
                return _view(station_id, issue_no, reduction_no, 'pending', 'held')
            if status == 'applied':
                # A late reserve after the station's part is final: no movement.
                return _view(station_id, issue_no, reduction_no, 'applied', 'applied', share)
            return _view(station_id, issue_no, reduction_no, 'released', 'released')
        if action == 'commit':
            if status == 'pending':
                conn.execute("UPDATE reductions SET status = 'applied' WHERE issue_no = ? AND reduction_no = ?",
                             (issue_no, reduction_no))
                return _view(station_id, issue_no, reduction_no, 'applied', 'committed', share)
            if status == 'applied':
                return _view(station_id, issue_no, reduction_no, 'applied', 'committed', share)
            return _view(station_id, issue_no, reduction_no, 'released', 'released')
        # release
        if status == 'pending':
            change_available_units(conn, class_id, share)
            conn.execute("UPDATE reductions SET status = 'released' WHERE issue_no = ? AND reduction_no = ?",
                         (issue_no, reduction_no))
            return _view(station_id, issue_no, reduction_no, 'released', 'released')
        if status == 'released':
            return _view(station_id, issue_no, reduction_no, 'released', 'released')
        # An already applied deduction is never silently rolled back by a void.
        return _view(station_id, issue_no, reduction_no, 'applied', 'applied', share)

    record_body = dump({
        'station_id': station_id, 'class_id': class_id, 'issue_no': issue_no,
        'reduction_no': reduction_no, 'units': order_units, 'share': share,
    })
    if action == 'reserve':
        if available_units(conn, class_id) < share:
            return _view(station_id, issue_no, reduction_no, 'pending', 'short')
        change_available_units(conn, class_id, -share)
        conn.execute('''INSERT INTO reductions
                       (issue_no, reduction_no, class_id, units, share, status, body)
                       VALUES (?, ?, ?, ?, ?, 'pending', ?)''',
                    (issue_no, reduction_no, class_id, str(order_units), str(share), record_body))
        return _view(station_id, issue_no, reduction_no, 'pending', 'held')

    if action == 'commit':
        # Defensive direct commit when no reserve record exists yet.
        if available_units(conn, class_id) < share:
            return _view(station_id, issue_no, reduction_no, 'pending', 'short')
        change_available_units(conn, class_id, -share)
        conn.execute('''INSERT INTO reductions
                       (issue_no, reduction_no, class_id, units, share, status, body)
                       VALUES (?, ?, ?, ?, ?, 'applied', ?)''',
                    (issue_no, reduction_no, class_id, str(order_units), str(share), record_body))
        return _view(station_id, issue_no, reduction_no, 'applied', 'committed', share)

    # release without a prior reserve: record the void tombstone so any later
    # delivery for this order is blocked from deducting.
    conn.execute('''INSERT INTO reductions
                   (issue_no, reduction_no, class_id, units, share, status, body)
                   VALUES (?, ?, ?, ?, ?, 'released', ?)''',
                 (issue_no, reduction_no, class_id, str(order_units), str(share), record_body))
    return _view(station_id, issue_no, reduction_no, 'released', 'released')


def validate_share(value):
    if type(value) is not int or value < 0:
        raise Problem(400, 'invalid_reduction_share')
    return value
