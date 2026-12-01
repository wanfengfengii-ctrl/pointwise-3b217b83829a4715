"""Console-side /reduction and /reduction/get orchestration.

The console owns the one-order-per-issue registry and the allocation plan.
Each station keeps its own reduction record and performs the atomic ledger
movement.  The protocol is resumable after lost replies or process restarts:

* registration is refused (without occupying the reduction number) when a
  blocker can be confirmed locally or from a definitive station answer;
* a station that cannot be reached during the load check leaves the order
  unregistered and the request answers 202;
* a registered pending order is advanced by idempotent station calls; any
  unresolved station answer yields a 202 pending view carrying the verified
  per-station counts and the stations still to verify;
* enough verified unused copies -> reserve then commit at both stations and
  the signed aggregate receipt is returned with 200;
* not enough -> every station is voided/released (recording a tombstone that
  blocks late deliveries), the insufficient original receipt is returned with
  409 only once both stations have definitively released.
"""
import json

from issue.lookup import find_issue
from protocol import Problem, Reply, database, found, identity, units as validate_units
from reduction import store


def _stations(issue):
    # allocation is normalized to sorted station ids by validate_allocation
    return sorted(issue['allocation'].keys())


def _settle_payload(issue, reduction_no, units, share, action):
    return {
        'station_id': None,  # filled per station by the caller below
        'class_id': issue['class_id'],
        'issue_no': issue['issue_no'],
        'reduction_no': reduction_no,
        'units': units,
        'share': share,
        'action': action,
    }


def _greedy_plan(caps, units, stations):
    """Fill the requested total from sorted stations' current unused copies."""
    plan = {}
    need = units
    for station in stations:
        take = min(int(caps[station]), need)
        plan[station] = take
        need -= take
    if need != 0:
        raise RuntimeError('reduction plan exceeds verified capacity')
    return plan


def _registration_blocker(conn, issue):
    if conn.execute('SELECT 1 FROM closures WHERE issue_no = ? LIMIT 1',
                    (issue['issue_no'],)).fetchone():
        return 'close_registered'
    if conn.execute("SELECT 1 FROM transfers WHERE class_id = ? AND status = 'pending' LIMIT 1",
                    (issue['class_id'],)).fetchone():
        return 'transfers_pending'
    return None


def _terminal_result(row):
    receipt = json.loads(row['body'])
    if row['status'] == 'applied':
        return receipt
    raise Reply(409, receipt)


def _probe(probe, station, endpoint, payload):
    kind, answer = probe(station, endpoint, payload)
    return kind, answer


def _pending_reply(issue_no, reduction_no, units, stations, decision, confirmed):
    raise Reply(202, store.build_pending_view(
        issue_no, reduction_no, units,
        store.confirmed_units_of(confirmed),
        store.pending_stations_of(stations, decision, confirmed),
    ))


def reduction_request(path, probe, issue_no, reduction_no, units_value):
    issue_no = identity(issue_no)
    reduction_no = identity(reduction_no)
    validate_units(units_value, minimum=1)
    units_value = int(units_value)

    # All console DB reads happen in this short transaction; it is closed
    # before any station call or write transaction below (no nested locks).
    same_row = None
    issue = None
    with database(path) as conn:
        issue = found(find_issue(conn, issue_no), 'issue_not_found')
        rows = store.list_issue_reductions(conn, issue_no)
        same_row = next((row for row in rows if row['reduction_no'] == reduction_no), None)
        if same_row is not None:
            if int(same_row['units']) != units_value:
                raise Problem(409, 'reduction_conflict')
            if same_row['status'] != 'pending':
                receipt = json.loads(same_row['body'])
                if same_row['status'] == 'applied':
                    return receipt
                raise Reply(409, receipt)
        elif rows:
            raise Problem(409, 'reduction_exists')
        else:
            blocker = _registration_blocker(conn, issue)
            if blocker is not None:
                # Confirmed blocker: the first attempt does not occupy the number.
                raise Problem(409, blocker)

    if same_row is not None:
        # Registered pending order: resume/continue the settlement protocol.
        return advance(path, probe, issue_no, reduction_no)

    stations = _stations(issue)
    # Verify both stations hold the same issue before registering.
    unreachable = []
    for station in stations:
        kind, answer = _probe(probe, station, '/loaded',
                              {'station_id': station, 'class_id': issue['class_id']})
        if kind == 'ok' and isinstance(answer, dict) and answer.get('issue_no') == issue_no:
            continue
        if kind == 'missing' or (kind == 'ok' and answer is not None
                                  and answer.get('issue_no') != issue_no):
            raise Problem(409, 'station_not_loaded')
        unreachable.append(station)
    if unreachable:
        # Load cannot be verified right now: answer 202 and leave the order
        # unregistered so /reduction/get reports 404 for this number.
        raise Reply(202, store.build_pending_view(
            issue_no, reduction_no, units_value, {}, unreachable))

    store.register_order(path, issue, reduction_no, units_value)
    return advance(path, probe, issue_no, reduction_no)


def reduction_get(path, probe, issue_no, reduction_no):
    issue_no = identity(issue_no)
    reduction_no = identity(reduction_no)
    with database(path) as conn:
        issue = found(find_issue(conn, issue_no), 'issue_not_found')
        row = store.read_reduction(conn, issue_no, reduction_no)
        if row is None:
            raise Problem(404, 'reduction_not_found')
        if row['status'] == 'pending':
            raise Reply(202, store.pending_view_from_row(row, _stations(issue)))
        return json.loads(row['body'])


def advance(path, probe, issue_no, reduction_no):
    with database(path) as conn:
        row = store.read_reduction(conn, issue_no, reduction_no)
        if row is None:
            raise Problem(404, 'reduction_not_found')
        if row['status'] != 'pending':
            return _terminal_result(row)
        issue = found(find_issue(conn, issue_no), 'issue_not_found')
        stations = _stations(issue)
        units = int(row['units'])
        decision = row['decision']
        plan = json.loads(row['plan'] or '{}')
        confirmed = json.loads(row['confirmed'] or '{}')

    class_id = issue['class_id']

    # Build the allocation plan once, from the stations' current unused copies.
    if not plan:
        caps = {}
        unreachable = []
        for station in stations:
            kind, answer = _probe(probe, station, '/balance',
                                  {'station_id': station, 'class_id': class_id})
            if kind == 'ok' and isinstance(answer, dict) and isinstance(answer.get('available'), int):
                caps[station] = answer['available']
            else:
                unreachable.append(station)
        if unreachable:
            raise Reply(202, store.build_pending_view(
                issue_no, reduction_no, units, {}, unreachable))
        if sum(caps.values()) < units:
            decision = 'release'
            plan = {station: 0 for station in stations}
        else:
            plan = _greedy_plan(caps, units, stations)
            decision = 'deduct'
        store.persist_plan(path, issue_no, reduction_no, decision, plan)

    def call_settle(station, action, share):
        payload = _settle_payload(issue, reduction_no, units, share, action)
        payload['station_id'] = station
        kind, answer = _probe(probe, station, '/reduction/settle', payload)
        if kind != 'ok' or not isinstance(answer, dict):
            _pending_reply(issue_no, reduction_no, units, stations, decision, confirmed)
        return answer

    if decision == 'deduct':
        # Phase 1: reserve each station's share (ledger debit + pending record).
        for station in stations:
            share = int(plan[station])
            answer = call_settle(station, 'reserve', share)
            effect = answer.get('effect')
            if effect == 'short':
                # A balance moved since the snapshot: compensate every hold and
                # settle the order as insufficient.
                decision = 'release'
                store.persist_plan(path, issue_no, reduction_no, 'release', plan)
                break
            confirmed[station] = {'state': 'held', 'deducted': share}
            store.persist_confirmed(path, issue_no, reduction_no, confirmed)

        if decision == 'deduct':
            # Phase 2: commit the withheld amounts as final station deductions.
            for station in stations:
                share = int(plan[station])
                answer = call_settle(station, 'commit', share)
                effect = answer.get('effect')
                if effect == 'released':
                    decision = 'release'
                    store.persist_plan(path, issue_no, reduction_no, 'release', plan)
                    break
                deducted = answer.get('deducted', share)
                confirmed[station] = {'state': 'committed', 'deducted': int(deducted)}
                store.persist_confirmed(path, issue_no, reduction_no, confirmed)

        if decision == 'deduct':
            deductions = {station: int(plan[station]) for station in stations}
            receipt = store.build_receipt(issue_no, reduction_no, units, 'applied', deductions)
            store.store_terminal(path, issue_no, reduction_no, 'applied', receipt)
            return receipt

    # Insufficient terminal path: release/void every station.  Shares come
    # from the plan so a station that already held a reserve receives the same
    # envelope and gets its withheld copies restored.
    for station in stations:
        share = int(plan.get(station, 0))
        answer = call_settle(station, 'release', share)
        if answer.get('status') == 'applied' and answer.get('effect') == 'applied':
            # A committed station cannot be voided; its verified deduction keeps
            # the order from being declared insufficient.  This is a defensive
            # branch that the state machine normally cannot reach.
            deductions = {s: int(confirmed.get(s, {}).get('deducted', plan.get(s, 0)))
                          for s in stations}
            receipt = store.build_receipt(issue_no, reduction_no, units, 'applied', deductions)
            store.store_terminal(path, issue_no, reduction_no, 'applied', receipt)
            return receipt
        confirmed[station] = {'state': 'released', 'deducted': 0}
        store.persist_confirmed(path, issue_no, reduction_no, confirmed)

    deductions = {station: 0 for station in stations}
    receipt = store.build_receipt(issue_no, reduction_no, units, 'insufficient', deductions)
    store.store_terminal(path, issue_no, reduction_no, 'insufficient', receipt)
    raise Reply(409, receipt)
