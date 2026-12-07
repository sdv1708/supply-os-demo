# Supply OS Domain Model & Architectural Context

This file pins down the ubiquitous domain language and module seams for **Supply OS** (`transferdesk/`).

## Domain Glossary

- **Purchase Order (PO):** An open inbound supplier order line (`purchase_orders` table) with SKU, destination warehouse, quantity, and ERP `eta`.
- **Supplier Notice:** An untrusted incoming supplier email (`supplier_mail` or pasted into `/review`) reporting a possible arrival date change.
- **Claim:** Structured extraction output (`extraction.Claim`) containing `intent` (`eta_update`, `needs_review`, `unrelated`), `po_number`, `new_eta`, and a verbatim `evidence` excerpt validated deterministically against the source notice.
- **Case:** A durable triage record (`cases` table) tying a `Supplier Notice` to its validated `Claim`, matched `Purchase Order`, simulation result, optional `Proposal`, and audit trace.
- **Planning Snapshot:** An immutable point-in-time read of `plan`, `warehouses` / `sku_stock`, `demand`, `purchase_orders`, `transfers`, and `lanes` for one SKU, hashed into a SHA-256 `snapshot_key` for optimistic concurrency.
- **Projection:** Daily end-of-day stock, demand, inbound supply (`po_supply`, `to_supply`), and `unmet` shortage series computed deterministically by `planning.project`.
- **Transfer Option:** A feasible internal warehouse-to-warehouse transfer (`ship_now`, `ship_at_first_shortage`, or promotion-window ship date) sized via binary search while respecting donor safety-stock floors and lane lead times.
- **Proposal:** A version-pinned (`plan_version`, `revision`) pending transfer draft created for a `Case` (`proposals` table). Becomes `stale` if `plan.version` advances before human approval.
- **Promotion Scenario:** An isolated what-if demand uplift simulation (`promotion_scenarios` table) pinned to its `snapshot_key`. Never mutates baseline demand or schedules orders until drafted and approved.
- **Pending Action:** A durable chat-originated approval item (`chat_actions` table) of kind `dispatch`, `promotion_transfer`, or `email`. Only explicit human approval commits it to `transfers`, `dispatches`, or `supplier_outbox` and records an idempotent **Approval Receipt**.
- **Telemetry Span:** One recorded LLM invocation (`llm_telemetry` table) capturing `provider`, `model`, `latency_ms`, token counts, estimated cost, and outcome.

## Deep Modules & Seams

| Module | File | Responsibility & Seam |
| --- | --- | --- |
| **LLM Gateway** | `transferdesk/llm.py` | Single seam for model routing, URL/scheme validation, pooled `httpx.Client` transport (`post_json`), and typed `complete() -> LLMResponse(message, meta)`. |
| **Notice Extraction** | `transferdesk/extraction.py` | Strips quoted threads, runs local-rule or schema-constrained LLM extraction, and enforces verbatim evidence/date grounding (`validate_claim`). |
| **Deterministic Planning Engine** | `transferdesk/planning.py` | Pure inventory projection (`project`), fast binary-search delay/promotion optimization (`simulate_delay`, `simulate_promotion`), and `simulation_summary`. |
| **Ledger Store** | `transferdesk/store.py` | SQLite WAL schema, indexes, cached fixture seeding, `planning_snapshot`, `snapshot_for`, and monotonic ID sequencing (`next_sequence_id`). |
| **Operations Ledger** | `transferdesk/operations.py` | Catalog alias resolution, inventory/desk snapshots, supplier inbox/outbox, promotion orchestration, and atomic `BEGIN IMMEDIATE` approvals. |
| **Case Workflow** | `transferdesk/workflow.py` | End-to-end `/review` case ingestion, PO matching, phase-gated tool execution (`tool_agent.py`), and proposal approval. |
| **Conversational Supply Agent** | `transferdesk/chat.py` | 10-tool chat loop with turn concurrency locking, reference grounding, and guaranteed terminal turn-state finalization. |
| **Observability & Feedback** | `transferdesk/ops.py` | Telemetry recording, full-history SQL/Python metric aggregation, SQLite `json_each` rejected-tool counting, and JSONL feedback export. |
| **HTTP Transport** | `transferdesk/app.py` | FastAPI route adapter with HTTP security headers, `extra='forbid'` request schemas, strict hex ID validation, and lifespan cleanup. |
| **Frontend Primitives** | `static/shared.js` | Shared DOM, HTML-escaping, formatting, storage, and resilient JSON HTTP client used by `workspace.js`, `app.js`, and `ops.js`. |
