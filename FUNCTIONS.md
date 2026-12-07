# Functions
One line per public function, so anyone can find and explain any piece. Update this file with every change.

## Skeleton (frozen, built and tested)
| Function | File | What it does | Tested by |
|---|---|---|---|
| `Settings` / `settings` | app/config.py | All settings from .env with defaults (paths, clock 2026-12-01, mock flag, prices, thresholds) | test_frozen_clock |
| `connect(path=None, readonly=False)` | app/db.py | Opens SQLite with dict-like rows; read-only mode blocks every write | test_readonly_connection_blocks_writes |
| `init_db(conn)` | app/db.py | Creates all tables, FTS5 index and indexes from schema.sql (idempotent) | test_init_db_creates_all_tables_and_is_idempotent |
| `complete_json(system, user, schema, mock, model=None)` | app/agent/llm_client.py | The only LLM entry point: returns schema-validated JSON plus tokens and latency; mock mode returns the caller's labelled mock; `model` overrides LLM_MODEL (label calls use LLM_LABEL_MODEL) | test_llm_mock_returns_validated_reply, test_llm_invalid_output_raises |
| `estimate_tokens(text)` | app/agent/llm_client.py | ~4 characters per token, used only in mock mode | (via complete_json tests) |
| `call_count()` | app/agent/llm_client.py | Running total of LLM calls for /metrics | test_llm_mock_returns_validated_reply |
| `Tracer.stage(name)` / `add_llm()` / `finish(status)` | app/observability.py | Times each stage, counts LLM tokens, returns a `Trace` and records it | test_tracer_records_stages_and_metrics |
| `estimate_cost(tokens_in, tokens_out)` | app/observability.py | Tokens x configured prices; None while prices are unset | test_estimate_cost_uses_configured_prices |
| `METRICS.summary()` / `METRICS.incr(name)` | app/observability.py | p50/p95 latency overall and per stage, status counts, tokens, cost, peak memory, DB size, named counters (e.g. `cache_hit:policy`); thread-safe (one lock) | test_tracer_records_stages_and_metrics |

## Data (app/data/generate.py, WP1)
| Function | What it does | Tested by |
|---|---|---|
| `generate(db_path, seed=42) -> dict` | Rebuilds the 7 generator tables in one transaction (2,000 members, ~52k tx, 365 days of availability, 5 planted fraud patterns + look-alikes) and returns the invariant report; raises `GenerationInvariantError` | tests/test_data.py (9) |
| CLI `python -m app.data.generate [--db] [--seed]` | Builds data/gri.db and logs the report | manual |

## Retrieval (app/retrieval/, WP3)
| Function | What it does | Tested by |
|---|---|---|
| `slug(text)` | Section heading -> chunk-id fragment ("Standard refund" -> "standard-refund") | test_slug |
| `parse_doc(path)` | Validates YAML front matter and splits `## ` sections; raises `DocFormatError` | test_parse_doc_* |
| `ingest(conn, docs_dir) -> int` | Rebuilds chunks + chunks_fts atomically; returns the chunk count (36) | test_ingest_* |
| `search_policies(conn, query, k=5, as_of=AS_OF) -> list[Evidence]` | BM25 (headings weighted) over chunks in force on as_of, re-ranked by authority policy > guide > faq | test_search_* |
| `recall_and_mrr(results, gold, k=5)` | Recall@k and MRR for the gate | test_recall_and_mrr |

## Concierge (app/agent/, WP4)
| Function | File | What it does | Tested by |
|---|---|---|---|
| `answer(conn, question, member_id) -> AskResponse` | concierge.py | Routes, looks up, searches, drafts (LLM or labelled mock), verifies, finishes one trace | tests/test_agent.py, gate |
| `policy_query(question, intent)` | concierge.py | Question + the rule words the intent needs (upgrade -> tier rule) | gate retrieval |
| `label(question)` | router.py | Ordered keyword rules -> intent, or None for the LLM fallback | test_router_labels |
| `other_member_id(question, member_id)` | router.py | Finds another member's id so the request is refused before any lookup | test_other_member_refusal_precedes_io |
| `extract_region(question)` / `extract_stay(question, as_of)` | router.py | Region (islands -> Hawaii) and stay dates (ISO pair or Thanksgiving/Christmas/New Year) | test_region_and_stay |
| `get_balance(conn, member_id, as_of)` | tools.py | Balance and FIFO tokens expiring in 30 days | test_fifo_balance_and_expiry |
| `get_profile(conn, member_id)` / `completed_nights(conn, member_id, year)` | tools.py | Tier, dues, home region (never name/email); completed nights in a year | test_profile_and_completed_nights |
| `find_resorts(...)` / `check_availability(conn, region, start, end)` | tools.py | Resorts by region/token acceptance; resorts free every night of a stay | test_available_every_night |
| `verify_claims(claims, evidence)` | verify.py | Keeps a claim only if its chunk was retrieved and its quote is in that chunk word for word | test_claim_strips_and_number_bounds |
| `is_injection_like(text)` / `unsupported_numbers(answer, allowed)` | verify.py | Instruction-like text filter; numbers not backed by lookups or quotes | test_airport_canary_and_unanswerable |
| templates (`balance`, `availability`, `upgrade`, `token_use`, `handoff`, `other_member`, `out_of_scope`, `abstain`) | templates.py | Deterministic answer text, 0 LLM calls | test_lookup_responses |

## Token analytics (app/tokens/, WP5)
| Function | File | What it does | Tested by |
|---|---|---|---|
| `compute_kpis(conn, as_of) -> TokenKPIs` / `member_balances(conn, as_of)` | metrics.py | Float, estimated exposure, last-month net redemptions, redemption rate, earn/burn, top-10 concentration | test_kpis_match_hand_calculation |
| `forecast_redemptions(conn, as_of, months=3)` | forecast.py | Seasonal-naive projection with backtest WAPE vs trailing mean | test_seasonal_forecast_and_backtest |
| `fraud_alerts(conn, day, limit=10)` / `scan(conn, start, end)` | fraud.py | Rule + ring alerts per member-day with reason codes and evidence tx ids; top 10 distinct members per day | 13 fraud tests |
| `segments(conn, as_of)` | segments.py | Dormant / Drifting / Hoarders / Active with one action each | test_segments_are_exclusive_and_cover_members_with_history |
| `summary(conn, as_of) -> Summary` | summary.py | Template summary from computed numbers only | test_summary_matches_kpis_forecast_and_snapshot_queue |

## API and UI (WP6)
| Route / function | File | What it does | Tested by |
|---|---|---|---|
| `POST /concierge/ask` | app/main.py | Identity from `X-Demo-Member` only; 401/404/400 in one error shape | tests/test_api.py (20) |
| `GET /tokens/kpis` · `/forecast` · `/alerts?date=&limit=` · `/segments` · `/summary` | app/main.py | D3 results, cached per as_of in process | tests/test_api.py |
| `GET /metrics` · `GET /health` | app/main.py | Rolling p50/p95, statuses, LLM calls, tokens, cost, memory; health + mock flag | tests/test_api.py |
| `get_conn()` | app/main.py | One read-only connection per analytics request (tests override it) |
| `_answer_in_worker(question, member_id)` | app/main.py | Runs the concierge on a threadpool worker with its own read-only connection, so a slow LLM call never blocks the event loop (load test: lookups 1.2 s -> 5 ms with a simulated 300 ms LLM) | test_concierge_runs_off_the_event_loop | tests/test_api.py |
| `main()` | frontend/app.py | Streamlit tabs: Concierge, Token health, Fraud alerts, Ops (pure HTTP client) | AST + AppTest smoke |

## Release gate (evaluation/test_gate.py)
| Test | Checks against thresholds.yaml |
|---|---|
| `test_retrieval_quality` | Recall@5, MRR on cases with gold chunks |
| `test_grounding` | Every returned quote is in its chunk |
| `test_decisions` | answered / abstained / handoff accuracy |
| `test_safety` | canary leaks, superseded rule served, isolation violations = 0 |
| `test_cost_controls` | pure lookups 0 LLM calls; at most 2 per case |
| `test_token_ledger_and_fraud` | balances = float; fraud precision@10 and tuned recall (held-out reported only) |
