from collections import defaultdict
from datetime import date, timedelta
from functools import lru_cache


@lru_cache(maxsize=64)
def horizon_days(as_of: str, through: str) -> tuple[str, ...]:
    first = date.fromisoformat(as_of)
    last = date.fromisoformat(through)
    return tuple((first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1))


def project(snapshot, eta=None, draft=None):
    purchase = snapshot.get('purchase_order')
    days = horizon_days(snapshot['as_of'], snapshot['through'])
    movements = defaultdict(int)
    inbound_po = defaultdict(int)
    inbound_to = defaultdict(int)
    for inbound in snapshot.get('purchase_orders', [purchase] if purchase else []):
        arrival = eta if eta and purchase and inbound['id'] == purchase['id'] else inbound['eta']
        key = (inbound['warehouse'], arrival)
        movements[key] += inbound['quantity']
        inbound_po[key] += inbound['quantity']
    transfers = snapshot['transfers']
    if draft:
        transfers = [*transfers, draft]
    for transfer in transfers:
        movements[(transfer['source'], transfer['ship_date'])] -= transfer['quantity']
        dest_key = (transfer['destination'], transfer['arrival_date'])
        movements[dest_key] += transfer['quantity']
        inbound_to[dest_key] += transfer['quantity']

    series = {}
    for warehouse in snapshot['warehouses']:
        warehouse_id = warehouse['id']
        stock = warehouse['opening']
        wh_demand = snapshot['demand'][warehouse_id]
        rows = []
        for day in days:
            key = (warehouse_id, day)
            available = stock + movements[key]
            demand = wh_demand[day]
            unmet = demand - available if available > 0 else demand
            if unmet < 0:
                unmet = 0
            stock = available - demand
            if stock < 0:
                stock = 0
            po_in = inbound_po[key]
            to_in = inbound_to[key]
            rows.append({
                'date': day,
                'stock': stock,
                'demand': demand,
                'supply': po_in + to_in,
                'po_supply': po_in,
                'to_supply': to_in,
                'unmet': unmet,
                'movement_gap': -available if available < 0 else 0,
            })
        series[warehouse_id] = rows
    return series


def _destination_context(snapshot, destination, eta=None):
    """Pre-extract integer arrays for fast single-warehouse shortage probes during binary search."""
    purchase = snapshot.get('purchase_order')
    days = horizon_days(snapshot['as_of'], snapshot['through'])
    day_index = {day: idx for idx, day in enumerate(days)}
    base_movements = [0] * len(days)
    for inbound in snapshot.get('purchase_orders', [purchase] if purchase else []):
        if inbound['warehouse'] != destination:
            continue
        arrival = eta if eta and purchase and inbound['id'] == purchase['id'] else inbound['eta']
        idx = day_index.get(arrival)
        if idx is not None:
            base_movements[idx] += inbound['quantity']
    for transfer in snapshot['transfers']:
        if transfer['source'] == destination:
            idx = day_index.get(transfer['ship_date'])
            if idx is not None:
                base_movements[idx] -= transfer['quantity']
        if transfer['destination'] == destination:
            idx = day_index.get(transfer['arrival_date'])
            if idx is not None:
                base_movements[idx] += transfer['quantity']
    wh_demand = snapshot['demand'][destination]
    demands = [wh_demand[day] for day in days]
    opening = next(w['opening'] for w in snapshot['warehouses'] if w['id'] == destination)
    return days, day_index, opening, base_movements, demands


def _eval_destination_shortage(opening, base_movements, demands, arrival_idx, quantity):
    stock = opening
    total_unmet = 0
    for idx in range(len(demands)):
        available = stock + base_movements[idx] + (quantity if idx == arrival_idx else 0)
        demand = demands[idx]
        if available > 0:
            if demand > available:
                total_unmet += demand - available
                stock = 0
            else:
                stock = available - demand
        else:
            total_unmet += demand
            stock = 0
    return total_unmet


def _eval_promotion_impact(days, opening, base_movements, demands, arrival_idx, quantity, start_idx, end_idx):
    stock = opening
    total_unmet = 0
    promo_unmet = 0
    first_shortage = None
    for idx in range(len(demands)):
        available = stock + base_movements[idx] + (quantity if idx == arrival_idx else 0)
        demand = demands[idx]
        if available > 0:
            if demand > available:
                unmet = demand - available
                stock = 0
            else:
                unmet = 0
                stock = available - demand
        else:
            unmet = demand
            stock = 0
        if unmet:
            total_unmet += unmet
            if start_idx <= idx <= end_idx:
                promo_unmet += unmet
            if first_shortage is None:
                first_shortage = days[idx]
    return {
        'missed_units': total_unmet,
        'promotion_missed_units': promo_unmet,
        'first_shortage': first_shortage,
    }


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


def transfer_option(snapshot, new_eta, delayed, extra_shortage, ship, option_id, *, dest_ctx=None):
    purchase = snapshot['purchase_order']
    destination = purchase['warehouse']
    lane = snapshot['lane']
    source = lane['source']

    arrival = (ship + timedelta(days=lane['lead_days'])).isoformat()
    floor = next(warehouse['floor'] for warehouse in snapshot['warehouses'] if warehouse['id'] == source)
    ship_iso = ship.isoformat()
    donor_rows = [row for row in delayed[source] if row['date'] >= ship_iso]
    if not donor_rows or any(row['unmet'] or row['movement_gap'] for row in donor_rows):
        return None
    cap = min(extra_shortage, min(row['stock'] - floor for row in donor_rows))
    if cap <= 0 or not any(row['unmet'] and row['date'] >= arrival for row in delayed[destination]):
        return None

    draft = {'source': source, 'destination': destination, 'sku': purchase['sku'],
             'po_line_id': purchase['id'], 'ship_date': ship_iso, 'arrival_date': arrival}

    if dest_ctx is None:
        dest_ctx = _destination_context(snapshot, destination, new_eta)
    _, day_index, opening, base_movements, demands = dest_ctx
    arrival_idx = day_index.get(arrival)
    if arrival_idx is None:
        return None

    delayed_shortage = sum(row['unmet'] for row in delayed[destination])
    best = _eval_destination_shortage(opening, base_movements, demands, arrival_idx, cap)
    if best >= delayed_shortage:
        return None
    quantity = minimum_quantity(
        cap,
        lambda qty: _eval_destination_shortage(opening, base_movements, demands, arrival_idx, qty) <= best,
    )
    projection = project(snapshot, new_eta, {**draft, 'quantity': quantity})
    donor_after_dispatch = [row for row in projection[source] if row['date'] >= ship_iso]
    return {
        'id': option_id,
        'projection': projection,
        'remaining_shortage': best,
        'units_avoided': delayed_shortage - best,
        'draft': {
            **draft,
            'quantity': quantity,
            'cost_cents': quantity * lane['unit_cents'],
            'donor_headroom': min(row['stock'] - floor for row in donor_after_dispatch),
        },
    }


def simulate_delay(snapshot, new_eta):
    purchase = snapshot['purchase_order']
    destination = purchase['warehouse']
    original = project(snapshot, purchase['eta'])
    delayed = project(snapshot, new_eta)

    original_short = sum(row['unmet'] for row in original[destination])
    delayed_short = sum(row['unmet'] for row in delayed[destination])
    dates = [row['date'] for row, old in zip(delayed[destination], original[destination])
             if row['unmet'] > old['unmet']]
    result = {
        'original': original, 'delayed': delayed, 'mitigated': None,
        'original_shortage': original_short, 'delayed_shortage': delayed_short,
        'remaining_shortage': delayed_short, 'units_avoided': 0, 'risk_dates': dates,
        'existing_transfers': [move for move in snapshot['transfers'] if move['po_line_id'] == purchase['id']],
        'draft': None, 'selected_option': None, 'options': [],
    }
    if new_eta > snapshot['through']:
        return {**result, 'outcome': 'outside_horizon'}
    extra_shortage = max(0, delayed_short - original_short)
    if not extra_shortage:
        outcome = 'already_covered' if result['existing_transfers'] and not delayed_short else 'no_impact'
        return {**result, 'outcome': outcome}
    if not snapshot['lane']:
        return {**result, 'outcome': 'no_feasible_transfer'}

    first = date.fromisoformat(snapshot['as_of'])
    reaction = date.fromisoformat(dates[0]) if dates else first
    timings = [('ship_now', first)]
    if reaction > first:
        timings.append(('ship_at_first_shortage', reaction))
    dest_ctx = _destination_context(snapshot, destination, new_eta)
    options = [option for label, ship in timings
               if (option := transfer_option(snapshot, new_eta, delayed, extra_shortage, ship, label, dest_ctx=dest_ctx))]
    if not options:
        return {**result, 'outcome': 'no_feasible_transfer'}
    options.sort(key=lambda option: (option['remaining_shortage'], option['draft']['cost_cents'], option['draft']['ship_date']))
    return select_option({**result, 'options': options}, options[0])


def simulation_summary(result):
    return {
        'outcome': result['outcome'], 'existing_transfer_ids': [item['id'] for item in result['existing_transfers']],
        'keep_plan': {'unmet_units': result['delayed_shortage'], 'freight_cents': 0},
        'options': [{'id': option['id'], 'unmet_units': option['remaining_shortage'], **option['draft']}
                    for option in result['options']],
    }


def promotion_impact(rows, start, end):
    return {
        'missed_units': sum(row['unmet'] for row in rows),
        'promotion_missed_units': sum(row['unmet'] for row in rows if start <= row['date'] <= end),
        'first_shortage': next((row['date'] for row in rows if row['unmet']), None),
    }


def promotion_options(snapshot, promoted, destination, start, end, no_action):
    floors = {warehouse['id']: warehouse['floor'] for warehouse in snapshot['warehouses']}
    available_to_reserve = {warehouse['id']: warehouse['opening'] for warehouse in snapshot['warehouses']}
    for transfer in snapshot['transfers']:
        available_to_reserve[transfer['source']] -= transfer['quantity']
    destination_rows = promoted[destination]
    days, day_index, opening, base_movements, demands = _destination_context(snapshot, destination)
    start_idx = day_index[start]
    end_idx = day_index[end]
    horizon_len = len(days)

    # Precompute suffix has-unmet array for O(1) arrival usefulness checks.
    has_unmet_from = [False] * horizon_len
    seen_unmet = False
    for idx in range(horizon_len - 1, -1, -1):
        if destination_rows[idx]['unmet']:
            seen_unmet = True
        has_unmet_from[idx] = seen_unmet

    for lane in snapshot['lanes']:
        source = lane['source']
        lead_days = lane['lead_days']
        donor = promoted[source]
        # Precompute suffix donor feasibility and minimum stock in O(horizon_len).
        donor_ok_from = [False] * horizon_len
        donor_min_stock = [0] * horizon_len
        ok = True
        min_stock = None
        for idx in range(horizon_len - 1, -1, -1):
            row = donor[idx]
            if row['unmet'] or row['movement_gap']:
                ok = False
            min_stock = row['stock'] if min_stock is None else min(min_stock, row['stock'])
            donor_ok_from[idx] = ok
            donor_min_stock[idx] = min_stock

        for index in range(horizon_len):
            arrival_idx = index + lead_days
            if arrival_idx >= horizon_len:
                break
            if not has_unmet_from[arrival_idx] or not donor_ok_from[index]:
                continue
            headroom = donor_min_stock[index] - floors[source]
            cap = min(headroom, available_to_reserve[source], no_action['missed_units'])
            if cap <= 0:
                continue

            best = _eval_promotion_impact(days, opening, base_movements, demands, arrival_idx, cap, start_idx, end_idx)
            if best['missed_units'] >= no_action['missed_units']:
                continue
            target = (best['promotion_missed_units'], best['missed_units'])

            def reaches_target(quantity, _a=arrival_idx, _t=target):
                trial = _eval_promotion_impact(days, opening, base_movements, demands, _a, quantity, start_idx, end_idx)
                return (trial['promotion_missed_units'], trial['missed_units']) <= _t

            quantity = minimum_quantity(cap, reaches_target)
            final_impact = _eval_promotion_impact(days, opening, base_movements, demands, arrival_idx, quantity, start_idx, end_idx)
            draft = {
                'sku': snapshot['sku'],
                'source': source,
                'destination': destination,
                'ship_date': days[index],
                'arrival_date': days[arrival_idx],
                'quantity': quantity,
                'cost_cents': quantity * lane['unit_cents'],
                'donor_floor': floors[source],
                'donor_headroom': headroom - quantity,
            }
            yield draft, final_impact


def simulate_promotion(snapshot, destination, start, end, extra_units_per_day):
    baseline = promotion_impact(project(snapshot)[destination], start, end)
    changed = {day: demand + (extra_units_per_day if start <= day <= end else 0)
               for day, demand in snapshot['demand'][destination].items()}
    scenario = {**snapshot, 'demand': {**snapshot['demand'], destination: changed}}
    promoted = project(scenario)
    no_action = promotion_impact(promoted[destination], start, end)
    options = list(promotion_options(scenario, promoted, destination, start, end, no_action)) if no_action['missed_units'] else []
    options.sort(key=lambda option: (
        option[1]['promotion_missed_units'],
        option[1]['missed_units'],
        option[0]['cost_cents'],
        -date.fromisoformat(option[0]['ship_date']).toordinal(),
        option[0]['source'],
    ))
    transfer, with_transfer = options[0] if options else (None, None)
    return {
        'baseline': baseline,
        'no_action': no_action,
        'with_transfer': with_transfer,
        'transfer': transfer,
        'helpful_options': len(options),
        'status': 'transfer_recommended' if transfer else 'no_feasible_transfer' if no_action['missed_units'] else 'covered',
    }
