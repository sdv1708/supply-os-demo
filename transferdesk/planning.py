from collections import defaultdict
from datetime import date, timedelta


def project(snapshot, eta, draft=None):
    purchase = snapshot["purchase_order"]
    first = date.fromisoformat(snapshot["as_of"])
    last = date.fromisoformat(snapshot["through"])
    movements = defaultdict(int)
    movements[(purchase["warehouse"], eta)] += purchase["quantity"]
    transfers = snapshot["transfers"] + ([draft] if draft else [])
    for transfer in transfers:
        movements[(transfer["source"], transfer["ship_date"])] -= transfer["quantity"]
        movements[(transfer["destination"], transfer["arrival_date"])] += transfer["quantity"]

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
            rows.append({"date": day, "stock": stock, "unmet": unmet, "movement_gap": max(0, -available)})
        series[warehouse_id] = rows
    return series


def simulate_delay(snapshot, new_eta):
    purchase = snapshot["purchase_order"]
    destination = purchase["warehouse"]
    lane = snapshot["lane"]
    source = lane["source"]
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
        "draft": None,
    }
    if new_eta > snapshot["through"]:
        return {**result, "outcome": "outside_horizon"}
    extra_shortage = max(0, delayed_short - original_short)
    if not extra_shortage:
        outcome = "already_covered" if result["existing_transfers"] and not delayed_short else "no_impact"
        return {**result, "outcome": outcome}

    ship = date.fromisoformat(snapshot["as_of"])
    arrival = (ship + timedelta(days=lane["lead_days"])).isoformat()
    floor = next(warehouse["floor"] for warehouse in snapshot["warehouses"] if warehouse["id"] == source)
    donor_rows = delayed[source]
    donor_can_serve = all(row["unmet"] == 0 and row["movement_gap"] == 0 for row in donor_rows)
    donor_headroom = min(row["stock"] - floor for row in donor_rows) if donor_can_serve else 0
    cap = min(extra_shortage, max(0, donor_headroom))
    if not cap or not any(row["unmet"] and row["date"] >= arrival for row in delayed[destination]):
        return {**result, "outcome": "no_feasible_transfer"}

    draft = {
        "source": source, "destination": destination, "sku": purchase["sku"],
        "po_line_id": purchase["id"], "ship_date": ship.isoformat(), "arrival_date": arrival,
    }

    def with_quantity(quantity):
        return project(snapshot, new_eta, {**draft, "quantity": quantity})

    best = shortage(with_quantity(cap))
    if best >= delayed_short:
        return {**result, "outcome": "no_feasible_transfer"}
    low, high = 1, cap
    while low < high:
        middle = (low + high) // 2
        if shortage(with_quantity(middle)) <= best:
            high = middle
        else:
            low = middle + 1
    mitigated = with_quantity(low)
    return {
        **result, "outcome": "transfer_ready", "mitigated": mitigated,
        "units_avoided": delayed_short - best, "remaining_shortage": best,
        "draft": {**draft, "quantity": low, "cost_cents": low * lane["unit_cents"],
                  "donor_headroom": min(row["stock"] - floor for row in mitigated[source])},
    }
