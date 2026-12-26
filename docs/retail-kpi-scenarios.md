# Retail KPI scenario contract

**Version:** 1.0.0
**Status:** Design-only contract for issue #242. No generated dataset, model training, or evaluation has run.
**Data:** Synthetic examples only; no outside, customer, supplier, employee, or private operational data.

This document defines a versioned decision-scenario contract for retail operations. It maps the lifecycle from sourcing through returns, fixes KPI formulas and units, defines decision policy and request-information rules, and provides independently checkable worked examples. It reuses the method of the [Strands decision format](https://github.com/strands-labs/strands-decider/blob/main/training/data/format.py): provide the observation available at a decision time, enumerate feasible actions, declare the objective and constraints, and record an expected decision. It does not vendor, execute, or claim verification against that external format; an adapter mapping should be reviewed against a pinned upstream revision before any generator uses it.

Machine-readable companion fixtures:

- [Contract v1](../gateway/retail_kpi_scenarios/contract.v1.json): units, lifecycle stages, KPI definitions, decision policy, family coverage, and unresolved assumptions.
- [Validation examples v1](../gateway/retail_kpi_scenarios/validation-examples.v1.json): worked arithmetic and missing-data/policy validation cases.

## Versioning

The contract version is `1.0.0`; fixtures declare `contract_version: "1.0.0"`. A consumer must reject a fixture whose major version differs from its contract.

- **Major:** changed KPI formula, unit, denominator, decision class, action constraint, or fixture field meaning.
- **Minor:** additive optional fields, KPI ids, action templates, or scenario families.
- **Patch:** wording fixes that do not change validation outcomes.

## Lifecycle map and handoffs

| Stage | Main inputs and outputs | Handoff to next stage | KPIs | Example owner roles |
| --- | --- | --- | --- | --- |
| Sourcing | Purchase orders, supplier promises and receipts → received units and PO-line status | `receipt_confirmation` to manufacturing: PO line, received units, received time, quality status | Supplier lead time, OTIF | Sourcing manager, supplier operations lead |
| Manufacturing | Receipt confirmation, production order, approved standard rate → good units and yield/capacity metrics | `production_completion` to distribution: production order, started units, good units, completion time | Production yield, effective capacity, capacity utilization | Production planner, plant operations lead |
| Distribution | Completion quantities, warehouse on-hand, transfer orders → allocations and transfer timestamps | `stock_allocation` to inventory: source and destination nodes, allocated units, dispatch/arrival times | Stock cover, OTIF, capacity utilization | Distribution center manager, regional supply planner |
| Inventory | DC and store snapshots, confirmed inbound, approved forecast → stock cover, stockouts and reallocation options | `store_replenishment` to store sales: store, SKU, on-hand, safety floor, snapshot time | Stock cover, stockout rate, sell-through | Inventory manager, regional supply planner |
| Store sales | Store snapshots, POS sales, approved prices/costs → sell-through, margin, reallocation candidates | `store_to_online_transfer` to fulfillment: store, destination, units, commit/arrival times, transfer cost | Sell-through, gross margin, stockout rate, stock cover | Store operations lead, category manager |
| Online sales | Online orders, requested ship dates, available inventory, approved prices/costs → projected fill rate, margin, shortage candidates | `fulfillment_allocation` to fulfillment: order line, SKU, demanded units, ship date, allocated node | Online fill rate, unit contribution margin, gross margin | E-commerce operations lead, category manager |
| Fulfillment | Allocated lines, carrier cutoff, pack/ship records → shipped or split units, dates, fulfillment cost | `customer_delivery` to returns: order line, shipped units, delivered time, return-window end | Online fill rate, OTIF | Fulfillment operations lead |
| Returns | Return authorizations, received units, inspection, refunds → restocked/refurbished/scrapped units, rate and margin impact | `return_disposition` to inventory: return id, SKU, received time, disposition, sellable units, refund | Return rate, gross margin | Returns operations manager, category manager |

Each handoff carries the explicit timestamp that becomes the next stage's observation cutoff. A downstream stage may use an upstream record only when `available_at <= decision_timestamp`.

## Units and time

- Quantity: **units**, exact integer or decimal; no implicit case-pack conversion.
- Currency: **USD** synthetic unit; no FX conversion without an approved rate. Sales taxes are excluded from net sales.
- Percentage: **0–100 scale**; comparisons use exact fractions and display rounds to two decimals.
- Duration: **days** as 24-hour periods, or elapsed time from paired UTC ISO-8601 timestamps.
- Timestamp: **UTC ISO-8601**; the decision cutoff is inclusive. Observations after the cutoff are unknown and forbidden.
- Rates: units per named period (for example units/day).

## KPI definitions

| KPI | Formula and denominator | Unit | Aggregation period and decision timestamp | Missing-data behavior |
| --- | --- | --- | --- | --- |
| `production_yield_percent` | `good_units / started_units * 100`; denominator is units started in the same production lot | percent | One production lot or completed week; lot close or 23:59 UTC snapshot, only counts finalized by the decision timestamp; open lots marked provisional | `started_units` missing or zero → `null` (`zero_denominator` for zero). Missing `good_units` excludes the lot and reports coverage; below `min_coverage` (default 0.80) → `null`. Never impute planned yield or zero good units. |
| `effective_capacity_units_per_day` | `sum(effective_run_hours * approved_standard_output_rate_units_per_hour) / operating_days`; denominator is operating days in the same period | units/day | Day, week, or line period with matching operating-day basis; period-start plan or as-of realized snapshot at decision time | Missing standard rate, run hours, or operating days, or zero operating days → `null`. Do not substitute nameplate capacity or future hours. |
| `capacity_utilization_percent` | `actual_good_units / effective_capacity_good_units * 100`; denominator is effective capacity for the same line, period, and day basis | percent | Shift, day, or week; end-of-period snapshot available at or before decision time, no future planned production | Missing actual output or capacity → `null`; zero capacity → `null` (`zero_denominator`). Exclude affected periods and report coverage; below `min_coverage` → `null`. |
| `supplier_lead_time_days` | `sum(receipt_at - po_issued_at in days) / included_receipt_count`; denominator is receipts with both timestamps and receipt at or before cutoff | days | Rolling 28-day receipt cohort or named order cohort, each receipt counted once; receipt ledger as of decision time | Missing issuance or receipt timestamp excludes the receipt and reports coverage. Zero included receipts or coverage below `min_coverage` → `null`. Never substitute promised lead time for realized lead time. |
| `otif_percent` | `on_time_and_in_full_lines / due_lines * 100`; denominator is lines with promised date at or before cutoff and not cancelled | percent | Rolling 28-day due-date window or scorecard week; as of preceding closed day or decision cutoff, classifying only lines due by then | Due line with no receipt by cutoff counts as not on time when the ledger is complete through cutoff. If completeness is unproven or promised date/ordered quantity is missing, exclude the line and report coverage. Zero due lines or coverage below `min_coverage` → `null`. |
| `stockout_rate_percent` | `stockout_sku_days / observed_open_sku_days * 100`; denominator is open SKU-location daily closing snapshots with valid on-hand | percent | Daily closing snapshots over week or rolling 28 days; as of last closed-day 23:59 local converted to UTC, available at decision time | Missing closing snapshot is unknown, excluded from numerator and denominator, and counted in `missing_count`; never assume in-stock or stockout. Closed/non-carried SKUs excluded. Zero denominator or coverage below `min_coverage` → `null`. |
| `sell_through_percent` | `units_sold / available_units * 100`; `available_units = opening_on_hand + external_receipts + transfers_in - transfers_out` for the same scope | percent | Week or season-to-date by SKU/location/category; as of last closed day at or before decision time, using only records by cutoff | Any missing denominator component or `units_sold` excludes that scope and reports coverage; missing is not zero. Zero available units or coverage below `min_coverage` → `null`. Returns are not netted from `units_sold`; restocked sellable returns count as receipts. |
| `gross_margin_rate_percent` | `(net_sales_revenue - cogs) / net_sales_revenue * 100`; denominator is net sales revenue for the same scope and period | percent | Day, week, order cohort, or season-to-date; booked finance snapshot at or before decision time; estimated costs only if explicitly labelled planned and allowed by policy | Missing COGS or returns adjustment excludes the sale and reports coverage; never assume zero cost. Zero revenue or coverage below `min_coverage` → `null`. No implicit currency conversion. |
| `unit_contribution_margin_usd` | `unit_sale_price_usd - unit_variable_cost_usd`; denominator is 1 unit | USD/unit | SKU/channel at decision time using approved price and cost snapshot effective at or before cutoff | Missing approved price or variable cost → `null` and request an approved input; do not silently use budget or last-season cost. |
| `return_rate_percent` | `returned_units / delivered_units_mature_cohort * 100`; denominator is delivered units whose return window closed at or before cutoff | percent | Mature delivery cohort by delivery week, SKU, and channel; as of decision time, only returns recorded by then | Missing delivery/return records exclude the order and report coverage; immature cohorts are excluded and shown separately as immature, not zero returns. Zero denominator or coverage below `min_coverage` → `null`. Never include expected future returns. |
| `stock_cover_days` | `on_hand_sellable_units / forward_daily_demand_units`; denominator is approved forecast or named trailing window demand rate | days | Point-in-time daily or event snapshot; inventory at or before decision time, forecast made at or before decision time | Missing on-hand or missing/non-positive demand → `null`. Zero on-hand with positive demand is `0`, not missing. Never substitute unapproved historical shipment average for missing forecast. |
| `online_fill_rate_percent` | `fulfilled_online_units_due / demanded_online_units_due * 100`; projected decisions use projected fulfilled and demanded units over the decision horizon | percent | Order cohort, rolling 7-day observed window, or explicit decision horizon; observed as-of decision time; projected uses only cutoff inputs | Missing demand or allocation status excludes the line and reports coverage; zero denominator or coverage below `min_coverage` → `null`. Observed and projected values stay in separate fields. |

## Decision policy contract

Each scenario record declares: `id`, `contract_version`, `family_id`, `split`, `decision_timestamp`, `owner_role`, `decision_class`, `observations`, `policy_snapshot`, `feasible_actions`, `objective`, `constraints`, `tie_breaking`, and `expected`.

### Decision classes: calculable vs policy-dependent

- **`calculated`**: mandatory inputs are present and fresh, all policy parameters are fixed in the policy snapshot, feasible actions can be enumerated, and the objective and constraints yield a unique action after tie-breaking. The answer is independently checkable arithmetic.
- **`policy_dependent`**: the outcome depends on choosing or changing a policy parameter not in the current snapshot or granting exception approval (for example a service target, penalty, stock floor, transfer authority, or expedite budget). Return quantified options and `requires_policy_decision`; do not select automatically.
- **`request_information`**: a mandatory input is missing, stale, conflicting, or has insufficient coverage, or a required policy parameter is absent. Return missing fields, reason, and latest acceptable observation time; do not guess or use future information.

If data are complete but no feasible action satisfies all hard constraints, return a `policy_dependent` escalation to the next role in the policy snapshot rather than silently relaxing a constraint.

### Ownership, actions, objective and constraints

- **Owner:** one accountable role per decision, never a person. Role labels map to teams outside this synthetic contract.
- **Action templates:** `wait`; `expedite_production` (fixed cost, new arrival day, approved capacity); `reallocate_store_to_online` (quantity, unit transfer cost, lead time, transfer capacity); `allocate_dc_to_store`; `substitute_sku`; `split_shipment`; `return_disposition` (restock/refurbish/scrap). Each action records quantities and costs in the declared units.
- **Objective:** minimize `total_decision_cost` over the declared horizon: action cost + lost unit contribution margin on unmet units + service credit on unmet units + declared handling/disposal cost. Do not add incompatible units or convert subscription/policy credits without an explicit rule.
- **Hard constraints:** store and channel inventory floors; transfer capacity and lead time to the stockout day; approved expedite availability/capacity; hard service fill commitments when declared; owner authority; cutoff-only information; KPI coverage and freshness.
- **Tie-breaking, in order:** (1) lower exact total decision cost to the cent; (2) higher minimum projected service fill across affected channels; (3) lower action cash outlay; (4) smaller intervention quantity; (5) lexicographically smaller `action_id`, then quantity.

### Request more information and freshness defaults

Request information when: a mandatory input is missing or older than its max age; duplicate records conflict; any observation is after the decision timestamp; KPI coverage is below `min_coverage` (default `0.8`) or a required denominator is zero; a required policy parameter is absent; approved cost/capacity is unknown and changes feasibility; or a projection needs unconfirmed future receipts or returns.

Default maximum ages: inventory snapshot 24 hours; demand forecast 7 days; standard cost 30 days; operational OTIF/stockout snapshots 24 hours; scorecards 7 days. A decision must never include post-cutoff observations. Return-rate cohorts must be mature at the decision timestamp. Forecasts must carry `forecast_made_at <= decision_timestamp` and be labelled as forecasts.

## Worked validation examples

All arithmetic below is mirrored in [validation-examples.v1.json](../gateway/retail_kpi_scenarios/validation-examples.v1.json). Percentages are shown to four decimals; exact fractions determine decisions.

### 1. Production delay: reallocate, expedite, or wait

Decision `V01-production-delay-baseline` at `2026-03-10T08:00:00Z`, owner `regional_supply_planner`.

Inputs over the 7-day horizon (days 0–6):

- Online daily demand 10 → horizon demand 70; store daily demand 15 → horizon demand 105.
- DC on-hand 30 → covers days 0–2 (online shortage starts day 3). Store on-hand 170.
- Normal delayed batch arrives at start of day 7 (outside the demand horizon).
- Store end-of-horizon floor 30 units; store available to transfer = `170 - 105 - 30 = 35` units.
- Transfer lead time 1 day, capacity 40 units, cost $3/unit → effective transfer cap `min(40, 35) = 35`.
- Expedite available: arrival moves to start of day 2, fixed cost $500.
- Online unit contribution margin $12 and service credit $12 per unmet online unit → $24 per unmet unit.
- Hard online service target: fill rate ≥ 90% (at least 63 of 70 units). Reallocate 35 gives 65/70 = 92.8571% and meets the target; wait gives 30/70 = 42.8571% and fails it.

Action evaluation:

| Action | Quantity | Action cost | Fulfilled / unmet | Fill rate | Lost margin + credit | Total cost | Store end stock | Meets floor / target | Feasible |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| Wait | 0 | $0 | 30 / 40 | 42.8571% | $480 + $480 | $960 | 65 (4.3333 days) | yes / no | no |
| Reallocate store→online | 35 | $105 | 65 / 5 | 92.8571% | $60 + $60 | **$225** | 30 (2.0 days) | yes / yes | yes |
| Expedite production | 0 | $500 | 70 / 0 | 100% | $0 + $0 | $500 | 65 (4.3333 days) | yes / yes | yes |

**Outcome:** `reallocate_store_to_online` with **35 units**, total cost **$225**, store end inventory **30 units**, projected fill **92.8571%**.

**Change one constraint** (`V01-production-delay-transfer-capacity-20`): transfer capacity drops from 40 to 20 units. Effective transfer cap becomes `min(20, 35) = 20`.

| Action | Quantity | Action cost | Fulfilled / unmet | Fill rate | Lost margin + credit | Total cost | Meets target | Feasible |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| Wait | 0 | $0 | 30 / 40 | 42.8571% | $960 | $960 | no | no |
| Reallocate store→online | 20 | $60 | 50 / 20 | 71.4286% | $240 + $240 | $540 | no | no |
| Expedite production | 0 | $500 | 70 / 0 | 100% | $0 | **$500** | yes | yes |

**Changed outcome:** `expedite_production`, total cost **$500**. Reallocation can no longer meet the 90% hard target, and its total cost $540 also exceeds expedite cost even ignoring the target. This shows the best action changes from one input constraint change.

### 2. Yield, capacity, lead time and OTIF

Decision `V02-yield-capacity-leadtime-otif` at `2026-02-16T00:00:00Z`.

- Production lot: 1,000 started, 920 good → yield `920 / 1000 * 100 = 92.0%`.
- Capacity: 12 effective run hours × 100 approved units/hour / 1 operating day = **1,200 units/day**.
- Capacity utilization: `920 / 1200 * 100 = 76.6667%`.
- Supplier lead time: PO-1 `Feb 1 → Feb 11` = 10 days; PO-2 `Feb 3 → Feb 15` = 12 days; mean `22 / 2 = 11.0 days`.
- OTIF lines due by cutoff: L1 on time complete (pass), L2 late complete (fail), L3 on time short 80/100 with zero tolerance (fail), L4 on time complete (pass) → `2 / 4 * 100 = 50.0%`.

### 3. Sell-through, margin and mature return rate

Decision `V03-sellthrough-margin-returns` at `2026-03-31T23:59:59Z`.

- Available units: `120 opening + 80 receipts + 0 transfers in - 30 transfers out = 170`.
- Sell-through: `130 / 170 * 100 = 76.4706%`.
- Net sales: `130 * $25 = $3,250`; COGS `130 * $15 = $1,950`; gross margin `(3250 - 1950) / 3250 * 100 = 40.0%`.
- Unit contribution margin: `$25 - $15 = $10.00/unit`.
- Mature return cohort (return window ended before cutoff): `32 / 400 * 100 = 8.0%`. The immature cohort (100 delivered, 4 returns, window ends after cutoff) is excluded and reported separately; future returns are not counted.

### 4. Request-information and policy-dependent checks

- `V01-stale-store-snapshot`: store snapshot observed at `2026-03-08T08:00:00Z` is 48 hours old at decision time, exceeding the 24-hour limit → `request_information` for `store_on_hand_units`; no action is selected.
- `V01-stockout-insufficient-coverage`: 5 missing snapshots out of 20 expected → coverage `15 / 20 = 0.75 < 0.80`; stockout rate is `null` (`insufficient_coverage`), not the partial `2/15 = 13.3333%`.
- `V02-zero-denominator-yield`: 0 started units → `null` (`zero_denominator`), not 0% yield.
- `V02-lead-time-missing-timestamp`: one of three receipts lacks a timestamp → coverage `2/3 = 0.6667 < 0.80` → `null` (`insufficient_coverage`).
- `V01-stock-cover-zero-on-hand`: zero sellable on-hand with demand 10/day → `0.0 days`, an observed stockout rather than missing data.
- `V01-policy-target-95`: requesting a 95% fill target when the current policy fixes 90% returns `policy_dependent`: reallocate 35 gives 92.8571% at $225 and fails the requested target; expedite gives 100% at $500; additional cost to meet 95% is $500 − $225 = **$275**. Approval to change the target is required before choosing.

## Coverage and held-out families

Families and split membership are defined before generation. Each `family_id` belongs to exactly one split; the same family or stage cannot move across splits because cross-split leakage invalidates held-out evaluation. Held-out families are reserved and none of their examples appear in the validation fixtures.

| Family | Split | Lifecycle stages | Handoff focus | KPIs | Decision class |
| --- | --- | --- | --- | --- | --- |
| D01 sourcing lead-time recovery | development | sourcing, inventory | supplier dispatch → receipt confirmation | supplier lead time, OTIF, stock cover | calculated / request information |
| D02 manufacturing yield shortfall | development | manufacturing, distribution | production completion → stock allocation | production yield, effective capacity | calculated / policy dependent |
| D03 capacity bottleneck allocation | development | manufacturing, distribution, inventory | production completion → stock allocation | capacity utilization, stock cover, contribution margin | calculated |
| D04 DC stockout online transfer | development | distribution, inventory, online sales | stock allocation → fulfillment allocation | stock cover, online fill rate, contribution margin | calculated / policy dependent |
| D05 store replenishment stock cover | development | inventory, store sales | store replenishment → POS | stock cover, stockout rate, sell-through | calculated |
| D06 returns mature cohort disposition | development | returns, inventory | return disposition → inventory | return rate, gross margin | calculated / policy dependent |
| D07 fulfillment cutoff and split shipment | development | online sales, fulfillment | fulfillment allocation → customer delivery | online fill rate, OTIF, contribution margin | calculated / policy dependent |
| V01 production delay reallocation vs expedite | validation | manufacturing, distribution, inventory, store sales, online sales | production completion → allocation; store → online transfer | stock cover, online fill rate, contribution margin | calculated / policy dependent / request information |
| V02 manufacturing yield plus supplier OTIF | validation | sourcing, manufacturing, distribution | receipt confirmation → production; production → allocation | supplier lead time, OTIF, yield, capacity | calculated |
| V03 sell-through margin and mature returns | validation | store sales, online sales, returns | customer delivery → return disposition | sell-through, gross margin, contribution margin, return rate | calculated |
| H01 compound supplier delay and yield loss | held-out | sourcing, manufacturing, inventory | receipt confirmation → production; production → allocation | supplier lead time, yield, stock cover | calculated / policy dependent |
| H02 peak-season capacity with multi-node transfer | held-out | manufacturing, distribution, inventory, store sales, online sales | production → allocation; store → online; store replenishment | capacity utilization, stock cover, online fill rate, sell-through | policy dependent / calculated |
| H03 online return surge cross-channel replenishment | held-out | online sales, fulfillment, returns, inventory, store sales | customer delivery → return; disposition → inventory; store replenishment | return rate, stock cover, gross margin, stockout rate | calculated / policy dependent |
| H04 multi-stage OTIF breach and service recovery | held-out | sourcing, manufacturing, distribution, fulfillment, online sales | receipt confirmation → production; allocation → fulfillment | OTIF, supplier lead time, online fill rate, contribution margin | calculated / request information |

Coverage expectations before generation: every lifecycle stage appears in at least one development and one held-out family; every required KPI appears in at least one family; every handoff is crossed; each held-out family combines at least two stages and a disruption-transmitting handoff; validation fixtures cover all three decision classes and missing numerator, missing denominator component, zero denominator, stale snapshot, and insufficient coverage.

Exclusions: no real companies, stores, SKUs, suppliers, customers, employees, or operational records; no external benchmark rows, scraped prices, private forecasts, or purchased data; no future outcomes, post-decision receipts, or immature return expectations as inputs; no generator or training in this slice.

## Unresolved business assumptions

Review these before generating or using scenarios beyond the synthetic fixtures:

1. Currency is fixed to synthetic USD; FX, taxes, duties, and inflation are unresolved.
2. Demand and lead times are deterministic in version 1; forecast distributions, safety-stock uncertainty, and stochastic optimization are not modeled.
3. Return-window length is category-specific; fixtures must declare a synthetic window and cohort maturity.
4. Stock floor basis (absolute units vs days of forecast) must be supplied explicitly in the policy snapshot; one is not inferred from the other.
5. Transfer costs, expedite costs, service credits, and contribution margins are policy inputs requiring business approval.
6. Mapping owner role labels and escalation paths to real teams is intentionally omitted.
7. Whether restocked returns belong in sell-through beyond counting as receipts requires category review; current rules exclude them from units sold.
8. OTIF quantity tolerance and on-time tolerance default to zero and must be confirmed or replaced by explicit policy parameters.
9. Substitution, backorder, customer-promise, and split-shipment cost rules are policy-dependent and need approved parameters.
10. Business-approved conservative bound rules for missing data are not defined; version 1 returns `null` or requests information.
