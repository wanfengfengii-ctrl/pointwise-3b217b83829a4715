from protocol import Problem


def calculate_totals(issue, transfers, verified, deductions=None):
    deductions = deductions or {}
    net = dict.fromkeys(issue['allocation'], 0)
    for transfer in transfers:
        status = transfer['status']
        if status == 'pending':
            raise Problem(409, 'transfers_pending')
        if status == 'moved':
            net[transfer['source']] -= transfer['units']
            net[transfer['target']] += transfer['units']

    stations = {}
    deducted_total = 0
    for station, initial in issue['allocation'].items():
        receipts = verified[station]
        used = len(receipts)
        cut = int(deductions.get(station, 0))
        deducted_total += cut
        remaining = initial + net[station] - used - cut
        if remaining < 0:
            raise Problem(409, 'negative_station_remainder')
        stations[station] = {'initial': initial, 'net_transfer': net[station], 'used': used,
                             'remaining': remaining, 'receipts': receipts}
    used = sum(entry['used'] for entry in stations.values())
    remaining = sum(entry['remaining'] for entry in stations.values())
    # The class-wide cap after a terminal reduction is the original total minus
    # the copies actually withheld by the reduction.
    cap_total = issue['total'] - deducted_total
    if used + remaining != cap_total:
        raise Problem(409, 'class_total_mismatch')
    return {'stations': stations, 'used': used, 'remaining': remaining, 'total': cap_total}
