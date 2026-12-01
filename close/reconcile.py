from close.intake import list_intake_receipts
from close.totals import calculate_totals
from protocol import Problem
from reduction.store import read_issue_reduction_state
from transfer.lookup import read_class_settlements


def reconcile_class(conn, issue, ends):
    transfers = read_class_settlements(conn, issue['class_id'])
    pending = [item['transfer_no'] for item in transfers if item['status'] == 'pending']
    if pending:
        return {'status': 'pending', 'reason': 'transfers_pending', 'transfer_nos': pending}

    reduction_state = read_issue_reduction_state(conn, issue['issue_no'])
    if reduction_state is not None and reduction_state['status'] == 'pending':
        return {'status': 'pending', 'reason': 'reduction_pending',
                'reduction_no': reduction_state['reduction_no']}

    verified = {}
    for station_id in issue['allocation']:
        end = ends.get(station_id)
        if end is None:
            return {'status': 'pending', 'reason': 'end_missing', 'station_id': station_id}
        if (end['class_id'], end['issue_no'], end['station_id']) != (issue['class_id'], issue['issue_no'], station_id):
            return {'status': 'pending', 'reason': 'end_mismatch', 'station_id': station_id}
        expected = end['index']
        received = list_intake_receipts(conn, issue['issue_no'], station_id)
        actual = [{'request_no': item['request_no'], 'seq': item['seq']} for item in received]
        if expected != actual or end['used'] != len(received):
            present = {(item['request_no'], item['seq']) for item in actual}
            missing = [item for item in expected if (item['request_no'], item['seq']) not in present]
            return {'status': 'pending', 'reason': 'receipts_mismatch', 'station_id': station_id, 'missing': missing}
        verified[station_id] = received
    deductions = None
    reduction_receipt = None
    if reduction_state is not None and reduction_state['receipt'] is not None:
        reduction_receipt = reduction_state['receipt']
        deductions = reduction_receipt.get('deductions')
    try:
        totals = calculate_totals(issue, transfers, verified, deductions)
    except Problem as error:
        return {'status': 'pending', 'reason': error.code}
    return {'status': 'ready', 'totals': totals, 'transfers': transfers,
            'reduction': reduction_receipt}
