# Transfer Desk

Transfer Desk is a supply operations workspace. A dashboard reads current stock, reservations, and in-transit transfers from SQLite, and plots projected inventory for four sample SKUs. The **Supply agent** opens in a floating chat panel. It searches the supplier inbox, reads source messages, checks inventory and delay scenarios, and prepares actions for review. Approved dispatches post to the mock ERP and change inventory. Approved replies are written to the demo outbox.

The product catalog, open purchase orders, transfer orders, and inventory balances all come from SQLite. Chat resolves named products or aliases before looking up current order data. A named SKU takes priority over the product shown on the dashboard. Open supply orders show inbound quantities, destinations, and ETAs, with scheduled and in-transit transfers distinguished from supplier purchase orders.

## Run locally

```powershell
python -m pip install -r requirements.txt
python -m uvicorn transferdesk.app:app
```

Open [the local workspace](http://127.0.0.1:8000/). The app creates `var/desk.sqlite3` from the planning fixture on first launch. Set `TRANSFER_DESK_DB` to a different file path for a clean run and restart the server. The API schema is available at [the local API docs](http://127.0.0.1:8000/docs).

### Live model

Pass `OPENAI_API_KEY` in the server process environment to enable chat. `LLM_MODEL` defaults to `gpt-4.1-mini`. The configured model receives the conversation and evidence retrieved for the request. The dashboard and inbox are usable without a model key. The legacy email analyzer remains available from **Supplier inbox → Manual email review**, with local parsing available without a key.

The workspace defaults to a seeded supplier mailbox, a mock ERP, and a local outbox. It reads live changes to those local records. A real warehouse or email system would require a connector.

## Promotion what-if demo

1. Open **Supply agent** and choose **Test a promotion**. The example asks about 50 extra creatine units per day at East Coast DC from December 12 through 14, 2026. On a fresh workspace, the comparison shows 27 units short during the promotion without action and zero with the recommended transfer. There are still 72 units of unmet demand through December 17. The recommended move is 36 units from West Coast DC, arriving December 14 for $72 in freight.
2. Ask **“What if it’s only 10 extra units per day instead?”**. The agent keeps the product, warehouses, and dates and simulates the smaller promotion. On clean data, it needs no transfer.
3. On the original comparison click **Prepare transfer**, then **Approve transfer**. The mock ERP schedules one TO, reserves 36 units at West Coast DC, and displays the order in **Open supply orders**. If the plan or its inputs changed after the simulation, rerun it to obtain a fresh recommendation.

The focused replay in `checks/test_workspace.py` covers changed demand, wrong-product ambiguity, unavailable lanes, donor safety stock, stale approval, and duplicate approval. It uses isolated databases and scripted model tool calls.

### Demo

1. Open **Supply agent**, then click **Check a supplier delay**. The agent finds the latest PO 2724 email, cites it, and can draft a 90-unit dispatch. Until approval, inventory stays unchanged.
2. Click **Approve dispatch**. The West Coast warehouse loses 90 on-hand units and the East Coast warehouse gains 90 units in transit. A previously reserved transfer already reduced Available, so dispatch clears the reservation and leaves Available steady.
3. In the same conversation ask **“Can you reply to that email confirming we received the update?”**. Check the recipient and copy, then click **Approve send**. The receipt appears in **Supplier inbox → Demo outbox**.
4. Ask **“Now what does inventory look like?”** to check the updated state. Select another product to inspect its forecast and warehouse balances. Tool timing remains available through the diagnostic API.

## Verification

```powershell
python -m unittest discover -s checks -v
```

The checks run with temporary databases and local or simulated provider responses. They cover mail retrieval, contextual follow-ups, inventory changes after dispatch, idempotent approvals, and the transfer simulation. [Read the design decisions in SPEC.md](SPEC.md).
