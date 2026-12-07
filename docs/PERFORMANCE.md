# Performance

Measured locally on 7 Dec 2026 with a fresh seed-42 synthetic DB (52,455 ledger rows, 36 chunks), five repeats per frozen case, and one HTTP run of 104 mixed requests at concurrency 8. HTTP values use a **simulated 300 ms mock provider delay**; they are not hosted-LLM measurements. Nearest-rank percentiles and small samples can vary between runs. The HTTP run starts with `WARM_CACHE=false`; nine analytics endpoints are requested sequentially for each dashboard load.

| Goal | Target | Why it matters | How measured (tool, field) | Current value | Decision when breached |
|---|---|---|---|---|---|
| Prompt size | ≤ 2,000 tokens per call; gate | Bounds prompt cost and latency | benchmark, `in_process.concierge.max_prompt_tokens_per_call` | 698 estimated mock tokens, 80 calls | Trim retrieved context before release |
| Local lookup | p95 ≤ 300 ms; gate | Keeps deterministic requests responsive | benchmark, `classes.lookup.p95_ms` | 0.69 ms, n=15 | Inspect lookup and routing |
| Local uncached policy | p95 ≤ 300 ms; gate | Catches local retrieval/verification regressions | benchmark, `classes.policy_uncached.p95_ms` | 0.82 ms, n=45 | Inspect stage timings |
| Local refusal/handoff | p95 ≤ 300 ms; gate | Keeps safe responses responsive | benchmark, `classes.refusal_handoff.p95_ms` | 0.28 ms, n=15; frozen cases include refusals | Inspect routing and retrieval |
| Analytics batch | ≤ 30 s; gate | Keeps batch work practical at this ledger size | benchmark, `analytics.total_ms`, fresh connection | 1,510.23 ms, one batch, 52,455 rows | Investigate slow functions and queries |
| HTTP errors | 0; gate | Failed requests make the demo unreliable | benchmark, `http.errors` | 0/123 requests, simulated | Investigate failures before release |
| HTTP lookup | p95 ≤ 300 ms; report only | Shows lookup latency under mixed load | benchmark, `http.classes.lookup.p95_ms` | 9.36 ms, n=12, simulated | Inspect SQL and queueing |
| HTTP LLM answer | p95 ≤ 5,000 ms; report only | Shows interactive answer latency | benchmark, `http.classes.llm_answer.p95_ms` | 644.87 ms, n=21, simulated | Inspect provider latency and prompt size; measure a real provider |
| Warm dashboard | ≤ 2,000 ms; report only | Repeat visits should be quick | benchmark, `http.dashboard.warm.total_ms` | 8.18 ms, nine endpoints, simulated | Inspect cache reuse |
| First dashboard | Report only | Shows the first-visit cost | benchmark, `http.dashboard.cold.total_ms` | 1,363.25 ms, nine endpoints, simulated | Investigate slow endpoints |
| Search / SQL / verification | Each ≤ 50 ms; report only | Identifies a slow local stage | benchmark, per-class `stage_p95_ms` | Uncached policy search 0.36 ms and verify 0.08 ms (n=45); lookup SQL 0.23 ms (n=15) | Inspect the slow stage |
| LLM call budget | 0 lookup; ≤ 2 per case | Controls latency and cost | `pytest evaluation/`, `test_cost_controls` | Gate passed; lookup mean 0 calls, n=15 | Fix routing or prompt path |
| Cost | Report configured prices only | Makes token economics visible | benchmark, `cost_per_question_usd`, `cost_per_1000_usd` | Price not configured; mock tokens are estimates | Configure prices and investigate high usage |

Run `make perf` for the in-process gate, or `make perf-http` for that gate plus the simulated HTTP workload on port 8004. Both write `evaluation/perf_report.json`; CI uploads it together with the release-gate `evaluation/report.json`. Only gate rows determine a normal benchmark's pass/fail; HTTP target rows are report-only. The JSON includes p50/p95 and stage timings, per-request token means and maxima, individual-call prompt maxima, cold function timings, RSS, CPU, DB size, cache rates and HTTP route metrics. Costs are null unless both input and output prices are configured. `/metrics` provides `http`, `counters`, `cpu_s`, `peak_memory_mb`, `threads`, trace timings, token counts and cost; counters reset on restart. A missing policy cache or cache-hit sample is reported as unavailable.

Previously measured optimisations:

- Moving concierge work off the event loop: at eight concurrent users with a simulated 300 ms LLM, balance lookups fell from 1,230 ms to 5 ms, and throughput rose from 6.5 to 49 requests/s.
- A single scan for daily fraud queues reduced a 91-day run from 12.66 s to 0.37 s with identical results.
- Balance and availability templates use zero LLM calls; keyword routing runs before any LLM label.
- BM25 heading weights improved MRR from 0.66 to 0.70.
- Analytics caching per `AS_OF` previously measured 27–192 ms cold and about 1 ms warm.
- The current policy-answer cache saved 0.59 ms at p50 in this in-process instant-mock run: 0.63 ms uncached versus 0.04 ms cached, 45 samples each. This does not include real provider latency.

Deliberately deferred: a covering balance index for a path previously measured at about 30 ms; horizontal workers at the measured demo load, since DESIGN §12 identifies LLM rate limits and cost as the first expected bottlenecks; and capacity claims from mock throughput, because mock answers do not incur real LLM time. LLM outage behaviour is not exercised by this benchmark.
