"""Console persistence and view builders for class-wide unit reductions.

A reduction order is scoped by issue and at most one order may be registered
per issue.  The order number is unique inside an issue.  Amounts are stored as
decimal text, mirroring station balances, so copy counts stay exact even beyond
SQLite's signed integer range.
"""
import json

from protocol import Problem, dump, identity


def initialize_reduction_store(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS reductions (
        issue_no TEXT NOT NULL REFERENCES issues(issue_no),
        reduction_no TEXT NOT NULL,
        class_id TEXT NOT NULL,
        units TEXT NOT NULL,
        decision TEXT NOT NULL CHECK (decision IN ('deduct', 'release')),
        plan TEXT NOT NULL DEFAULT '{}',
        confirmed TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL CHECK (status IN ('pending', 'applied', 'insufficient')),
        body TEXT,
        PRIMARY KEY (issue_no, reduction_no)
    )''')


def read_reduction(conn, issue_no, reduction_no):
    return conn.execute(
        'SELECT * FROM reductions WHERE issue_no = ? AND reduction_no = ?',
        (identity(issue_no), identity(reduction_no)),
    ).fetchone()


def list_issue_reductions(conn, issue_no):
    return conn.execute(
        'SELECT * FROM reductions WHERE issue_no = ? ORDER BY rowid',
        (identity(issue_no),),
    ).fetchall()


def read_issue_reduction_state(conn, issue_no):
    """Return the single order for an issue, with its terminal receipt."""
    row = conn.execute(
        'SELECT reduction_no, status, body FROM reductions WHERE issue_no = ? ORDER BY rowid LIMIT 1',
        (identity(issue_no),),
    ).fetchone()
    if row is None:
        return None
    return {
        'reduction_no': row['reduction_no'],
        'status': row['status'],
        'receipt': json.loads(row['body']) if row['body'] else None,
    }


def assert_reduction_not_pending(conn, issue_no):
    row = conn.execute(
        "SELECT reduction_no FROM reductions WHERE issue_no = ? AND status = 'pending' LIMIT 1",
        (identity(issue_no),),
    ).fetchone()
    if row is not None:
        raise Problem(409, 'reduction_pending')


def build_receipt(issue_no, reduction_no, units, status, deductions):
    return {
        'issue_no': issue_no,
        'reduction_no': reduction_no,
        'units': int(units),
        'status': status,
        'deductions': {station: int(amount) for station, amount in deductions.items()},
    }


def build_pending_view(issue_no, reduction_no, units, confirmed_units, pending_stations):
    return {
        'issue_no': issue_no,
        'reduction_no': reduction_no,
        'units': int(units),
        'status': 'pending',
        'confirmed_units': {station: int(confirmed_units[station])
                           for station in sorted(confirmed_units)},
        'pending_stations': list(pending_stations),
    }


def confirmed_units_of(confirmed):
    """Per-station verified copy counts from persisted station reports."""
    return {station: int(entry.get('deducted', 0))
            for station, entry in confirmed.items()
            if isinstance(entry, dict) and entry.get('deducted') is not None}


def pending_stations_of(stations, decision, confirmed):
    # A station is still pending until the console holds a definitive
    # per-station report (reserve held, commit done or release done).
    return [station for station in stations if station not in confirmed]


def pending_view_from_row(row, stations):
    confirmed = json.loads(row['confirmed'] or '{}')
    decision = row['decision']
    return build_pending_view(
        row['issue_no'], row['reduction_no'], int(row['units']),
        confirmed_units_of(confirmed),
        pending_stations_of(stations, decision, confirmed),
    )


def persist_plan(path, issue_no, reduction_no, decision, plan):
    from protocol import database
    with database(path, write=True) as conn:
        conn.execute(
            'UPDATE reductions SET decision = ?, plan = ? WHERE issue_no = ? AND reduction_no = ?',
            (decision, dump(plan), issue_no, reduction_no),
        )


def persist_confirmed(path, issue_no, reduction_no, confirmed):
    from protocol import database
    with database(path, write=True) as conn:
        conn.execute(
            'UPDATE reductions SET confirmed = ? WHERE issue_no = ? AND reduction_no = ?',
            (dump(confirmed), issue_no, reduction_no),
        )


def store_terminal(path, issue_no, reduction_no, status, receipt):
    from protocol import database
    with database(path, write=True) as conn:
        conn.execute(
            'UPDATE reductions SET status = ?, body = ? WHERE issue_no = ? AND reduction_no = ?',
            (status, dump(receipt), issue_no, reduction_no),
        )


def register_order(path, issue, reduction_no, units):
    """Insert the single pending order for an issue. Caller holds gate checks."""
    from protocol import database
    with database(path, write=True) as conn:
        if read_reduction(conn, issue['issue_no'], reduction_no) is not None:
            raise Problem(409, 'reduction_conflict')
        if list_issue_reductions(conn, issue['issue_no']):
            raise Problem(409, 'reduction_exists')
        conn.execute(
            '''INSERT INTO reductions
               (issue_no, reduction_no, class_id, units, decision, plan, confirmed, status, body)
               VALUES (?, ?, ?, ?, 'deduct', '{}', '{}', 'pending', NULL)''',
            (issue['issue_no'], reduction_no, issue['class_id'], str(units)),
        )
