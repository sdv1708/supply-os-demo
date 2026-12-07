# Architecture & Engineering Trade-offs

This document explains how **Supply OS** is structured, how its LLM tool contracts and guardrails are designed, and which intentional trade-offs were made to keep the prototype fast, self-contained, and deterministic.

---

## 1. System Architecture

The core design principle is a **strict boundary between language reasoning and operational math/state**:

- The **LLM** interprets messy operator questions and supplier emails, resolves ambiguity, chooses typed tools, and explains outcomes in plain language.
- **Deterministic Python** computes every inventory projection, safety-stock constraint, freight cost, and shortage delta.
- **Transactional SQLite** is the single source of truth shared by the dashboard, inbox, and agent—and **only explicit human approval** can mutate operational orders or send external replies.

```mermaid
flowchart LR
    UI["Web Workspace\n/ (Supply) · /review (ETA Update) · /ops (AI Ops)"] --> API["FastAPI API\napp.py"]
    API --> Router["Model Router & Telemetry\nllm.py · ops.py"]
    API --> Agent["Agent Layer\nchat.py · extraction.py · tool_agent.py"]
    Agent <--> Router
    Agent --> Solver["Deterministic Planning Engine\nplanning.py"]
    Agent --> Ops["Operations & Approval Gate\noperations.py · workflow.py"]
    Ops --> DB[("SQLite Ledger\nstore.py")]
    Solver --> DB
    Router --> DB
    DB --> Evals["Regression Eval Suite\nevals.py · evals/cases.jsonl"]
```

---

## 2. Tool Design & Agent Guardrails

### Conversational Supply Agent (`transferdesk/chat.py`)
The floating chat assistant exposes **10 strict-schema tools** (`strict: True`, `additionalProperties: False`, `parallel_tool_calls: False`) grouped by authority level:

| Authority | Tools | Behavior & Guardrails |
| --- | --- | --- |
| **Read & Resolve** | `resolve_product`, `read_inventory`, `read_supply_orders`, `search_inbox`, `read_email` | Named SKUs override the currently viewed dashboard product. Ambiguous aliases (e.g., `"whey protein"`) halt and ask for clarification. `search_inbox` returns metadata only; the model must call `read_email` before acting on any message. |
| **Simulate (Pure / Isolated)** | `analyze_delay`, `simulate_scenario` | Reads a live SQLite snapshot, runs daily-bucket inventory balance in memory, and persists an immutable scenario record with a SHA-256 `snapshot_key`. Never mutates inventory or creates orders. |
| **Draft (Pending Approval)** | `draft_scenario_transfer`, `draft_dispatch`, `draft_supplier_reply` | Creates a durable pending action bound to a verified scenario, case, or retrieved email ID. Rejects drafts referencing unread emails, unknown cases, or invalid SKUs. |

### Phase-Gated Tool Workflow (`transferdesk/tool_agent.py`, `transferdesk/workflow.py`)
For structured email triage (`/review`), the backend narrows which tools are available at each step using dynamically generated enum constraints (`notice_id`, `match_id`, `option_id`), always including a `request_review` escape hatch:

1. **Extract & Verify (`extraction.py`):** Strict Pydantic JSON Schema (`extra="forbid"`) extracts `intent`, `po_number`, `new_eta`, and a verbatim `evidence` excerpt. Deterministic post-validation (`validate_claim`) checks that the quote appears verbatim in the original email, parses to the exact claimed ISO date, contains no tentative/split-shipment language, and is not in the past. Prompt injections or ungrounded dates downgrade automatically to `needs_review`.
2. **Match → Simulate → Draft:** Each phase binds to the prior verified ID. If the model selects a transfer option that violates the configured service/cost priority, the backend blocks the draft and routes to `needs_review` (`policy_review`).

### Safe ERP Writeback & Preview Semantics (`transferdesk/operations.py`)
- **Preview before commit:** When an unapproved supplier delay email is analyzed, the main Supply chart stays on the current ERP baseline and overlays a **dashed amber preview line**. Only after approval does the main projection commit to the revised ETA + transfer.
- **Atomic & idempotent approvals:** `approve_action` runs inside `BEGIN IMMEDIATE` transactions. Replaying an approval returns the original receipt (`TO-1001`, `MAIL-1001`) without creating duplicate orders.
- **Optimistic concurrency:** Every promotion draft records a SHA-256 `snapshot_key` over stock, demand, POs, and existing transfers; delay proposals record `plan.version`. If underlying inventory changes before approval, the backend returns **`409 Conflict`** and creates no order.

---

## 3. Model Selection, Routing & Observability

- **Provider & task routing (`transferdesk/llm.py`):** Single **LLM Gateway** module owning a pooled `httpx.Client` (`post_json` adapter seam), strict scheme/hostname URL validation (blocking host-spoofing and non-HTTP schemes), and typed `complete() -> LLMResponse(message, meta)` responses so call metadata never leaks via ambient `ContextVar` state. Defaults to `gpt-6-luna` via an OpenAI-compatible HTTP client; setting `LLM_BASE_URL` switches cleanly to OpenRouter, DeepSeek, Gemini OpenAI-compatible endpoints, or local self-hosted vLLM/Ollama servers (automatically omitting OpenAI-specific parameters like `store: False` on non-OpenAI hosts, and setting `reasoning_effort: "none"` for `gpt-6-*` chat-completions tool calls). `EXTRACTION_MODEL` and `AGENT_MODEL` allow splitting fast structured extraction from multi-step agent reasoning.
- **Off-UI observability (`transferdesk/ops.py`, `/ops`):** Technical traces are kept off the operator workspace (`/`) and surfaced in a dedicated **AI Ops** view (`/ops`, `/ops/telemetry`) tracking full-history latency (p50/p95), token usage, estimated cost, exact tool invocations (`tool:simulate_scenario`, `tool:draft_dispatch`, etc.), SQLite `json_each`-aggregated guardrail blocks, and approved ERP writes.
- **HTTP & input hardening (`transferdesk/app.py`, `static/shared.js`):** Strict `extra="forbid"` Pydantic request schemas, 32-char hex ID path validation, security headers middleware (`CSP` with `script-src 'self'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Permissions-Policy`), and a shared ES utility module (`static/shared.js`) enforcing HTML escaping and safe JSON error handling across all views.
- **Feedback → Eval loop:** Operator verdicts logged via `POST /ops/feedback` snapshot the underlying case/scenario and export directly as newline-delimited JSON (`/ops/feedback.jsonl`) for regression testing.

---

## 4. Evaluation & Verification Pipeline (`transferdesk/evals.py`)

`evals/cases.jsonl` contains **24 golden cases** (16 email extraction & guardrail cases + 8 promotion/catalog/concurrency cases) covering:
- Standard, European, and ISO date formats, plus quoted reply chains.
- Safe abstention on relative dates (*"next Friday"*), tentative wording, ambiguous date ranges, split shipments, multi-PO emails, unmatched POs, and past dates.
- **Adversarial prompt-injection attempts** embedded inside supplier emails and unrelated invoices.
- Promotion what-if math, late-lane infeasibility, SKU alias disambiguation, and stale-plan `409` rejection.

The harness enforces a hard **`0` false-positive ERP proposal** invariant and generates a Markdown scorecard (`evals/report.md`) comparing accuracy, latency (p50/p95), and token cost across `local rules` and live LLM models:

```powershell
python -m transferdesk.evals --models local,gpt-6-luna --report evals/report.md
```

---

## 5. Intentional Prototype Trade-offs

To keep the demo runnable in seconds with four Python dependencies (`fastapi`, `pydantic`, `httpx`, `uvicorn`) and zero external infrastructure, several deliberate simplifications were made:

| Area | Prototype Choice | Production Evolution |
| --- | --- | --- |
| **Storage & Concurrency** | Single-file SQLite (WAL mode) with `BEGIN IMMEDIATE` transactions and `plan.version` / `snapshot_key` checks. | Multi-tenant PostgreSQL with row-level tenant isolation, versioned planning snapshots, and outbox-pattern event delivery. |
| **Optimization Engine** | Deterministic daily-bucket simulator with binary search over single-lane transfers and fixed safety floors. | Multi-echelon network optimization (MILP / CP-SAT) handling MOQs, batch sizes, BOMs, co-manufacturer capacity, and multi-lane freight tiers. |
| **Demand Baseline** | Static seeded 14-day daily demand per SKU/warehouse; promotion uplift simulated in memory without mutating baseline. | Automated time-series backtesting & model selection per SKU/channel with a separate collaborative S&OP override layer. |
| **External Integrations** | Seeded local supplier mailbox, mock ERP ledger, and local demo outbox. | OAuth Gmail/Outlook ingestion, NetSuite/ERP connectors with durable workflow retries (Temporal/Hatchet), reconciliation on write timeouts, and audit trails. |
| **Observability** | Lightweight SQLite `llm_telemetry` table + `/ops` dashboard + JSONL feedback export. | OpenTelemetry spans exported to Langfuse / Arize AX with prompt versioning, online quality monitors, and PagerDuty alerting. |
| **Frontend** | Zero-build vanilla HTML/CSS/ES modules with inline SVG gradient charts. | Componentized Vue 3 / TypeScript / Tailwind frontend with virtualized planning grids and real-time WebSocket updates. |
