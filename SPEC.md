# Transfer Desk v1

## Workspace extension

The dashboard reads opening stock, reserved units, and dispatched movements from SQLite. A dispatch decreases on-hand stock at the source and creates an inbound in-transit quantity at the destination. A scheduled transfer reserves its source quantity. Available equals on-hand minus reserved, so dispatching an existing reservation can leave Available steady as the other counts change. The workspace refreshes after approval and periodically while open. A product selector scopes warehouse balances and the 14-day projection to one of four seeded products. The projection can use a matched supplier ETA as a scenario assumption. Destination receipts and real ERP synchronization are outside the demo workflow.

The floating chat persists its conversation and the IDs of retrieved evidence and tool results. The planner can ask about previously retrieved mail in a follow-up or ask the agent to look up the current dashboard product. The agent searches the seeded or manually imported supplier mailbox, opens retrieved emails, and reuses the transfer simulator. Source emails are linked from responses. Chat displays approvals only while pending. Technical tool activity is available through a diagnostic endpoint. Manual email analysis remains accessible through the inbox.

The SQLite catalog includes canonical SKUs, product names, and aliases. An explicit product match governs the scope of `read_inventory` and `read_supply_orders`, ahead of the selected dashboard product. Direct order questions use a fresh order lookup. Ambiguous aliases prompt clarification. The dashboard and chat read the same open purchase orders and transfer orders. Supplier ETA precedence uses the original message receipt time when available. Reading a supplier update leaves the ERP PO date in place as a separate value.

`draft_dispatch` and `draft_supplier_reply` create durable approval requests. A dispatch request binds a reviewed transfer or scenario to the current plan. An email reply binds the reviewed body and subject to the sender of a retrieved email. Approval is an explicit browser action. The SQLite transaction validates the request and applies the dispatch or writes one email into the demo outbox. A retry returns the saved receipt. Chat interacts with the demo records through these tools. External ERP and mail delivery need a connector and credentials.

## Promotion scenarios

`simulate_scenario` takes a canonical SKU, receiving warehouse, optional donor, inclusive dates within the planning window, and incremental units per day. It reads the same SQLite supply data as the dashboard, including supplier-adjusted ETAs, and applies the demand change in memory. The chat stores the scenario for follow-ups and renders the comparison from the tool result. It reports unmet units both during the promotion and across the planning horizon.

The planner evaluates one transfer at a time across allowed lanes and departure dates. It respects lead time, donor units available to reserve today, and the donor's projected safety stock, including existing receipts and outbound commitments. It ranks options by missed units during the promotion, then total missed units, then freight cost. Ties favor later dispatch. This keeps stock at the donor longer while holding the same service and cost. Some scenarios leave an explicit residual shortage or produce no feasible transfer.

`draft_scenario_transfer` and `POST /chat/{thread_id}/scenarios/{scenario_id}/draft` create the same pending action from a saved scenario. The client and model pass the scenario ID. The server derives the reviewed quantity and dates from the saved result. Approval compares the current planning inputs with the recorded fingerprint under the same SQLite transaction as the order write. A stale approval returns `409` and creates no order. A successful approval schedules one mock ERP transfer in the shared order table, reserves donor stock, and returns the same receipt on retry. Promotion transfers link to their scenario directly and do not require an unrelated purchase order.

| Workspace API | Behavior |
| --- | --- |
| `GET /inventory` | Current stock by warehouse, outstanding purchase orders and transfers, and the planning version. |
| `GET /mailbox` / `POST /mailbox` | Read the supplier inbox and demo outbox, or import an email for retrieval. |
| `GET /chat/{thread_id}` / `POST /chat/{thread_id}/turns` | Reopen the thread or submit a new turn with a stable request ID. |
| `POST /chat/{thread_id}/actions/{action_id}/approve` | Apply exactly the visible draft and return its receipt. |
| `GET /chat/{thread_id}/activity` | Read technical tool activity separately from the conversation. |

## Outcome

A planner can paste a previously unseen supplier email, see how the revised purchase-order ETA changes projected fulfillment, and approve a warehouse transfer that mitigates the gap. The screen connects the supplier's words, the affected PO line, the estimated benefit, and the resulting mock ERP order. The revised ETA is an assumption in the scenario. The transfer is the only operational write in this release.

## Scope and acceptance

- Accept free-form pasted text. Recognize a usable ETA update, ask for review when information is incomplete or conflicting, and identify unrelated mail. The system can analyze new wording against known PO lines and available planning data.
- Resolve one open PO line and simulate one SKU, two warehouses, and one configured lane. Display the original-ETA, revised-ETA, and revised-ETA-with-transfer projections over the same horizon. State which demand is missed on its requested day.
- Compare keeping the plan with shipping now and reacting at the first shortage, when each timing can help. Show quantity, lane, departure, arrival, estimated freight, avoided unmet demand, remaining shortage, and donor safety-stock headroom before approval.
- Approval creates one mock ERP transfer. Repeating approval returns the same order. A newer plan makes an unapproved proposal stale. A previously approved transfer appears in future projections as scheduled departure and receipt.
- A distinct email confirming the same delay after approval shows that the transfer already covers the gap. A less severe delay can avoid a transfer altogether. An ambiguous email offers review and creates no proposal.
- Verify the full path above before expanding to another capability. Consider approval-backed PO updates after v1 is verified. That would need an explicit decision about how to handle two writes that can succeed independently.

## Architecture

One Python/FastAPI process serves a single review screen and an HTTP API. SQLite stores the working state. JSON fixtures seed synthetic orders, inventory, demand, and the transfer lane. Test mail and expected outcomes are separate from runtime planning data. A configured LLM interprets the message using a strict claim schema. A labeled local extractor keeps the workflow runnable offline for common textual ETA formats. Model output enters the same validation and matching path in either mode.

```mermaid
flowchart LR
  A[Paste supplier email] --> B[Extract and validate claim]
  B --> C[Match purchase order]
  C -->|Unique line| D[Simulate delay and transfer]
  C -->|Unclear or missing| E[Needs review]
  D --> F[Save versioned proposal]
  F -->|Planner approves| G[Create mock ERP transfer]
  G --> H[Scheduled movements in next projection]
```

The application restricts which tools are available at each phase. After extracting a validated claim, the model requests the matching and simulation functions, sees their results, then chooses a decision tool. The application enforces case references and the service and cost policy. The simulator computes metrics from the planning snapshot. Only the approval handler has write authority for transfers.

| Operation | Contract |
| --- | --- |
| Extract claim | Return intent, PO number and optional line or SKU hint, revised ETA, verbatim supporting text, and a reason to abstain when needed. Validate the quote against the original message. Vendor text is evidence. |
| `match_purchase_order(notice_id)` | Return one open PO line or a typed ambiguous/unmatched result. Store a match reference bound to the evidence and immutable planning snapshot. |
| `simulate_delay(match_id)` | Use the stored baseline, matched line, validated ETA, lane, and existing transfers. Return daily projections, decision, and optional draft. |
| `draft_transfer(option_id)` | Select a simulated transfer for operator approval. The backend checks the chosen option against the configured service and cost priority before saving the proposal. |
| `keep_current_plan()` / `request_review(reason)` | Close a case when simulation finds no useful transfer, or pause for review. Review is available throughout tool orchestration. |
| `POST /cases` | Ingest and analyze `{body, source_id?}`. Repeated ingestion of the same source message returns the existing case. |
| `GET /cases/{case_id}` | Return the evidence, match result, outcome, trace, scenario, and proposal or receipt. |
| `POST /proposals/{proposal_id}/approve` | Accept the reviewed revision. Return a previously saved order on successful replay. Otherwise verify the planning version and create the transfer atomically. Return `409` for a stale proposal. |

The browser also reads demo-plan metadata through a read-only desk endpoint. The trace records the extraction mode, validation/matching decision, simulation, and approval as applicable. Raw messages stay in the case evidence rather than the trace.

## Planning and data semantics

- Store the original email and extracted claim separately. Preserve exact source excerpts for material claims. Require a uniquely resolved PO line and valid ETA before simulation.
- Normalize PO lines, opening stock, daily demand, and lane rules in SQLite. Store each case's actual simulation inputs as an immutable snapshot, along with the outcome and reviewed proposal revision.
- Use daily buckets. Scheduled receipts arrive before that day's demand. Unmet demand means units that could not be served on the requested day. The v1 fixture assumes missed demand does not roll forward.
- Compare original, delayed, and mitigated runs. The donor must meet its own demand and fixed safety floor after departure. For each feasible transfer timing, calculate the smallest quantity that achieves the largest available reduction in destination shortfall. Choose by lowest remaining unmet demand, then lowest freight, then earliest dispatch. Partial improvement is visible. A late lane or delay beyond the planning horizon has an explicit outcome.
- Approval inserts a transfer keyed uniquely by proposal ID and advances the planning version in the same SQLite transaction. Check for a saved transfer before validation so successful retries return the existing receipt. Each future snapshot includes approved transfers as dated supply and demand movements.

## Interface

Transfer Desk is an original desktop review workspace with a responsive layout. The case, source evidence, dated inventory impact, and approval are visible on the same page. Charts compare the baseline, delayed, and mitigated projections. Display specific status text alongside status color.

Use the public Spherecast app's measured visual tokens for this study. Inter Variable, `#0E1216` canvas, `#191F24` secondary surface, `#242B32` raised control and border, `#2E363E` panel border, `#E8E8E8` main text, `#C3C7CB` secondary text, `#9199A1` muted labels, and `#B6D3F4` action accent. Use `#F3CC91` for the revised ETA and `#76D77C` for mitigation. Establish hierarchy with compact tabs, quiet dividers, restrained color, and tabular numerals. [Public Spherecast app](https://us.app.spherecast.ai/)

Adapt the CRMG Storybook's button and icon conventions. Buttons use a thin border, 8 px corners, one filled primary action in each active workflow state, visible focus, and a pending state that prevents a second click. Use the Storybook's Lucide symbol choices and 1.75 px stroke, including Inbox, Calendar Clock, Triangle Alert, Git Compare, and Shield Check. Everything around those primitives uses the Transfer Desk layout and supply-chain vocabulary. [CRMG Button](https://github.com/sdv1708/crmg-property-demo/tree/main/web/src/design-system/components/Button) · [CRMG Icon](https://github.com/sdv1708/crmg-property-demo/tree/main/web/src/design-system/components/Icon)

## Verification

Run the automated checks for unseen phrasing, exact evidence, ambiguity, timing, partial coverage, stale proposals, replay, and subsequent planning. The manual demo starts with synthetic orders, accepts a freshly worded message, shows avoided unmet demand, creates the order, and then reruns a separately worded follow-up. A configured provider run can additionally report extraction mode and timing. The simulated ERP, version counter, and local storage define the prototype's execution boundary.
