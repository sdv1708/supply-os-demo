# Transfer Desk

Turn a supplier delay email into a reviewable warehouse transfer. The workbench shows the quoted ETA, affected purchase order, projected shortage, and the transfer that would mitigate it. Approval creates one mock ERP order and feeds its scheduled movements into future projections.

## Run locally

```powershell
python -m pip install -r requirements.txt
python -m uvicorn transferdesk.app:app
```

Open [the local workspace](http://127.0.0.1:8000/). The app creates `var/desk.sqlite3` from the planning fixture on first launch. Set `TRANSFER_DESK_DB` to a different file path for a clean run and restart the server. The API schema is available at [the local API docs](http://127.0.0.1:8000/docs).

### Live model

Pass `OPENAI_API_KEY` in the server process environment to enable structured LLM extraction. `LLM_MODEL` defaults to `gpt-4.1-mini`. Live extraction sends the pasted message to the configured OpenAI model. With no key, the UI shows **Local parser** and uses conservative text rules for common single-PO arrival updates. Both modes use the same validation, simulation, and approval path.

### Demo

1. Load the example and analyze it. The arrival moves from Dec 6 to Dec 13. The receiving warehouse misses 90 units of on-time demand without a transfer.
2. Approve the 90-unit transfer. The decision shows the mock ERP ID, and the run trace records the write.
3. Paste a separate follow-up such as `Confirming that purchase order 2724 is scheduled to arrive on 13 December 2026.` The existing transfer already covers the delay.
4. Try `Our shipment may be delayed until next Friday.` The case goes to review.

## Verification

```powershell
python -m unittest discover -s checks -v
```

The checks run with temporary databases and a local or simulated provider response. They cover analysis through approval, input phrasing, conflicting evidence, stale review, idempotent approval, and how approved movements change the next plan. [Read the design decisions in SPEC.md](SPEC.md).
