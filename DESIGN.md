# GRI Resort Intelligence: Concierge + Token Health on one data platform

> DRAFT v3, awaiting the squad's "go". Global Resorts International (GRI) is the brief's fictional company. **All data here is synthetic.**
> Squad: K V Raghava Karthikeya, Jaimil N Patel, Nitin. Domains built: D2 Concierge, D3 Token Health and Fraud, D4 Platform. D1 (occupancy forecasting) is out of scope.
> Numbers marked *target* or *assumption* are design goals, not measurements. Measured values go into PROGRESS.md as we get them.

**Contents:** 1 Problem and scope · 2 Features · 3 Inputs and outputs · 4 Pipelines · 5 Architecture · 6 Data model · 7 Business rules · 8 Tech stack and trade-offs · 9 Key decisions · 10 Non-functional targets and monitoring · 11 Cost model · 12 Scaling · 13 Reliability and security · 14 Contracts · 15 Build plan · 16 Testing and demo

## 1. Problem and scope
**Problem:** GRI members contact support for answers about tokens, exchanges, upgrades and availability, while leadership cannot see token liability or fraud. Both problems sit on the same member and token data, and GRI's AI teams each build on their own fragmented stack.
**Users:** members and support agents (D2) · finance, risk leadership and fraud analysts (D3) · GRI's central AI platform team (D4).
**Business result:** members get correct, cited answers without waiting for an agent; leadership sees token exposure and a ranked fraud queue; new AI products ship through one governed release gate.
**How it's done today → what improves → how we'd measure it:** support agents look up balances and read policy PDFs by hand → instant answers for routine questions, with the source quoted → share of questions answered without an agent, citation accuracy, seconds per answer. Finance has no token view → one dashboard → time to produce the monthly exposure figure; analyst minutes per confirmed fraud case.

**Not building today:** D1 forecasting · any write action by the concierge (bookings, transfers, cancellations) · real login/SSO · multi-agent orchestration · fine-tuning · rerankers · PDF/OCR (documents are Markdown) · a real cloud deployment of the D4 stack · token-lot tables · partner settlement ledger.

## 2. Features (what we implement)
Must = the MVP. Should = right after the core works end to end. Could = only with spare time.

| ID | Feature | User sees | Priority | Module |
|---|---|---|---|---|
| R1 | Document ingestion | 10 policy docs become chunks with doc, version, effective interval, authority and section | Must | `app/retrieval/ingest.py` |
| R2 | Policy search | Gold section in the top 5 (Recall@5, MRR) | Must: BM25 · Should: hybrid with RRF if Recall@5 improves | `app/retrieval/search.py` |
| R3 | Grounded answers | Each policy claim carries a citation and a word-for-word quote from that chunk; otherwise removed; nothing left → abstain | Must | `app/agent/concierge.py`, `verify.py` |
| R4 | Member lookups | Balance, tier, nights and availability from SQL; another member's wallet is refused | Must | `app/agent/tools.py` |
| R5 | Hallucination controls | Unanswerable → abstain; injection canary never appears; superseded 30-day refund rule never served | Must | `verify.py`, evaluation |
| R6 | Configurable prompts | Prompts in `app/agent/prompts.yaml` | Must | `prompts.yaml` |
| R7 | Conversation memory | A follow-up reuses the last turn of the session | Could | `concierge.py` |
| R8 | Token KPIs | Float, estimated exposure, monthly redemptions, redemption rate, earn-to-burn, concentration; balances sum to float | Must · cohort breakage Should | `app/tokens/metrics.py` |
| R9 | Redemption trend | 3-month seasonal-naive projection; backtest WAPE vs trailing mean | Must / Should | `app/tokens/forecast.py` |
| R10 | Fraud alerts | Up to 10 members per day with reason codes and evidence transactions | Must: rules · Should: transfer rings · Could: IsolationForest | `app/tokens/fraud.py` |
| R11 | Segments | 4 rule-based RFM segments with one action each | Must | `app/tokens/segments.py` |
| R12 | Executive summary | Template sentences over computed numbers; LLM version only if every number matches the KPI JSON | Must / Could | `app/tokens/summary.py` |
| R13 | Platform architecture | One diagram tracing a D2 request and a D3 batch across the brief's six areas | Must | `PLATFORM.md` |
| R14 | Release gate | `pytest evaluation/` passes on main and fails when the old refund rule is served; runs in GitHub Actions | Must | `evaluation/`, `.github/workflows/eval.yml` |
| R15 | Observability | Every answer carries a trace: stage latencies, LLM calls, tokens, estimated cost; logged as JSON | Must · `/metrics` + Ops tab Should | `app/observability.py` |
| R16 | Cost controls | Pure lookups answered by template with 0 LLM calls; rules-first question labelling | Must | `app/agent/router.py` |

## 3. Inputs and outputs
| Component | Input | Output |
|---|---|---|
| Data generator (offline) | Seed 42, sizes, `AS_OF` date | SQLite tables + `fraud_truth`; invariant report |
| Ingestion (offline) | Markdown docs with front matter: `doc_id, title, version, effective_from, effective_to, authority, programme, region` | `chunks` rows + FTS5 index (+ vectors if hybrid) |
| Concierge API | `question` (1–1000 chars), optional `session_id`, header `X-Demo-Member` | `AskResponse`: status, answer, citations with quotes, lookup results, trace |
| Token analytics | Ledger up to `AS_OF`; config (cost per RT, analyst capacity = 10) | KPIs, forecast, alerts, segments, summary (JSON) |
| Release gate (CI) | Frozen eval cases + `evaluation/thresholds.yaml` | Pass/fail exit code + JSON report per check |
| Platform (D4) | The two tenants above | PLATFORM.md: architecture, governance, operations |

## 4. Pipelines
Each step is tagged with how it's built: **[code]** plain Python, **[SQL]** database lookup, **[RAG]** document search, **[LLM]** model call.

**A. Data generation (offline, once):** load config [code] → create members, resorts, availability [code] → simulate 36 months of earn, purchase, redeem, transfer, refund and expiry events [code] → plant 5 fraud patterns, benign look-alikes and held-out variants [code] → check invariants: transfer legs net to zero, refunds point to a real transaction, no negative balance [code] → write all tables in one transaction and build indexes [SQL].

**B. Document ingestion (offline, on doc change):** read Markdown [code] → validate front matter, reject a doc missing a field [code] → split by heading, then by paragraph past ~300 words [code] → stable chunk ID `doc-version#section` [code] → insert chunks and FTS5 index [SQL] → (Should) embed with MiniLM and store vectors [code].

**C. Concierge request (online):**
1. Validate the request; read identity from the sign-in header only [code].
2. Label the question: keyword rules first; LLM only if no rule matches [code → LLM].
3. Run the lookups for that label [SQL] and/or search current policy chunks: filter by effective date and authority, then BM25 top 5 [RAG].
4. Pure lookups (balance, availability) skip the LLM and use a response template [code].
5. Otherwise, build the prompt from YAML; evidence is wrapped and marked as data, never instructions [code].
6. The LLM returns JSON: answer text plus claims, each with a chunk ID and a quote [LLM].
7. Verify: schema valid, each quote found in its chunk, every number equals a lookup result; strip what fails [code].
8. Decide the status: answered, abstained or handoff [code]. Log the trace [code].

**D. Token analytics (batch; on demand in the MVP, nightly at scale):** read the ledger up to `AS_OF` [SQL] → KPIs [code] → monthly series and seasonal-naive projection [code] → per-member-day features (velocity, new device, dormancy, refunds) [code] → rules → score → top 10 distinct members per day [code] → RFM segments [code] → template summary [code] → cache the result per `AS_OF`, so the dashboard reads JSON instantly [code]. No LLM in this pipeline for the MVP.

**E. Evaluation and release (CI):** `pytest evaluation/` runs the 18 concierge cases and fraud metrics on the fixture → compares results with `thresholds.yaml` → a failure blocks the merge.

## 5. Architecture
```mermaid
flowchart LR
  subgraph OFF["Offline, run once"]
    GEN["A generate_data.py, seed 42"] -->|"1 synthetic tables"| DB[("SQLite gri.db")]
    DOCS["data/docs/*.md"] -->|"2 chunk by heading"| ING["B ingest.py"]
    ING -->|"3 chunks + FTS5 index"| DB
  end
  UI["Streamlit UI with demo sign-in"] -->|"4 HTTP JSON + member header"| API["FastAPI + Pydantic"]
  API -->|"5 ask"| CON["C Concierge: label, lookups, search, answer, verify"]
  CON -->|"6 read-only SQL"| DB
  CON -->|"7 prompt + evidence"| LLM[["External LLM via llm_client (mock until key)"]]
  CON -->|"8 abstain or hand off"| HUM["Human agent"]
  API -->|"9 kpis, forecast, alerts, segments"| TOK["D Token analytics"]
  TOK --> DB
  TOK -->|"10 top-10 queue"| ANA["Fraud analyst"]
  CON -->|"11 trace: latency, tokens, cost"| OBS["JSON logs + /metrics"]
  GATE["E pytest evaluation/ in CI"] -->|"12 frozen cases + thresholds"| CON
  GATE --> TOK
```
Business flow for one question:
```mermaid
flowchart TD
  Q["Question from the signed-in demo member"] --> V{"Valid input?"}
  V -->|no| E["400 error with field list"]
  V -->|yes| R["Label: keyword rules, LLM fallback"]
  R -->|"write request or out of scope"| H["Hand off to a human agent"]
  R -->|"pure lookup"| TPL["SQL lookup + template, 0 LLM calls"]
  R -->|"policy or mixed"| S["SQL lookups + current policy search"]
  S --> G["LLM writes the answer from evidence only"]
  G --> C{"Quotes found in cited chunks and evidence strong?"}
  C -->|no| A["Abstain and offer an agent"]
  C -->|yes| OK["Answer: SQL values as-is, policy quotes with citations"]
```
`MOCK_LLM=true` swaps the external LLM for a labelled mock. We use it until the squad's API key arrives; the provider (OpenAI or Anthropic) is set in `.env`, not in code.

## 6. Shared data model (SQLite, synthetic, seed 42)
- **Frozen conventions:** clock `AS_OF = 2026-12-01`; amounts are integer RT; credits positive, debits negative; cost per RT is a config value; chunk IDs look like `cancellation-2.0#standard-refund`.
- `members(member_id PK, name, email, home_region, tier, joined_at, dues_current, home_resort_id)`; name and email never reach the LLM
- `partners(partner_id PK, name)`
- `resorts(resort_id PK, name, brand, partner_id NULL, region, country, city, amenities, accepts_tokens)`
- `availability(resort_id, stay_date, available_units, rt_per_night, PK(resort_id, stay_date))`
- `bookings(booking_id PK, member_id, resort_id, check_in, nights, status, created_at)`
- `token_tx(tx_id PK, member_id, ts, type, amount, ref_tx_id NULL, counterparty_id NULL, resort_id NULL, partner_id NULL, booking_id NULL, device_id, channel)`; `type` ∈ `purchase, earn, redeem, transfer_out, transfer_in, refund, expire, fee`; `ref_tx_id` links both legs of a transfer and links a refund to the transaction it reverses
- `chunks(chunk_id PK, doc_id, title, version, section, effective_from, effective_to, authority, text)` + FTS5 virtual table
- `fraud_truth(tx_id, pattern, case_member_id, case_date, is_holdout)`, read only by the evaluation, never by the detector
- **Indexes** on the columns we filter and join: `token_tx(member_id, ts)`, `token_tx(type, ts)`, `bookings(member_id, check_in)`, `availability(stay_date)`. Hot queries are checked with `EXPLAIN QUERY PLAN`.
- **Size:** 2,000 members, 40 resorts (3 in Hawaii), 12 partners, about 50k transactions over 36 months, 365 days of availability (so Thanksgiving 2027 is answerable).
- Balance = `SUM(amount)` up to `AS_OF`. The generator tracks earned tokens in memory and posts `expire` only for unspent tokens older than 365 days, so the stored ledger stays one simple table.
- **Planted fraud:** `VELOCITY_BURST`, `NEW_DEVICE_FAST_BURN`, `DORMANT_REACTIVATION`, `PURCHASE_REFUND_CYCLE` (rules, Must), `TRANSFER_RING` (graph, Should); plus benign look-alikes (promotion bursts, family transfers) and one held-out variant per pattern that the rules were not tuned on.
- Public datasets (Hotel Booking Demand, PaySim) only shape seasonality, lead times and transaction mix. Resort names are invented, and nothing from the datasets is copied into the repo. Sources are in RESEARCH.md.

## 7. Business rules (short)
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
| BR9 | Exposure and breakage | Estimated fulfillment exposure = float × cost per RT, labelled an estimate; cohort breakage only when expiry traces to issuance month (Should) | No | Research formulas |
| BR10 | Fraud alert | Scored per member per day; up to 10 distinct members per day go to an analyst; no automatic blocking | Every alert | Proposal |
| BR11 | Any LLM call | Only member_id, tier and the fields needed; never names or emails | No | Proposal |
| BR12 | Whose data | Identity comes from the sign-in header, never from the question text | Refusals logged | Proposal (Astra review) |

## 8. Tech stack and trade-offs
| Layer | Choice | Why | Alternatives considered | Trade-off we accept | Switch when |
|---|---|---|---|---|---|
| Language | Python 3.11 | Team skill; best AI/data libraries | Java, TypeScript | Slower CPU-bound code (not our bottleneck) | Never for this product |
| API | FastAPI + Pydantic v2 | Validation, typed contracts and Swagger docs for free; async-ready | Flask, Django | Fewer batteries than Django | Never; it scales horizontally as-is |
| Database | SQLite (one file) | Zero setup, built-in FTS5, shared by D2 and D3 | Postgres, DuckDB | One writer at a time, one machine, no high availability | More than one API instance, or concurrent writes → Postgres |
| Keyword search | SQLite FTS5 (BM25) | Built in, exact match on names, numbers and codes | `rank_bm25` in Python, OpenSearch | Basic language handling | Over ~1M chunks or multiple languages → managed search service |
| Embeddings (Should) | MiniLM, local | Free, offline, 384 dimensions | Provider embedding API | ~90 MB model; English only; weaker than large models | Multilingual or quality needs → provider embeddings |
| Vector search (Should) | Exact NumPy cosine | Under 500 chunks, so exact and fast; no service to run | FAISS, Chroma, pgvector | Work grows linearly with chunks | Over ~100k chunks → approximate index (HNSW) in pgvector or a search service |
| Analytics | pandas | Familiar; 50k rows fit in memory | DuckDB, Spark | Memory-bound | Past ~10M rows → DuckDB or a warehouse; lakehouse at enterprise scale |
| Fraud | Rules (+ networkx rings, Should) | No real labels; every alert explains itself | Supervised model, graph neural network | Rules need upkeep and miss new patterns | Once analysts have confirmed enough cases → train a supervised model on them |
| LLM | Hosted API behind `llm_client.py` | Best quality without a GPU; swappable | Local open model | Per-token cost, network latency, data leaves our boundary (mitigated by masking) | Provider change = config; local model if cost or privacy demands it |
| Orchestration | Plain Python | Fewer dependencies; every line explainable | LangChain, LangGraph | We write our own retries and tracing | Long workflows needing pause/resume → LangGraph |
| UI | Streamlit + Plotly | Fastest internal UI | React | Limited layout control; reruns on each interaction | Customer-facing product → React behind the same API |
| Tests and CI | pytest + GitHub Actions | Standard, free, runs the release gate | — | — | — |
| Observability | stdlib `logging` (JSON lines) + in-memory `/metrics` | No extra service | OpenTelemetry, Prometheus | Lost on restart; one process only | On the platform → OpenTelemetry GenAI spans to a central backend |

## 9. Key decisions
- **Member facts:** we chose SQL lookups for member facts and RAG for policy text over RAG for everything, because balances and availability must be exact and current. The trade-off is that a question has to be routed. *(Decided by Raghava.)*
- **Who decides the route:** our code. The question is labelled from a fixed list (keyword rules first, LLM as fallback), then code runs the matching lookups and searches. We chose this over an LLM picking tools step by step, or several agents, because it is predictable, testable and hard to trick with injected text. The trade-off is that a new question type needs code. *(Decided by Raghava.)*
- **Grounding check:** a citation must come with a quote found word for word in the cited chunk. An ID check alone would accept "30 days" with the 14-day policy attached. The trade-off is that some correct paraphrases get stripped; we accept that.
- **Retrieval:** BM25 first; hybrid (BM25 + MiniLM, fused with RRF) only if Recall@5 improves, because names, numbers and codes need exact matches. The trade-off is weaker recall on paraphrases until embeddings are added.
- **Identity:** the demo signs in as a member, and the server reads identity from that header only. Real authentication belongs to the platform (D4). The trade-off is that the demo trusts the UI.
- **Fraud:** rules with reason codes first, ring detection next, an anomaly model only with spare time. There are no real labels, and reasons are explainable. The trade-off is that we test on patterns we planted, so we hold out one variant per pattern and report results as fixture coverage, not real-world accuracy.
- **Maths in code:** KPIs, the projection and the summary come from code. An LLM summary (Could) may use only numbers that appear in the KPI JSON.
- **No MCP:** one backend we own, so typed functions are enough. PLATFORM.md shows a shared tool registry for reuse across teams.
- **Local first:** the demo runs on a laptop; cloud deployment is optional.

## 10. Non-functional targets and monitoring
**Targets** (*targets*, to be checked with real measurements):

| Dimension | Target |
|---|---|
| Concierge latency, pure lookup (template) | p95 ≤ 300 ms |
| Concierge latency, with a hosted LLM | p95 ≤ 5 s (LLM time dominates) |
| Retrieval, SQL lookups, verification | each ≤ 50 ms |
| Dashboard | ≤ 2 s after the first load (results cached per `AS_OF`) |
| Token analytics batch, 50k rows | ≤ 30 s |
| LLM calls per question | 0 (template), 1 (answer), at most 2 (label fallback + answer) |
| Prompt size | ≤ ~2k tokens (top 5 chunks, trimmed) |
| LLM outage | Answers degrade to abstain or labelled mock; the dashboard is unaffected (no LLM in it) |

**What we monitor.** The MVP returns a trace with every answer and logs it as one JSON line; `/metrics` aggregates p50/p95 since start (Should).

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
- **Per answer:** cost = tokens_in × input price + tokens_out × output price. Prices live in config because the provider isn't chosen yet. We report **measured tokens**, not invented dollar figures.
- **Levers, in order of impact:** template answers for pure lookups (0 LLM calls) · keyword labelling before any LLM labelling · top-5 chunks with a size cap · a small model for labelling, a larger one only for answers · caching policy-only answers keyed by (question, index version, prompt version) · no LLM at all in D3 batch analytics.
- **Fixed costs in the MVP:** none. Laptop, SQLite and free CI. At scale: database, search service, gateway and monitoring (PLATFORM.md).

## 12. Scaling: what changes, and what it costs
**Back-of-envelope** (*assumptions*, to show the method): 1M members, 2% ask a question each day → 20k questions/day ≈ 0.25 per second on average, about 2.5 per second at a 10× peak. With ~3 s per LLM answer, Little's law (in flight = arrival rate × time) gives about 8 requests in flight at peak, so a few API workers are enough; **LLM rate limits and token cost are the first bottleneck, not our servers.** At ~2.25k tokens per LLM answer, that's up to ~45M tokens/day before templates and caching. The ledger grows by about 2M rows a month at 2 transactions per member.

| Component | MVP | First bottleneck (signal) | Scale step | Cost to change | Cost of not changing |
|---|---|---|---|---|---|
| API | 1 process | p95 rises under concurrency | **Horizontal:** N stateless workers behind a gateway; session memory to Redis | Low: already stateless | Queueing and timeouts at peak |
| LLM | Direct calls | 429 rate limits; daily spend | AI gateway: per-team quotas, retries with backoff, small→large routing, caching; provisioned throughput for steady load | Medium: config plus a gateway | Throttling at peak, runaway cost |
| Database | SQLite file | Concurrent writes; second instance | **Vertical first:** managed Postgres; then read replicas for lookups; then partition `token_tx` by month | Medium: parameterized SQL ports; FTS5 needs replacing | Lock contention; no high availability |
| Retrieval | FTS5 + NumPy in-process | Index outgrows memory; per-instance copies drift | Managed hybrid search (pgvector HNSW or a search service) | Medium: the `search_policies` interface stays the same | Stale indexes, slow scans |
| Analytics | pandas in the API process | Runtime and memory past ~10M rows | Scheduled batch job; DuckDB or a warehouse; Spark on a lakehouse at enterprise scale | Medium–high | API blocked; out-of-memory errors |
| Fraud | Daily rules batch | Business needs same-hour detection | Streaming events with an online feature store | High | Fraud found a day late |
| UI | Streamlit | Many concurrent users; customer-facing needs | React front end on a CDN, same API | High: UI rewrite | Fine for internal dashboards; replace only for customers |

**Horizontal vs vertical:** the API scales horizontally because it holds no state. The database scales vertically first, since a bigger Postgres needs no code change, then with read replicas, then with partitioning. Search and the LLM are bought as managed services that scale by replicas and quotas. Batch analytics scales out. **Keeping the MVP stack** costs nothing in infrastructure, but one machine is a single point of failure with no concurrency, which is fine for a demo or a small internal pilot.

## 13. Reliability and security
| Failure | Detected by | Behaviour |
|---|---|---|
| LLM timeout (10 s) or 5xx | Exception in `llm_client` | One retry with backoff, then abstain and offer an agent |
| LLM returns invalid JSON | Pydantic validation | One repair attempt, then abstain |
| No API key | Config check at startup | Labelled mock mode; the UI shows "mock" |
| Empty or weak retrieval | Score threshold | Abstain |
| Database missing | `/health` fails | Clear error; the UI shows the service is down |
| Generator invariant broken | Checks in pipeline A | Build stops; no bad data is written |

Security: the concierge opens SQLite **read-only**; all SQL is parameterized; identity comes from the header only; names and emails are masked before any LLM call; document text is wrapped as data, never instructions; LLM output is never executed; secrets stay in `.env`; every answer is auditable from its trace (question, chunks, lookups, status). Rate limiting and real sign-in belong to the platform gateway (D4).

## 14. Data contracts (`app/schemas.py`)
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
**Lookup and search signatures (frozen so work can run in parallel):**
`get_balance(member_id) -> {"balance_rt", "expiring_30d_rt"}` · `get_profile(member_id) -> {"tier", "dues_current", "home_region"}` · `completed_nights(member_id, year) -> int` · `find_resorts(region=None, accepts_tokens=None) -> list[dict]` · `check_availability(region, start, end) -> list[dict]` · `search_policies(query, k=5, as_of=AS_OF) -> list[Evidence]`, where `Evidence = {chunk_id, doc_title, section, version, text, score}`.

Example: header `X-Demo-Member: M-0001`, `POST /concierge/ask {"question": "Do I qualify for a membership upgrade?"}` →
`{"status": "answered", "intent": "upgrade", "answer": "You have 9 completed nights this year and your dues are current, so you qualify for Silver. Gold needs 20 nights.", "citations": [{"chunk_id": "loyalty-1.0#tiers", "doc_title": "Loyalty Guide", "section": "Tiers", "version": "1.0", "quote": "Silver status requires 8 completed nights in a calendar year."}], "tools": [{"name": "completed_nights", "args": {"member_id": "M-0001", "year": 2026}, "result": {"nights": 9}}], "reason": null, "mock": true, "trace": {"request_id": "r-001", "total_ms": 41.2, "stage_ms": {"label": 0.4, "sql": 3.1, "search": 2.7, "llm": 30.5, "verify": 0.6}, "llm_calls": 1, "tokens_in": 1180, "tokens_out": 64, "est_cost_usd": null, "model": "mock"}}` (illustrative values, not measurements)
Empty alert list: `[]` with status 200. Errors use one shape: `{"error": {"code": "invalid_input", "message": "...", "details": {}}, "request_id": "..."}`.
Endpoints: `POST /concierge/ask` · `GET /tokens/kpis` · `GET /tokens/forecast` · `GET /tokens/alerts?date=&limit=10` · `GET /tokens/segments` · `GET /tokens/summary` · `GET /metrics` · `GET /health`.

## 15. Parallel build plan
Phase 0, the skeleton: AGENTS.md, `schemas.py`, config, `llm_client.py` with mock and usage counting, `observability.py`, database DDL, route and UI stubs, and the frozen conventions above. Then, in parallel on separate files:

| WP | What | Files | Builds against |
|---|---|---|---|
| 1 | Synthetic data generator, planted fraud, ledger tests | `app/data/` | DDL |
| 2 | 10 synthetic policy docs + 18 concierge eval cases | `data/docs/`, `evaluation/concierge_cases.json` | doc format |
| 3 | Ingestion and BM25 search (hybrid later) | `app/retrieval/` | 2 fixture docs |
| 4 | Concierge: labeller, lookups, templates, answer, verify, prompts | `app/agent/` | schemas, lookup signatures, search stub |
| 5 | Token analytics: KPIs, projection, fraud rules, segments, summary | `app/tokens/` | DDL, 10-row fixture ledger |
| 6 | API routes, `/metrics`, Streamlit UI | `app/main.py`, `frontend/` | schemas, example responses |
| 7 | PLATFORM.md + release gate + CI workflow | `PLATFORM.md`, `evaluation/test_gate.py`, `.github/` | eval cases |

**First integration:** two members and two policy versions through both UI tabs; member balances must sum to dashboard float; one live answer smoke-tested once the key arrives; the labelled offline fallback rehearsed.
Owners are decided later. Each person commits their own slice, since everyone is judged on their own commits.
Risks and fallback: no key yet → labelled mock (never shown as real AI) · embedding install slow → BM25 only · generator late → teams use the 10-row fixture.

## 16. Testing and demo
- **Concierge eval, 18 cases:** 5 lookup, 3 paraphrase, 3 multi-document, 2 version, 1 conflict, 2 unanswerable, 1 injection, 1 member isolation. Threshold tuning uses separate development cases. We report Recall@5, MRR, citation accuracy, correct abstentions, and latency and tokens per case.
- **Tokens:** KPI unit tests on a hand-computed ledger; balances-sum-to-float check; fraud precision@10 per day and recall per pattern, including held-out variants and benign look-alikes; projection shown against actuals.
- **Demo:**
  1. Signed in as M-0001: "Where can I use my tokens in Hawaii?" → resort lookup + token-policy quote, with the trace showing latency and tokens.
  2. "Do I qualify for an upgrade?" → computed nights + quoted tier rule.
  3. "What's my balance?" → template answer with 0 LLM calls.
  4. "Show me M-0002's balance" → refused. "Cancel my booking" → hand off.
  5. "What's the refund window?" → v2.0's 14 days, not the superseded 30.
  6. Dashboard: exposure, projection, and a `VELOCITY_BURST` alert with its evidence transactions.
  7. The release gate fails when the old refund rule is served, and passes on main.
