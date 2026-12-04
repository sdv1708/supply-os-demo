# Supply OS — AI Supply-Chain Planning & Execution Prototype

An end-to-end prototype exploring how an AI supply-chain assistant can interpret planner questions and supplier emails, invoke deterministic inventory/transfer solvers, and execute human-approved actions against a shared operational ledger.

Built as a focused engineering study inspired by SphereCast's omnichannel CPG planning and exception-handling workflows. For a deep dive into tool design, guardrails, observability, evals, and demo-vs-production trade-offs, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

---

## What It Demonstrates

1. **Unified Supply Workspace (`/`):**
   - Live SQLite-backed inventory across 4 seeded CPG SKUs (`WHEY-VAN`, `WHEY-CHO`, `CREA-UNI`, `HYD-CIT`) and two distribution centers (`East Coast DC`, `West Coast DC`).
   - 5-column KPI strip (`Current stock`, `Available`, `Reserved`, `Avg. demand`, `Coverage w/ inbound`), safety-stock threshold rail, gradient-filled SVG inventory projection chart, and paginated daily `Available / Demand / Supply / Shortage` grid.
2. **Conversational Supply Agent (Floating Chat):**
   - **Promotion what-if planning:** Resolves named products over the active dashboard selection, runs a deterministic solver (`simulate_scenario`) respecting lane lead times and donor safety-stock floors, retains context across follow-ups (`+50/day` → `+10/day`), and drafts version-pinned transfer orders for one-click approval.
   - **Supplier delay triage & reply drafting:** Searches the supplier inbox, reads source emails, previews unapproved ETA delays as a dashed overlay on the Supply chart (without mutating the live plan), drafts mitigation dispatches, and composes replies bound to the retrieved sender.
3. **Structured ETA Review (`/review`):**
   - Side-by-side **`Original mail` | `Extracted Data`** view using strict JSON-schema extraction + deterministic verbatim quote/date validation, 3-series impact comparison (`Original ETA`, `Revised ETA`, `With transfer`), and top-right one-click approval.
4. **AI Ops, Multi-Model Routing & Eval Pipeline (`/ops` & `evals/`):**
   - Separate engineering observability dashboard tracking live latency (p50/p95), token usage, exact tool invocations, guardrail blocks, approved ERP writes, and operator feedback export (`feedback.jsonl`).
   - OpenAI-compatible provider router (`LLM_BASE_URL`, `EXTRACTION_MODEL`, `AGENT_MODEL`) supporting OpenAI, OpenRouter, DeepSeek, Gemini, or self-hosted vLLM/Ollama.
   - 24-case golden evaluation suite (`evals/cases.jsonl`) covering date formats, ambiguous/tentative/split-shipment abstention, prompt injection resistance, SKU disambiguation, and stale-plan `409` protection.

---

## Repository Structure

```text
├── README.md                  # Overview, quickstart, and public research sources
├── ARCHITECTURE.md            # System architecture, tool design, guardrails & trade-offs
├── requirements.txt           # FastAPI, Pydantic, httpx, uvicorn
├── .env.example               # Model & provider configuration template
├── transferdesk/
│   ├── app.py                 # FastAPI routes and static UI serving
│   ├── chat.py                # 10-tool conversational Supply Agent loop
│   ├── extraction.py          # Strict-schema email extraction + verbatim quote validation
│   ├── llm.py                 # Multi-provider & task-based model router + pricing/telemetry context
│   ├── operations.py          # Inventory ledger, catalog resolution, mailbox/outbox, atomic approvals
│   ├── ops.py                 # Telemetry aggregation, guardrail metrics & feedback JSONL export
│   ├── planning.py            # Deterministic daily-bucket projection & transfer optimizer
│   ├── store.py               # SQLite schema, WAL setup, and fixture seeding
│   ├── tool_agent.py          # Phase-gated enum-constrained tool agent for /review
│   ├── workflow.py            # Case ingestion, snapshot binding, and proposal approval
│   └── evals.py               # Golden evaluation harness and Markdown scorecard generator
├── static/
│   ├── workspace.{html,css,js}# Main Supply workspace, floating agent chat & Supplier inbox
│   ├── index.html, app.js     # Side-by-side ETA Update review screen
│   ├── ops.{html,js}          # Standalone AI Ops telemetry & feedback view
│   └── styles.css             # Shared dark-mode design tokens & Inter Variable typography
├── fixtures/                  # Seeded 4-SKU catalog, 14-day plan, and supplier mailbox
├── evals/                     # 24-case adversarial dataset (cases.jsonl) + report.md
└── checks/                    # 27 automated unit, guardrail, eval & UI regression tests
```

---

## Quickstart

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and set OPENAI_API_KEY (default model: gpt-6-luna)
python -m uvicorn transferdesk.app:app --host 127.0.0.1 --port 8000
```

- **Supply workspace:** `http://127.0.0.1:8000/`
- **ETA Update review:** `http://127.0.0.1:8000/review`
- **AI Ops telemetry:** `http://127.0.0.1:8000/ops`
- **API docs:** `http://127.0.0.1:8000/docs`

> Set `TRANSFER_DESK_DB=var/fresh.sqlite3` to start from a clean seeded database without touching existing state. Without an API key, the Supply dashboard, inbox, `/ops`, and `/review` (via local rule-based extraction) remain usable offline.

### Model & Provider Configuration (`.env`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY` (or `LLM_API_KEY`) | *(unset)* | Enables live LLM chat and extraction |
| `LLM_MODEL` | `gpt-6-luna` | Default model for all tasks |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible gateway (OpenRouter, DeepSeek, Gemini, Ollama/vLLM) |
| `EXTRACTION_MODEL` / `AGENT_MODEL` | *(falls back to `LLM_MODEL`)* | Optional split routing between structured extraction and multi-step chat |

---

## Verification & Evaluations

```powershell
# Run all 27 unit, guardrail, ops, and UI regression tests
python -m unittest discover -s checks -v

# Syntax-check frontend ES modules
node --check static/workspace.js
node --check static/app.js
node --check static/ops.js

# Run the 24-case golden eval suite (offline or multi-model live comparison)
python -m transferdesk.evals --models local --report evals/report.md
python -m transferdesk.evals --models local,gpt-6-luna --report evals/report.md
```

---

## Public Sources & Product Research

All domain context for this prototype was gathered exclusively from publicly available SphereCast materials:

- **Product overview, walkthrough & FAQ:** [spherecast.ai](https://www.spherecast.ai/) and [SphereCast Privacy Policy §7](https://www.spherecast.ai/privacy-policy) (public description of Gmail PO matching, confirmation extraction, and approval-gated replies).
- **Company & platform context:** [Y Combinator company profile](https://www.ycombinator.com/companies/spherecast) and [original YC launch](https://www.ycombinator.com/launches/LTY-spherecast-inventory-copilot-for-multi-channel-brands).
- **Founder supply-chain engineering articles (*Conscious Supply Chain*):** [Forecasting methods & backtesting](https://conscious-supply-chain.beehiiv.com/p/forecasting-methods-benefits-issue-05-0945), [Supply exception AI colleague walkthrough](https://conscious-supply-chain.beehiiv.com/p/omnichannel-cpg-what-ai-colleagues-would-do-in-supply-chain-planning-issue-07-0f7f), [Optimization costs & constraints](https://conscious-supply-chain.beehiiv.com/p/when-common-sense-stops-being-cheap), and [The AI Supply Chain Manager](https://conscious-supply-chain.beehiiv.com/p/the-ai-supply-chain-manager-issue-16).
- **Public engineering role descriptions:** SphereCast's public Ashby listings for AI Engineer, Full-Stack, and Backend/Integrations roles (used to align tool design, guardrails, observability, and evaluation priorities).
