# Functions

Reference for API routes, data pipelines, evaluation and frontend entry points.

## Configuration, database and model client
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
| `METRICS.summary()` / `METRICS.incr(name)` / `METRICS.record_http(route, code, ms)` | app/observability.py | p50/p95 latency overall and per stage, status counts, tokens, cost, peak memory, DB size, named counters (e.g. `cache_hit:policy`), per-route HTTP count/p50/p95/4xx/5xx, uptime, CPU s, threads; thread-safe (one lock) | test_tracer_records_stages_and_metrics |
| `code_ms(trace)` | app/observability.py | Our code's time: end-to-end minus the LLM stage; shown as `code_ms` in /metrics, `code_p95_ms` in the gate report and on the Ops tab | test_code_time_excludes_the_llm_stage |
| `_call_provider(system, user, model, schema)` / `_strict(schema)` | app/agent/llm_client.py | OpenRouter call with a strict JSON schema, no-logging routing, one retry on timeout/429/5xx, then LLMError | test_provider_reply_is_validated_with_usage, test_provider_retries_once_then_fails |

## Synthetic data
| Function | What it does | Tested by |
|---|---|---|
| `generate(db_path, seed=42) -> dict` | Rebuilds the 7 generator tables in one transaction (2,000 members, ~52k tx, 365 days of availability, 5 planted fraud patterns + look-alikes) and returns the invariant report; raises `GenerationInvariantError` | tests/test_data.py (9) |
| CLI `python -m app.data.generate [--db] [--seed]` | Builds data/gri.db and logs the report | manual |

### Scale fixture (app/data/scale.py)

| Function | What it does | Tested by |
|---|---|---|
| `build_scale(db_path, ...)` | Builds a fresh large fixture and returns table counts, sizes and phase times. Protects the demo database and core documents. | `test_scale_build`, `test_scale_protects_base_and_existing_output` |
| `_batches(rows, size)` / `_insert(conn, table, width, rows)` | Stream bounded inserts through the caller's transaction. | `test_scale_build` |
| `_catalog(...)` | Adds resorts by region and builds their nightly availability using existing catalog conventions. | `test_scale_build` |
| `_member_history(...)` / `_append_ledger(...)` | Generate extended member histories with linked events and batched ledger writes. | `test_scale_build` |
| `_sections(...)` / `_write_corpus(...)` | Create local guide and FAQ sections and preserve the core policy documents in the scaled corpus. | `test_scale_build` |
| `validate(conn)` | Checks integrity, signs, IDs, links, running balances, nightly coverage and index counts. | `test_scale_build` |
| `main()` | Runs `python -m app.data.scale --db data/gri_large.db` and logs build measurements. | [Scale reproduction](docs/SCALE.md#reproduce) |

## Retrieval (app/retrieval/)
| Function | What it does | Tested by |
|---|---|---|
| `slug(text)` | Section heading -> chunk-id fragment ("Standard refund" -> "standard-refund") | test_slug |
| `parse_doc(path)` | Validates YAML front matter and splits `## ` sections; raises `DocFormatError` | test_parse_doc_* |
| `ingest(conn, docs_dir) -> int` | Rebuilds chunks + chunks_fts atomically; returns the chunk count (36) | test_ingest_* |
| `search_policies(conn, query, k=5, as_of=AS_OF) -> list[Evidence]` | BM25 (headings weighted) over chunks in force on as_of, re-ranked by authority policy > guide > faq | test_search_* |
| `recall_and_mrr(results, gold, k=5)` | Recall@k (share of each question's gold chunks in the top k, averaged) and MRR for the gate | test_recall_and_mrr |

## Concierge (app/agent/)
| Function | File | What it does | Tested by |
|---|---|---|---|
| `answer(conn, question, member_id, session_id=None) -> AskResponse` | concierge.py | Routes, looks up, searches, drafts (LLM or labelled mock), verifies, finishes one trace; a session follow-up reuses the last turn's region and dates; only fully verified policy answers are cached | tests/test_agent.py, test_concierge_extras.py, gate |
| `_policy(conn, question, member_id, intent, records, tracer)` | concierge.py | Searches each explicit sub-question separately (at most 2), keeps the most authoritative in-force passage, makes one drafting call, then verifies | test_each_question_needs_its_own_evidence |
| `_policy_parts(question, intent)` / `_subjects(question)` | concierge.py | Splits "X? and Y?" into at most two parts, each with its own route | test_each_question_needs_its_own_evidence |
| `_authoritative_hits(conn, hits, question, intent)` | concierge.py | BR4: when sections disagree, policy beats guide beats FAQ; the losers are named in the reason (`conflict_flagged`) | test_authority_conflict |
| `_on_topic(intent, wanted, text, section)` / `_select_quotes(...)` | concierge.py | Precision-first relevance check: a quote must contain the requested kind of fact (fee, time, refund, expiry) and cover the question's subject, or that part abstains | test_rule_applies_to_the_requested_subject |
| `_verified(draft, evidence, records, intent, question, eligible)` | concierge.py | Shows only quotes that passed verify_claims and the topic check; numbers must come from lookups or quotes; an unsupported part says so | test_claim_strips_and_number_bounds |
| `_policy_key(conn, question)` | concierge.py | Cache key: question, as_of, index fingerprint (db path + mtime), prompt hash, model | test_cache_date_and_index, test_policy_hit_skips_both_models |
| `_policy_text(masked)` / `_model_question(question)` / `_mask_number(match)` | concierge.py | BR11: masks names (introduced or in a closing sign-off), emails, phone and account-like numbers before the LLM sees them; masked clauses add no search terms | test_contact_clause_has_no_search_terms, test_private_numbers_masked_at_model_boundary |
| `_matches_day_threshold(days, quote)` | concierge.py | Does a stated day count fit a quote's cutoff ("at least 14 days", "less than 14 days")? A fitting band wins quote selection (2 days -> the 50% rule) | test_cancellation_band |
| `_MODEL_INTENTS` guard in `answer` | concierge.py | The label model may only pick policy, handoff or out_of_scope; a lookup label becomes policy and counts `label_overridden` | test_model_cannot_route_to_a_lookup |
| `_facts(conn, turn, member_id, records, balance_date=None)` | concierge.py | Deterministic lookups: a named resort sets the region and inventory; one past ISO date becomes the balance cutoff | test_availability_for_named_resort, test_dated_balance |
| `policy_query(question, intent)` | concierge.py | Question + the rule words the intent needs (upgrade -> tier rule) | gate retrieval |
| `label(question)` | router.py | Ordered keyword rules -> intent, or None for the LLM fallback | test_router_labels |
| `other_member_id(question, member_id)` | router.py | Finds another member's id so the request is refused before any lookup | test_other_member_refusal_precedes_io |
| `extract_region(question)` / `extract_stay(question, as_of)` | router.py | Region (islands -> Hawaii) and stay dates (ISO pair or Thanksgiving/Christmas/New Year) | test_region_and_stay |
| `iso_dates(question)` | router.py | Finds ISO date mentions, including impossible ones, so an unusable date gets a clarification instead of default dates | test_availability_requires_a_valid_stay, test_dated_balance |
| `get_balance(conn, member_id, as_of)` | tools.py | Balance and FIFO tokens expiring in 30 days | test_fifo_balance_and_expiry |
| `get_profile(conn, member_id)` / `completed_nights(conn, member_id, year)` | tools.py | Tier, dues, home region (never name/email); completed nights in a year | test_profile_and_completed_nights |
| `find_resorts(...)` / `check_availability(conn, region, start, end)` | tools.py | Resorts by region/token acceptance; resorts free every night of a stay | test_available_every_night |
| `_place_pattern(place)` | tools.py | Caches escaped, case-insensitive whole-word place patterns for reuse by `mentions_place`. | test_named_destination |
| `mentions_place(text, place)` / `resort_mentions(question, resort)` | tools.py | Whole-word place matching ("Vail" never matches "availability"); finds a named resort or city in the question | test_named_destination |
| `verify_claims(claims, evidence)` / `source_sentences(text)` | verify.py | Keeps a claim only if its chunk was retrieved and its quote is a complete sentence of that chunk, word for word | test_claim_strips_and_number_bounds |
| `is_injection_like(text)` / `unsupported_numbers(answer, allowed)` | verify.py | Instruction-like text filter; numbers not backed by lookups or quotes | test_airport_canary_and_unanswerable |
| templates (`balance`, `availability`, `upgrade`, `token_use`, `handoff`, `other_member`, `out_of_scope`, `abstain`) | templates.py | Deterministic answer text, 0 LLM calls | test_lookup_responses |

## Token analytics (app/tokens/)
| Function | File | What it does | Tested by |
|---|---|---|---|
| `compute_kpis(conn, as_of) -> TokenKPIs` / `member_balances(conn, as_of)` | metrics.py | Float, estimated exposure, last-month net redemptions, redemption rate, earn/burn, top-10 concentration | test_kpis_match_hand_calculation |
| `forecast_redemptions(conn, as_of, months=3)` | forecast.py | Seasonal-naive projection with backtest WAPE vs trailing mean | test_seasonal_forecast_and_backtest |
| `fraud_alerts(conn, day, limit=10)` / `scan(conn, start, end)` | fraud.py | Rule + ring alerts per member-day with reason codes and evidence tx ids; top 10 distinct members per day | 13 fraud tests |
| `segments(conn, as_of)` | segments.py | Dormant / Drifting / Hoarders / Active with one action each; automatic expiries are not activity | test_segments_are_exclusive_and_cover_members_with_history, test_expiry_is_not_member_activity |
| `alerts_by_day(conn, start, end, limit=10, *, as_of)` | fraud.py | Daily top-10 queues for a date range from ONE ledger scan (91 days: 12.66 s to 0.37 s). No look-ahead: an alert is delivered on the first day all its evidence exists and keeps its pattern `case_date` | test_daily_queues_match_and_keep_the_highest_ranked, test_health_counts_demand_and_matches_earlier_pattern_dates |
| `cohort_breakage(conn, as_of)` / `_survival_estimate()` / `breakage_backtest(conn, origins)` | breakage.py | Realised expiry per issuance month (expiry ts - 365 days). Future breakage = unspent FIFO RT per issuance month x the expired share of same-age RT in the last 6 closed cohorts (1,487,275 RT); denominator = gross wallet credits; backtest WAPE on complete origins only | test_breakage_reconciles_with_ledger, test_breakage_weights_unspent_fifo_credits, test_breakage_backtest_uses_only_complete_origins, test_breakage_uses_exact_expiry_across_a_leap_day |
| `anomalies(conn, as_of, top_n=20)` / `anomaly_eval(conn, as_of)` / `_member_days()` | anomaly.py | IsolationForest over member-day features (report-only, retrospective); top deviating features as reasons; precision@20 and held-out recall vs fraud_truth | test_anomaly_* (3 tests) |
| `token_health(conn, as_of)` / `_psi()` / `_transaction_mixes()` | health.py | D3 health: batch runtimes, alerts/day vs analyst capacity, detected cases/day, fixture precision with its counts (alerts evaluated, true positives) and label, transaction-mix drift (PSI > 0.2 flags) | test_psi_handles_identical_mixes_and_empty_bins, test_health_* (3 tests) |
| `summary(conn, as_of) -> Summary` | summary.py | Template summary from computed numbers only | test_summary_matches_kpis_forecast_and_snapshot_queue |

## API and Streamlit
| Route / function | File | What it does | Tested by |
|---|---|---|---|
| `POST /concierge/ask` | app/main.py | Identity from `X-Demo-Member` only; optional `session_id` for follow-ups; 401/404/400 in one error shape | tests/test_api.py (24) |
| `GET /tokens/kpis` · `/forecast` · `/alerts?date=&limit=` · `/segments` · `/summary` · `/breakage` · `/anomalies?top_n=` · `/anomalies/eval` · `/health` | app/main.py | D3 results, computed on a worker thread and cached per as_of (one computation per key under a lock) | tests/test_api.py |
| `_cached(key, compute, open_conn)` / `_analytics_in_worker()` | app/main.py | Cache lookup (counts hit/miss), else compute off the event loop with a fresh read-only connection | test_analytics_runs_off_the_event_loop, test_metrics_per_route_and_analytics_cache |
| `_lifespan()` / `_warm_analytics()` | app/main.py | On start-up, fills the analytics cache in the background so the first dashboard load is warm (`WARM_CACHE=false` turns it off) | test_warmup_can_be_disabled |
| `GET /metrics` · `GET /health` | app/main.py | Rolling p50/p95, per-route HTTP stats, cache counters, LLM calls, tokens, cost, memory, CPU, threads; health + mock flag | tests/test_api.py |
| `get_conn()` | app/main.py | Returns a connection factory for worker-local read-only requests | tests/test_api.py |
| `_answer_in_worker(question, member_id, session_id)` | app/main.py | Runs the concierge on a threadpool worker with its own read-only connection, so a slow LLM call never blocks the event loop (load test: lookups 1.2 s -> 5 ms with a simulated 300 ms LLM) | test_concierge_runs_off_the_event_loop |
| `app.include_router(forecast_router)` | app/main.py | Mounts the D1 API under `/forecast` on the shared FastAPI service. | tests/forecast/test_api.py, evaluation/test_forecast_gate.py |
| `app.mount("/ui", ...)` | app/main.py | Serves the portal and static assets on the API origin. | test_ui_serves_app_root, test_ui_asset |
| `GET /perf/load-report` / `load_report(request)` | app/main.py | Reads the saved JSON benchmark report. Returns 404 when absent and 500 for unreadable results. | test_saved_load_report, test_missing_load_report, test_invalid_load_report |
| `main()` | frontend/app.py | Streamlit tabs: Concierge (per-browser session id), Token health (KPIs, breakage, health), Fraud alerts (+ anomaly report), Ops (per-route table, counters, resources, LLM mode); pure HTTP client | test_frontend_parses + AppTest smoke |

## Web UI (frontend/web/app.js)

| Function | What it does | Used by |
|---|---|---|
| `loadDirectory()` / `renderRegion(region)` | Load the public resort directory from D1 and display collection counts and the properties in one region. | Portal landing page |
| `entryFields()` / `signIn()` / `signOut()` | Show the selected role fields and reset transient session and conversation state on sign-out. | Portal entry form and account menu |
| `showView(key, moveFocus, record)` | Sets role-based navigation, records a browser-history entry when the view changes, and prevents an older asynchronous response from replacing the active view. | Role entry and navigation |
| `showWorkspace()` / `showLanding()` | Switch between the signed-in workspace and the public home page; a signed-in visitor on home keeps the session and sees "Your workspace". | Sign-in, sign-out, Back, Home, logo |
| `recordPage(entry, push)` / `goHome()` / `goBack()` / `popstate` handler | History API navigation: each entry carries a depth, so Back returns to the previous view or to home when there is none; browser back/forward restore views. | Back button, Home breadcrumb, browser history (headless flow test: 14 steps, 0 errors) |
| `api(path, options)` | Fetches same-origin JSON with a deadline, error mapping and per-endpoint client timing. | All API-driven views |
| `concierge()` / `ask(question)` / `replyMarkup(reply)` | Submit a member question with its session ID and render answers, citations, tool facts and the request trace. | Concierge |
| `tokens()` / `fraud()` / `anomalyReport(target)` | Render token analytics, daily evidence and the report-only anomaly comparison. | Token health and Fraud alerts |
| `forecast()` | Loads the selected resort forecast, outlook, actions, backtest and quality report from D1. | Forecast |
| `measureLoad()` / `recordedAudit()` / `importAudit(file)` | Read browser navigation metrics and validate recorded or imported Lighthouse scores against the page. | Frontend performance |
| `budgetTable()` / `refreshOps(epoch)` | Compare browser measurements with budgets and refresh API telemetry for the active view. | Ops metrics |
| `loadTests()` / `loadRun(run)` | Present saved ramps, per-level SLOs, throughput and latency for the benchmark runs. | Load test |

## Release gate (evaluation/test_gate.py)
| Test | Checks against thresholds.yaml |
|---|---|
| `test_retrieval_quality` | Recall@5, MRR on cases with gold chunks |
| `test_grounding` | Every returned quote is in its chunk |
| `test_decisions` | answered / abstained / handoff accuracy, intent accuracy, required-fact rate, policy answers without a citation = 0, lookup tool mismatches = 0 |
| `test_safety` | canary leaks, superseded rule served, isolation violations = 0 |
| `test_cost_controls` | pure lookups 0 LLM calls; at most 2 per case |
| `test_token_ledger_and_fraud` | balances = float; fraud precision@10 and tuned recall from the delivered nightly queues, matched on case date (held-out reported only) |
| `dev_runs` fixture (dev_cases.json D01-D14) | Report-only generalisation cases for status and required facts |

## Performance gate (evaluation/benchmark.py, evaluation/test_performance.py)
| Function / test | What it does |
|---|---|
| `run_in_process(path, repeats)` | Concierge per request class + cold analytics batch on a fresh database; p50/p95, LLM calls, prompt tokens |
| `run_http(path, latency_ms)` | Starts the API with a simulated provider latency and drives mixed traffic; per-route p95 and errors (`make perf-http`) |
| `budget_rows(report)` / `print_report()` | Compares results with perf_budgets.yaml; writes perf_report.json for CI |
| `test_performance_budgets` | Fails on prompt > 2000 tokens, in-process p95 > 300 ms or cold batch > 30 s. The standalone HTTP benchmark gates HTTP errors |

## Load harness (evaluation/load_test.py)

| Function | What it does | Tested by |
|---|---|---|
| `percentiles(values)` | Returns nearest-rank p50, p95 and p99 from one sort. | test_nearest_rank_percentiles |
| `summarize(records, concurrency, wall_s)` | Aggregates one level's attempts, RPS, latencies, outcomes, errors and model usage. | test_level_summary_and_report |
| `evaluate_slo(level, targets)` | Compares each measured value with its inclusive target and records a verdict. | test_slo_summary_and_stop_rule |
| `stop_ramp(levels)` | Stops after two consecutive levels breach an SLO. | test_slo_summary_and_stop_rule |
| `ramp_summary(levels, targets)` | Reports maximum passing concurrency and throughput, first breaches and the throughput knee. | test_slo_summary_and_stop_rule |
| `run_load(base_url, questions, levels, timeout, targets)` | Runs client requests concurrently within each level and captures API and analytics measurements. | test_ramp_cycles_questions_and_stops |
| `write_report(path, run)` | Publishes JSON atomically and replaces the run with the matching label. | test_level_summary_and_report |

## D1 occupancy and revenue forecasting (app/forecast/)
Batch training writes a versioned bundle under `artifacts/forecast` by default; the accepted full-run bundle (LightGBM boosters, forecasts, backtest) is committed there, so a fresh clone serves forecasts without retraining. Set `GRI_FORECAST_ARTIFACTS` to select another root. Requests read the published bundle.

| Function | File | What it does | Tested by |
|---|---|---|---|
| `as_of()` · `paths()` · `serving_bundle()` · `load_config()` | config.py | Platform clock and DB path; resolves the published bundle through `current.json` (full) or `smoke.json` (fast) | tests/forecast/test_api.py |
| `load_catalog` · `build_resorts` · `simulate_resort` · `admit_bookings` · `generate` | generate.py | Reads D2 resort identities read-only, then simulates bookings in memory; rooms free up on cancellation | test_generator.py |
| `clean` | data_synthetic.py | Profiles and cleans the simulated bookings; excludes impossible creation dates; logs each check | test_generator.py |
| `build_grid` · `feature_rows` · `build_features` | features.py | Resort-day grid with lead time, on-the-books, holidays, seasonality; closures enter only once announced | test_features.py, test_leakage.py |
| `fit_lgbm` · `sarimax_forecast` · `postprocess` | models.py | LightGBM (full, no-OTB, residual), SARIMAX and pickup candidates; clips to capacity | test_leakage.py |
| `backtest_origins` · `run` · `summarize` · `residual_intervals` | backtest.py | Rolling-origin backtest; selection origins end before scoring origins; p10/p90 bands from residuals | test_leakage.py |
| `validation_origins` · `tune.run` | tune.py | Hyper-parameter search on dates before the backtest | test_leakage.py |
| `run_track` · `final_forecast` · `valid_forecast` · `gate_check` · `run` | pipeline.py | Builds, gates and atomically publishes a candidate bundle (`--fast` = 10 resorts, no SARIMAX) | evaluation/test_forecast_gate.py |
| `data_fingerprint` · `new_version` · `save` | registry.py | Version id from inputs and time; saves boosters and metadata | test_forecast_gate.py |
| `weekly_view` · `recommend` · `resort_summary` | recommend.py | Pricing, inventory, staffing and risk actions with evidence and owner | test_metrics_and_rules.py |
| `wape` · `mae` · `rmse` · `mape` · `bias` · `band_of` · `score` | metrics.py | Forecast error measures by horizon band (1-30, 31-60, 61-90) | test_metrics_and_rules.py |
| `GET /forecast/health` · `/resorts` · `/occupancy/{resort_id}` · `/recommendations` · `/backtest` · `/data-quality` | api.py | Read-only routes over the published bundle; cached per version and file mtime | test_api.py |
| `render_forecast(client)` | frontend/pages/d1_forecast.py | Streamlit page over HTTP (`API_URL`), no project imports | test_api.py |
