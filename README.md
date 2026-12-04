# Transfer Desk

Turn a supplier delay email into a reviewable warehouse transfer. The workbench compares keeping the plan, moving stock now, and waiting until the shortage begins when that later move can still help. It shows how much demand each option leaves uncovered and its freight cost. Approval creates one mock ERP order and feeds its scheduled movements into future projections.

## Run locally

```powershell
python -m pip install -r requirements.txt
python -m uvicorn transferdesk.app:app
```

Open [the local workspace](http://127.0.0.1:8000/). The app creates `var/desk.sqlite3` from the planning fixture on first launch. Set `TRANSFER_DESK_DB` to a different file path for a clean run and restart the server. The API schema is available at [the local API docs](http://127.0.0.1:8000/docs).

### Live model

Pass `OPENAI_API_KEY` in the server process environment to enable the live agent. `LLM_MODEL` defaults to `gpt-4.1-mini`. The model extracts the claim, calls `match_purchase_order` and `simulate_delay`, then calls `draft_transfer`, `keep_current_plan`, or `request_review` as appropriate. The app binds tool arguments to the current case and validates the selected option against the service and cost policy. Only the human approval endpoint writes a transfer. Live extraction sends the pasted message to OpenAI. With no key, **Local parser** mode uses conservative rules and calls the same planning functions from application code.

### Demo

1. Load the example and analyze it. The arrival moves from Dec 6 to Dec 13. The receiving warehouse misses 90 units of on-time demand without a transfer.
2. Approve the 90-unit transfer. The decision shows the mock ERP ID, and the run trace records the write.
3. Paste a separate follow-up such as `Confirming that purchase order 2724 is scheduled to arrive on 13 December 2026.` The existing transfer already covers the delay.
4. Try `Our shipment may be delayed until next Friday.` The case goes to review.

## Verification

```powershell
python -m unittest discover -s checks -v
```

The checks run with temporary databases and local or simulated provider responses. They cover option comparison, model-issued tools, invalid references, review, stale proposals, idempotent approval, and how approved movements change the next plan. [Read the design decisions in SPEC.md](SPEC.md).
