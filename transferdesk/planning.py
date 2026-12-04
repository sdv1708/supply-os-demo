from collections import defaultdict
from datetime import date, timedelta


def project(snapshot, eta=None, draft=None):
    purchase = snapshot.get('purchase_order')
    first = date.fromisoformat(snapshot["as_of"])
    last = date.fromisoformat(snapshot["through"])
    movements = defaultdict(int)
    inbound_po = defaultdict(int)
    inbound_to = defaultdict(int)
    for inbound in snapshot.get('purchase_orders', [purchase] if purchase else []):
        arrival = eta if eta and purchase and inbound['id'] == purchase['id'] else inbound['eta']
        movements[(inbound['warehouse'], arrival)] += inbound['quantity']
        inbound_po[(inbound['warehouse'], arrival)] += inbound['quantity']
    transfers = snapshot["transfers"] + ([draft] if draft else [])
    for transfer in transfers:
        movements[(transfer["source"], transfer["ship_date"])] -= transfer["quantity"]
        movements[(transfer["destination"], transfer["arrival_date"])] += transfer["quantity"]
        inbound_to[(transfer["destination"], transfer["arrival_date"])] += transfer["quantity"]

    series = {}
    for warehouse in snapshot["warehouses"]:
        warehouse_id = warehouse["id"]
        stock = warehouse["opening"]
        rows = []
        for offset in range((last - first).days + 1):
            day = (first + timedelta(days=offset)).isoformat()
            available = stock + movements[(warehouse_id, day)]
            demand = snapshot["demand"][warehouse_id][day]
            unmet = max(0, demand - max(0, available))
            stock = max(0, available - demand)
            po_in = inbound_po[(warehouse_id, day)]
            to_in = inbound_to[(warehouse_id, day)]
            rows.append({
                "date": day,
                "stock": stock,
                "demand": demand,
                "supply": po_in + to_in,
                "po_supply": po_in,
                "to_supply": to_in,
                "unmet": unmet,
                "movement_gap": max(0, -available),
            })
        series[warehouse_id] = rows
    return series


def select_option(result, selected):
    return {**result, 'outcome': 'transfer_ready', 'selected_option': selected['id'],
            'draft': selected['draft'], 'mitigated': selected['projection'],
            'remaining_shortage': selected['remaining_shortage'], 'units_avoided': selected['units_avoided']}


def minimum_quantity(cap, reaches_target):
    low, high = 1, cap
    while low < high:
        middle = (low + high) // 2
        if reaches_target(middle):
            high = middle
        else:
            low = middle + 1
    return low


def transfer_option(snapshot, new_eta, delayed, extra_shortage, ship, option_id):
    purchase = snapshot["purchase_order"]
    destination = purchase["warehouse"]
    lane = snapshot["lane"]
    source = lane["source"]

    def shortage(projection):
        return sum(row['unmet'] for row in projection[destination])

    arrival = (ship + timedelta(days=lane['lead_days'])).isoformat()
    floor = next(warehouse['floor'] for warehouse in snapshot['warehouses'] if warehouse['id'] == source)
    donor_rows = [row for row in delayed[source] if row['date'] >= ship.isoformat()]
    if not donor_rows or any(row['unmet'] or row['movement_gap'] for row in donor_rows):
        return None
    cap = min(extra_shortage, min(row['stock'] - floor for row in donor_rows))
    if cap <= 0 or not any(row['unmet'] and row['date'] >= arrival for row in delayed[destination]):
        return None

    draft = {'source': source, 'destination': destination, 'sku': purchase['sku'],
             'po_line_id': purchase['id'], 'ship_date': ship.isoformat(), 'arrival_date': arrival}

    def with_quantity(quantity):
        return project(snapshot, new_eta, {**draft, 'quantity': quantity})

    delayed_shortage = shortage(delayed)
    best = shortage(with_quantity(cap))
    if best >= delayed_shortage:
        return None
    quantity = minimum_quantity(cap, lambda quantity: shortage(with_quantity(quantity)) <= best)
    projection = with_quantity(quantity)
    donor_after_dispatch = [row for row in projection[source] if row['date'] >= ship.isoformat()]
    return {'id': option_id, 'projection': projection, 'remaining_shortage': best, 'units_avoided': delayed_shortage - best,
            'draft': {**draft, 'quantity': quantity, 'cost_cents': quantity * lane['unit_cents'],
                      'donor_headroom': min(row['stock'] - floor for row in donor_after_dispatch)}}


def simulate_delay(snapshot, new_eta):
    purchase = snapshot['purchase_order']
    destination = purchase['warehouse']
    original = project(snapshot, purchase["eta"])
    delayed = project(snapshot, new_eta)

    def shortage(projection):
        return sum(row["unmet"] for row in projection[destination])

    original_short = shortage(original)
    delayed_short = shortage(delayed)
    dates = [row["date"] for row, old in zip(delayed[destination], original[destination])
             if row["unmet"] > old["unmet"]]
    result = {
        "original": original, "delayed": delayed, "mitigated": None,
        "original_shortage": original_short, "delayed_shortage": delayed_short,
        "remaining_shortage": delayed_short, "units_avoided": 0, "risk_dates": dates,
        "existing_transfers": [move for move in snapshot["transfers"] if move["po_line_id"] == purchase["id"]],
        "draft": None, "selected_option": None, "options": [],
    }
    if new_eta > snapshot["through"]:
        return {**result, "outcome": "outside_horizon"}
    extra_shortage = max(0, delayed_short - original_short)
    if not extra_shortage:
        outcome = "already_covered" if result["existing_transfers"] and not delayed_short else "no_impact"
        return {**result, "outcome": outcome}
    if not snapshot['lane']:
        return {**result, 'outcome': 'no_feasible_transfer'}

    first = date.fromisoformat(snapshot['as_of'])
    reaction = date.fromisoformat(dates[0]) if dates else first
    timings = [('ship_now', first)]
    if reaction > first:
        timings.append(('ship_at_first_shortage', reaction))
    options = [option for label, ship in timings
               if (option := transfer_option(snapshot, new_eta, delayed, extra_shortage, ship, label))]
    if not options:
        return {**result, 'outcome': 'no_feasible_transfer'}
    options.sort(key=lambda option: (option['remaining_shortage'], option['draft']['cost_cents'], option['draft']['ship_date']))
    return select_option({**result, 'options': options}, options[0])


def promotion_impact(rows, start, end):
    return {
        'missed_units': sum(row['unmet'] for row in rows),
        'promotion_missed_units': sum(row['unmet'] for row in rows if start <= row['date'] <= end),
        'first_shortage': next((row['date'] for row in rows if row['unmet']), None),
    }


def promotion_options(snapshot, promoted, destination, impact, no_action):
    floors = {warehouse['id']: warehouse['floor'] for warehouse in snapshot['warehouses']}
    available_to_reserve = {warehouse['id']: warehouse['opening'] for warehouse in snapshot['warehouses']}
    for transfer in snapshot['transfers']:
        available_to_reserve[transfer['source']] -= transfer['quantity']
    destination_rows = promoted[destination]
    end = date.fromisoformat(snapshot['through'])
    for lane in snapshot['lanes']:
        source = lane['source']
        donor = promoted[source]
        for index, row in enumerate(donor):
            ship = row['date']
            arrival = date.fromisoformat(ship) + timedelta(days=lane['lead_days'])
            if arrival > end:
                break
            arrival_day = arrival.isoformat()
            if not any(day['unmet'] for day in destination_rows if day['date'] >= arrival_day):
                continue
            donor_days = donor[index:]
            if any(day['unmet'] or day['movement_gap'] for day in donor_days):
                continue
            headroom = min(day['stock'] for day in donor_days) - floors[source]
            cap = min(headroom, available_to_reserve[source], no_action['missed_units'])
            if cap <= 0:
                continue
            draft = {'sku': snapshot['sku'], 'source': source, 'destination': destination,
                     'ship_date': ship, 'arrival_date': arrival_day}

            def with_quantity(quantity):
                return impact(project(snapshot, draft={**draft, 'quantity': quantity})[destination])

            best = with_quantity(cap)
            if best['missed_units'] >= no_action['missed_units']:
                continue
            target = (best['promotion_missed_units'], best['missed_units'])

            def reaches_target(quantity):
                trial = with_quantity(quantity)
                return (trial['promotion_missed_units'], trial['missed_units']) <= target

            quantity = minimum_quantity(cap, reaches_target)
            yield ({**draft, 'quantity': quantity, 'cost_cents': quantity * lane['unit_cents'],
                    'donor_floor': floors[source], 'donor_headroom': headroom - quantity}, with_quantity(quantity))


def simulate_promotion(snapshot, destination, start, end, extra_units_per_day):
    def impact(rows):
        return promotion_impact(rows, start, end)

    baseline = impact(project(snapshot)[destination])
    changed = {day: demand + (extra_units_per_day if start <= day <= end else 0)
               for day, demand in snapshot['demand'][destination].items()}
    scenario = {**snapshot, 'demand': {**snapshot['demand'], destination: changed}}
    promoted = project(scenario)
    no_action = impact(promoted[destination])
    options = list(promotion_options(scenario, promoted, destination, impact, no_action)) if no_action['missed_units'] else []
    options.sort(key=lambda option: (option[1]['promotion_missed_units'], option[1]['missed_units'], option[0]['cost_cents'],
                                    -date.fromisoformat(option[0]['ship_date']).toordinal(), option[0]['source']))
    transfer, with_transfer = options[0] if options else (None, None)
    return {'baseline': baseline, 'no_action': no_action, 'with_transfer': with_transfer, 'transfer': transfer,
            'helpful_options': len(options),
            'status': 'transfer_recommended' if transfer else 'no_feasible_transfer' if no_action['missed_units'] else 'covered'}
