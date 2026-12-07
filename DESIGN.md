# GRI Resort Intelligence design

The application shares a synthetic resort catalog, member ledger and policy snapshot. D1 publishes occupancy and cash revenue outlooks. D2 answers member questions from current policy and read-only SQL. D3 reconciles the ledger and produces a nightly analyst queue. D4 supplies release controls and observability, with an enterprise deployment design in [PLATFORM.md](PLATFORM.md).

## 1. Problem and scope

Resort operators need an outlook for capacity and revenue. Members need timely answers about tokens, tier upgrades, exchange and availability. Finance needs to measure token exposure, and fraud analysts need evidence they can review. The application serves those workflows through a common API and a same-origin web UI.

| Domain | Users | Deliverable |
|---|---|---|
| D1 forecasting | Resort operators and platform staff | Occupancy and cash revenue forecasts, intervals and proposed weekly actions |
| D2 concierge | Members and support agents | Auditable member lookups, current policy quotes and handoff for write requests |
| D3 token health and fraud | Finance and fraud analysts | Reconciled KPIs, redemption forecast, breakage and ranked nightly alerts |
| D4 platform | Platform operators | Typed serving contracts, release gates, observability and a governed deployment design |

## 2. Features

| ID | Feature | User sees | Module |
|---|---|---|---|
| R1 | Document ingestion | Markdown policies indexed with version, interval, authority and section | `app/retrieval/ingest.py` |
| R2 | Policy search | BM25 results with policy authority and effective-date checks | `app/retrieval/search.py` |
| R3 | Grounded answers | Verified quotes tied to retrieved chunks | `app/agent/concierge.py`, `app/agent/verify.py` |
| R4 | Member lookups | Balance, tier, completed nights and available resort inventory | `app/agent/tools.py` |
| R5 | Safety checks | Handoff or abstention when the request lacks usable evidence or requires a write | `app/agent/verify.py`, `evaluation/test_gate.py` |
| R6 | Configurable prompts | Versionable system prompts | `app/agent/prompts.yaml` |
| R7 | Conversation context | Follow-up region and dates scoped by member and session | `app/agent/concierge.py` |
| R8 | Token KPIs | Float, exposure, redemption, earn-to-burn, concentration and cohort breakage | `app/tokens/metrics.py`, `app/tokens/breakage.py` |
| R9 | Redemption trend | Seasonal-naive projection and backtest against the trailing mean | `app/tokens/forecast.py` |
| R10 | Fraud alerts | Top-ten nightly review queue and report-only anomaly ranking | `app/tokens/fraud.py`, `app/tokens/anomaly.py` |
| R11 | Member segments | Rule-based RFM segments and corresponding actions | `app/tokens/segments.py` |
| R12 | Executive summary | Template sentences from computed figures | `app/tokens/summary.py` |
| R13 | Platform architecture | Enterprise data, serving, security, release and observability flows | [PLATFORM.md](PLATFORM.md) |
| R14 | Release gates | Offline quality, performance and forecasting checks | `evaluation/`, `.github/workflows/` |
| R15 | Observability | Timing, model usage, costs and browser metrics in Ops | `app/observability.py`, `frontend/web/` |
| R16 | Cost controls | Pure lookup templates, rules-first labelling and verified-answer caching | `app/agent/` |
| R17 | Forecasting | Daily occupancy and cash revenue, prediction intervals and weekly actions | `app/forecast/` |

## 3. Inputs and outputs

| Component | Input | Output |
|---|---|---|
| Data generator (offline) | Seed 42, sizes, `AS_OF` date | SQLite tables + `fraud_truth`; invariant report |
| Ingestion (offline) | Markdown docs with front matter: `doc_id, title, version, effective_from, effective_to, authority, programme, region` | `chunks` rows + FTS5 index |
| Concierge API | `question` (1–1000 chars), optional `session_id`, header `X-Demo-Member` | `AskResponse`: status, answer, citations with quotes, lookup results, trace |
| Token analytics | Ledger up to `AS_OF`; config (cost per RT, analyst capacity = 10) | KPIs, forecast, alerts, segments, summary (JSON) |
| Release gate (CI) | Frozen eval cases + `evaluation/thresholds.yaml` | Pass/fail exit code + JSON report per check |
| Occupancy and revenue forecast | Shared resort catalog plus simulated booking history | Accepted bundle with estimates, ranges, actions and registry |
| Platform operations | API traces, test runs and browser audit | Process metrics, release results and scale report |

## 4. Pipelines

Each step is tagged with how it's built: **[code]** plain Python, **[SQL]** database lookup, **[RAG]** document search, **[LLM]** model call.

**A. Data generation (offline, once):** load config [code] → create members, resorts, availability [code] → simulate 36 months of earn, purchase, redeem, transfer, refund and expiry events [code] → plant 5 fraud patterns, benign look-alikes and held-out variants [code] → check invariants: transfer legs net to zero, refunds point to a real transaction, no negative balance [code] → write all tables in one transaction and build indexes [SQL].

**B. Document ingestion (offline, on doc change):** read Markdown [code] → validate front matter, reject a doc missing a field [code] → split by heading, then by paragraph past ~300 words [code] → stable chunk ID `doc-version#section` [code] → insert chunks and FTS5 index [SQL].

**C. Concierge request (online):**
1. Validate the request; read identity from the sign-in header only [code].
2. Use code to route lookups. Model fallback can label policy, handoff or out-of-scope requests [code → LLM].
3. Run the lookups for that label [SQL] and/or search current policy chunks: filter by effective date and authority, then BM25 top 5 [RAG].
4. Pure lookups (balance, availability) skip the LLM and use a response template [code].
5. Otherwise, build the prompt from YAML; evidence is wrapped and marked as data, never instructions [code].
6. The LLM returns JSON: answer text plus claims, each with a chunk ID and a quote [LLM].
7. Verify: schema valid, each quote found in its chunk, every number equals a lookup result; strip what fails [code].
8. Decide the status: answered, abstained or handoff [code]. Log the trace [code].

**D. Token analytics (batch; on demand in the MVP, nightly at scale):** read the ledger up to `AS_OF` [SQL] → KPIs [code] → monthly series and seasonal-naive projection [code] → per-member-day features (velocity, new device, dormancy, refunds) [code] → rules → score → top 10 distinct members per day [code] → RFM segments [code] → template summary [code] → cache the result per `AS_OF`, so the dashboard reads JSON instantly [code]. No LLM in this pipeline for the MVP.

**E. Evaluation and release:** `make gate` checks 20 frozen concierge cases, ledger and fraud requirements, and performance budgets. The D1 workflow trains and checks a forecast bundle. [Test matrix](docs/TESTING.md)

**F. D1 forecasting:** read the shared catalog → simulate point-in-time bookings → select a model on early origins → score on later origins → publish an accepted versioned bundle. [Forecast design](docs/D1_FORECASTING.md)

## 5. Architecture

```mermaid
flowchart LR
  subgraph OFF["Offline, run once"]
    GEN["A app.data.generate, seed 42"] -->|"1 synthetic tables"| DB[("SQLite gri.db")]
    DOCS["data/docs/*.md"] -->|"2 chunk by heading"| ING["B ingest.py"]
    ING -->|"3 chunks + FTS5 index"| DB
  end
  UI["Same-origin web UI and Streamlit fallback"] -->|"4 HTTP JSON + member header"| API["FastAPI + Pydantic"]
  API -->|"5 ask"| CON["C Concierge: label, lookups, search, answer, verify"]
  CON -->|"6 read-only SQL"| DB
  CON -->|"7 prompt + evidence"| LLM[["Model wrapper: OpenRouter or labelled mock"]]
  CON -->|"8 abstain or hand off"| HUM["Human agent"]
  API -->|"9 kpis, forecast, alerts, segments"| TOK["D Token analytics"]
  TOK --> DB
  TOK -->|"10 top-10 queue"| ANA["Fraud analyst"]
  CON -->|"11 trace: latency, tokens, cost"| OBS["JSON logs + /metrics"]
  GATE["E pytest evaluation/ in CI"] -->|"12 frozen cases + thresholds"| CON
  GATE --> TOK
  DB -->|"read-only catalog"| TRAIN["F Forecast training and backtest"]
  TRAIN --> BUNDLE["Accepted forecast bundle"]
  API -->|"GET /forecast/*"| BUNDLE
  GATE --> BUNDLE
```
A member request follows this decision path.

```mermaid
flowchart TD
  Q["Question from the signed-in demo member"] --> V{"Valid input?"}
  V -->|no| E["400 error with field list"]
  V -->|yes| R["Label: keyword rules, LLM fallback"]
  R -->|"write request"| H["Hand off to a human agent"]
  R -->|"out of scope"| A["Abstain and offer an agent"]
  R -->|"pure lookup"| TPL["SQL lookup + template, 0 LLM calls"]
  R -->|"policy or mixed"| S["SQL lookups + current policy search"]
  S --> G["LLM writes the answer from evidence only"]
  G --> C{"Quotes found in cited chunks and evidence strong?"}
  C -->|no| A
  C -->|yes| OK["Answer: SQL values as-is, policy quotes with citations"]
```
`MOCK_LLM=true` selects a labelled mock. Live requests use an OpenRouter-hosted model configured in `.env`.

## 6. Shared data model (SQLite, synthetic, seed 42)

- **Snapshot conventions** clock `AS_OF = 2026-12-01`; amounts are integer RT; credits positive, debits negative; cost per RT is a config value; chunk IDs look like `cancellation-2.0#standard-refund`.
- `members(member_id PK, name, email, home_region, tier, joined_at, dues_current, home_resort_id)`; name and email never reach the LLM
- `partners(partner_id PK, name)`
- `resorts(resort_id PK, name, brand, partner_id NULL, region, country, city, amenities, accepts_tokens)`
- `availability(resort_id, stay_date, available_units, rt_per_night, PK(resort_id, stay_date))`
- `bookings(booking_id PK, member_id, resort_id, check_in, nights, status, created_at)`
- `token_tx(tx_id PK, member_id, ts, type, amount, ref_tx_id NULL, counterparty_id NULL, resort_id NULL, partner_id NULL, booking_id NULL, device_id, channel)`; `type` ∈ `purchase, earn, redeem, transfer_out, transfer_in, refund, expire, fee`; `ref_tx_id` links both legs of a transfer and links a refund to the transaction it reverses
- `chunks(chunk_id PK, doc_id, title, version, section, effective_from, effective_to, authority, text)` + FTS5 virtual table
- `fraud_truth(tx_id, pattern, case_member_id, case_date, is_holdout)`, read only by the evaluation, never by the detector
- **Indexes** on the columns we filter and join: `token_tx(member_id, ts)`, `token_tx(type, ts)`, `bookings(member_id, check_in)`, `availability(stay_date)`. Hot queries are checked with `EXPLAIN QUERY PLAN`.
- **Size:** 2,000 members, 40 resorts (3 in Hawaii), 12 partners, 52,455 transactions over 36 months, 365 days of availability (so Thanksgiving 2027 is answerable).
- Balance = `SUM(amount)` up to `AS_OF`. The generator tracks earned tokens in memory and posts `expire` only for unspent tokens older than 365 days, so the stored ledger stays one simple table.
- **Planted fraud:** `VELOCITY_BURST`, `NEW_DEVICE_FAST_BURN`, `DORMANT_REACTIVATION`, `PURCHASE_REFUND_CYCLE` (rules), `TRANSFER_RING` (graph); plus benign look-alikes (promotion bursts, family transfers) and held-out variants for evaluation.
- Public datasets (Hotel Booking Demand, PaySim) only shape seasonality, lead times and transaction mix. Resort names are invented, and nothing from the datasets is copied into the repo. Sources are in RESEARCH.md.

## 7. Business rules

| ID | Condition | Outcome | Person reviews when | Source |
|---|---|---|---|---|
| BR1 | Member fact needed (balance, tier, nights, availability) | Comes only from a SQL lookup and is shown as returned | Never auto-corrected | Proposal |
| BR2 | Policy statement in an answer | Needs a citation and a word-for-word quote from that chunk; otherwise removed; none left → abstain | Abstained answers offer an agent | Brief (grounding) |
| BR3 | No hits, or top score under a threshold tuned on development cases | Abstain | Member can ask for an agent | Brief (hallucination control) |
| BR4 | Superseded version or conflicting documents | Filter by effective interval and authority before ranking; formal policy outranks the quick guide; flag the conflict | Conflict flagged for the policy owner | Proposal |
| BR5 | Booking, transfer or cancel request | Hand off; the concierge is read-only | Always | Proposal |
| BR6 | Instructions inside a document or question | Treated as data and ignored (canary test) | Logged | Proposal |
| BR7 | Upgrade question | Silver ≥ 8, Gold ≥ 20 completed nights this calendar year and dues current; computed in code from config; tier rule quoted | No | Synthetic GRI policy |
| BR8 | Partner exchange question | Policy answer only (deposit ≥ 60 days before the owned week, dues current, 40 RT fee) | No | Synthetic GRI policy |
| BR9 | Exposure and breakage | Estimated fulfillment exposure = float × cost per RT, labelled an estimate; cohort breakage uses FIFO credits and observed expiry | No | Research formulas |
| BR10 | Fraud alert | Scored per member per day; up to 10 distinct members per day go to an analyst; no automatic blocking | Every alert | Proposal |
| BR11 | Any LLM call | Only member_id, tier and the fields needed; never names or emails | No | Proposal |
| BR12 | Whose data | Identity comes from the sign-in header, never from the question text | Refusals logged | Member-scoped lookup design |

## 8. Stack and boundaries

| Layer | Implementation | Trade-off |
|---|---|---|
| API | Python, FastAPI and Pydantic with worker-local read-only SQLite connections | Each worker manages its own connections and caches. |
| Storage and retrieval | SQLite and FTS5 BM25 with weighted headings and policy precedence | One-file snapshots simplify the local build. Larger indexes require measurement and search tuning. |
| Batch analytics | pandas for token calculations, rules and report-only IsolationForest for anomaly analysis | Cold computation scales with the input history. |
| Forecasting | Chronological LightGBM, pickup and seasonal baselines with a versioned serving bundle | Periodic batch training refreshes the forecasts. |
| Models | One schema-validated client with a configurable OpenRouter-hosted model and labelled mock | Provider latency and token use are measured separately. |
| Web UI | Same-origin static assets with a Streamlit fallback | Browser rendering logic is maintained directly. |
| Verification | pytest and GitHub Actions with fixed quality and performance thresholds | Broader behavior needs representative evidence and cases. |
| Telemetry | Request traces and process-local metrics | Central aggregation is part of the enterprise target. |

## 9. Key decisions

The implementation uses code-routed member tools, policy quote verification, exact verified-answer caching, chronological fraud scoring and chronological D1 holdouts. Each decision, alternative and trade-off has an evidence link in the [decision record](docs/DECISIONS.md).

## 10. Non-functional targets and monitoring
The [performance budgets](evaluation/perf_budgets.yaml) define the benchmark thresholds. The [load SLOs](evaluation/load_slo.yaml) govern the concurrency ramps.

| Dimension | Target |
|---|---|
| Concierge latency, pure lookup (template) | p95 ≤ 300 ms |
| Concierge latency, with a hosted LLM | p95 ≤ 5 s (LLM time dominates) |
| Retrieval, SQL lookups, verification | each ≤ 50 ms |
| Dashboard | ≤ 2 s after the first load (results cached per `AS_OF`) |
| Token analytics batch, seed-42 fixture | ≤ 30 s |
| LLM calls per question | 0 (template), 1 (answer), at most 2 (label fallback + answer) |
| Prompt size | ≤ ~2k tokens (top 5 chunks, trimmed) |
| LLM outage | Answers degrade to abstain or labelled mock; the dashboard is unaffected (no LLM in it) |

**What we monitor.** The MVP returns a trace with every answer and logs it as one JSON line; `/metrics` aggregates p50/p95 across the rolling trace window.

| Signal | How measured | Why it matters | Action when it's bad |
|---|---|---|---|
| Latency per stage (label, SQL, search, LLM, verify) | `time.perf_counter()` around each stage | Shows which stage is slow | Slow LLM → smaller model, shorter prompt, cache |
| LLM calls, tokens in/out per question | Provider usage fields (mock: estimated, labelled) | Drives cost and latency | Trim prompt, lower k, send more questions to templates |
| Estimated cost per answer | tokens × unit price from config | Unit economics per question | Route to a cheaper model; cache policy-only answers |
| Error and timeout rate per dependency | Counters by exception type | Reliability | Fall back to abstain; investigate the provider |
| Abstain, handoff and claim-strip rates | Status counters | Hallucination and coverage signal | A rising strip rate means a prompt or retrieval problem |
| Retrieval quality | Recall@5 and MRR on the eval set, in CI | Catches retrieval regressions | Gate blocks the release |
| Process resources | Peak memory (`resource` module), CPU time, DB file size | Capacity planning | Move analytics out of the API process |
| D3 health | Batch runtime, alerts per day vs analyst capacity, precision on reviewed alerts, transaction-mix drift vs trailing 3 months | Analyst workload and model decay | Retune rule thresholds; review the drifting segment |

## 11. Cost model

Estimated model cost combines input and output token counts with configured unit prices. Templates handle balance and availability with zero model calls. Keyword routing reduces label calls, evidence limits bound prompt size, and a verified-policy cache avoids repeated inference. D1 training and D3 analytics use deterministic data pipelines and numerical models. [Measured model usage](docs/PERFORMANCE.md#live-model)

## 12. Scaling

Separate request concurrency, SQL ranges, search cost and analytics memory when diagnosing scale. One worker keeps a single cache. Four workers increase parallel service capacity. Wallet lookups use the member and timestamp index. Search can partition by region and authority as the corpus grows. Shared Postgres access and offline incremental aggregates are enterprise options when storage and batch load justify them. [Benchmark evidence](docs/SCALE.md) · [Enterprise scaling](PLATFORM.md#8-scaling-path)

## 13. Reliability and security

| Failure | Detected by | Behaviour |
|---|---|---|
| LLM timeout (10 s) or 5xx | Exception in `llm_client` | One retry with backoff, then abstain and offer an agent |
| Invalid provider reply | Pydantic validation | Use the safe fallback for the current request stage |
| No API key | Config check at startup | Labelled mock mode; the UI shows "mock" |
| Empty or weak retrieval | Score threshold | Abstain |
| Database missing | `db_exists: false` in `/health` | The UI reports the missing database |
| Forecast bundle unavailable | `/forecast/health` returns HTTP 503 | Build or select an accepted bundle for the snapshot |
| Generator invariant broken | Checks in pipeline A | Build stops; no bad data is written |

Concierge tools use parameterized read-only SQLite queries and scope member facts to the request member. The model input masks personal details, and the application validates returned quotes against retrieved evidence. The web UI presents role-based member, support agent, fraud analyst and platform views. The production design uses Microsoft Entra ID and server-side RBAC. [Platform governance](PLATFORM.md#6-governance-and-security)

## 14. Data contracts (`app/schemas.py`)

The snippets summarize the shared API shapes in [app/schemas.py](app/schemas.py).

```python
class AskRequest(BaseModel):                 # member identity comes from the X-Demo-Member header
    question: str = Field(min_length=1, max_length=1000)
    session_id: str | None = None

class Citation(BaseModel):
    chunk_id: str; doc_title: str; section: str; version: str
    quote: str                               # must appear word for word in the chunk

class ToolResult(BaseModel):
    name: str; args: dict; result: dict

class Trace(BaseModel):
    request_id: str; total_ms: float; stage_ms: dict[str, float]
    llm_calls: int; tokens_in: int; tokens_out: int; est_cost_usd: float | None; model: str

class AskResponse(BaseModel):
    status: Literal["answered", "abstained", "handoff"]
    answer: str
    intent: Intent                           # balance, availability, token_use, upgrade, policy, handoff, out_of_scope
    citations: list[Citation] = []
    tools: list[ToolResult] = []
    reason: str | None = None                # why abstained or handed off
    mock: bool = False                       # true when MOCK_LLM produced it
    trace: Trace

class TokenKPIs(BaseModel):
    as_of: date; float_rt: int; est_exposure_usd: float; redemptions_last_month_rt: int
    redemption_rate: float | None; earn_burn_ratio: float | None; top10_concentration: float | None

class MonthPoint(BaseModel):
    month: str; redeemed_rt: int             # "2026-11"

class RedemptionForecast(BaseModel):
    history: list[MonthPoint]; projection: list[MonthPoint]; method: str; wape: float | None = None

class FraudAlert(BaseModel):
    member_id: str; case_date: date; score: float; reasons: list[str]; evidence_tx_ids: list[str]

class Segment(BaseModel):
    name: str; members: int; share: float; avg_balance_rt: float; action: str
```
**Read-only tools and search**
`get_balance(conn, member_id, as_of) -> {"balance_rt", "expiring_30d_rt"}` · `get_profile(conn, member_id) -> {"tier", "dues_current", "home_region"}` · `completed_nights(conn, member_id, year) -> int` · `find_resorts(conn, region=None, accepts_tokens=None) -> list[dict]` · `check_availability(conn, region, start, end) -> list[dict]` · `search_policies(conn, query, k=5, as_of=AS_OF) -> list[Evidence]`, where `Evidence = {chunk_id, doc_title, section, version, text, score}`.

Example: header `X-Demo-Member: M-0001`, `POST /concierge/ask {"question": "Do I qualify for a membership upgrade?"}` →
`{"status": "answered", "intent": "upgrade", "answer": "You have 9 completed nights this year and your dues are current, so you qualify for Silver. Gold needs 20 nights.", "citations": [{"chunk_id": "loyalty-1.0#tiers", "doc_title": "Loyalty Guide", "section": "Tiers", "version": "1.0", "quote": "Silver status requires 8 completed nights in a calendar year."}], "tools": [{"name": "completed_nights", "args": {"member_id": "M-0001", "year": 2026}, "result": {"nights": 9}}], "reason": null, "mock": true, "trace": {"request_id": "r-001", "total_ms": 41.2, "stage_ms": {"label": 0.4, "sql": 3.1, "search": 2.7, "llm": 30.5, "verify": 0.6}, "llm_calls": 1, "tokens_in": 1180, "tokens_out": 64, "est_cost_usd": null, "model": "mock"}}` (illustrative values, not measurements)
Empty alert list: `[]` with status 200. Errors use one shape: `{"error": {"code": "invalid_input", "message": "...", "details": {}}, "request_id": "..."}`.
Endpoints: `POST /concierge/ask` · `GET /tokens/kpis` · `GET /tokens/forecast` · `GET /tokens/alerts?date=&limit=10` · `GET /tokens/segments` · `GET /tokens/summary` · `GET /metrics` · `GET /health`.

## 15. Repository map

| Path | Responsibility |
|---|---|
| `app/data/`, `data/docs/` | Generate synthetic snapshots and supply policy fixtures. |
| `app/retrieval/`, `app/agent/` | Retrieve current policy, scope member tools and verify replies. |
| `app/tokens/`, `app/forecast/` | Reconcile tokens, rank alerts and produce resort forecasts. |
| `app/main.py`, `frontend/web/`, `frontend/app.py` | Serve the API, the portal and the Streamlit fallback. |
| `tests/`, `evaluation/`, `.github/workflows/` | Protect contracts, case outcomes, latency budgets and model artifacts. |

## 16. Testing and demo

Run the [testing matrix](docs/TESTING.md) and inspect the [evaluation results](docs/EVALUATION.md). The [demo](docs/DEMO.md) exercises the member, analyst and platform views. The [runbook](docs/RUNBOOK.md) covers service startup and troubleshooting.
