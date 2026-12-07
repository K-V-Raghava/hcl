# Resource optimization
Recommendations drawn from our own measurements: the SLO load ramps (mock and live), the 955 MB scale fixture,
the performance budgets and the frontend audits. Sources: [SCALE.md](SCALE.md), [PERFORMANCE.md](PERFORMANCE.md),
`evaluation/results/load_report.json`.

## What the measurements say
| Resource | Measured | What limits it |
|---|---|---|
| API CPU, one worker | 722.9 RPS within SLO at concurrency 4; code p95 18.3 ms at concurrency 8 | CPU-bound Python in one process (GIL); threads contend |
| API CPU, four workers | 1,178.6 RPS peak; SLO held to concurrency 16 | queueing at 32+, with the load generator on the same laptop |
| Model provider (live) | 0 errors to 64 concurrent users; 0.28 → 9.62 RPS (34x); median 3.2-3.9 s | provider response time (p95 10-13 s), not our code |
| Our code with the live model | p95 4.4-4.6 ms at concurrency 1-2; ≤ 6.1 ms to 16; 22.8-25.9 ms at 32-64 | one worker's threads at high in-flight counts |
| Model calls | verified-answer cache: 106 → 57 calls per 116 questions (−46%); per-process cache with 4 workers: 69-87 | cache is per process |
| Tokens per model call (live) | 348,986 in / 43,769 out over 814 calls ≈ 429 in / 54 out per call; prompt budget 2,000 (current 871) | prompt size is already tight |
| Search (BM25, SQLite FTS5) | p95 0.38 ms on 36 chunks; 3.04 ms on 7,236 chunks | corpus size (201x) |
| Availability lookup, large DB | 11.8 ms → 1.4 ms after caching compiled place patterns | fixed |
| Analytics batch | cold 1.8 s (52k ledger rows); 188 s and 4.1 GB RSS (5.16M rows) | pandas loads the whole ledger in memory |
| API memory | peak 298 MB (demo DB) | analytics caches |
| D1 training | fast 7.8 s, full 490 s; serving reads JSON only | training is batch work |
| Frontend | Lighthouse 100/100/100; 8 requests; 515 KB desktop / 335 KB mobile first load | images dominate bytes |

## Recommendations
| # | Recommendation | Why (evidence) | Expected effect | Cost / trade-off |
|---|---|---|---|---|
| 1 | Run one API worker per vCPU (e.g. 4 on 4 vCPU) behind the gateway; autoscale on p95 code time and in-flight requests, not CPU alone | 1 → 4 workers: 723 → 1,179 RPS and SLO from concurrency 4 → 16 | ~1.6x throughput per node; flat code p95 under load | more memory (~300 MB per worker); caches split per worker (see 2) |
| 2 | Move the verified-answer cache to a shared store (Redis / Azure Cache) keyed exactly as today | the per-process cache gave 69-87 calls instead of 57 with 4 workers | restores the full −46% model-call saving across workers and nodes | one managed cache; keys already include doc fingerprint and prompt version, so invalidation stays correct |
| 3 | Call the model with an async HTTP client, or raise the worker thread limit for the concierge route only | model calls are I/O waits of 3-13 s; the default thread pool caps in-flight calls per worker | more concurrent model calls per worker without more CPU | async code path to test; keep the per-call timeout and single retry |
| 4 | Size for the model's latency with Little's law: in-flight = RPS × latency | at 10 RPS and 3.5 s median, about 35 in flight; plan for p95 (13 s) → about 130 | correct worker/thread sizing before a launch | none; planning only |
| 5 | Keep rules-first routing: balances, availability and refusals never call the model | 0 model calls for lookups is a release-gate check | the cheapest call is the one not made | a fixed set of intents; new intents need code |
| 6 | Use a provisioned or faster model endpoint for the live tier; route only policy questions to the model | end-to-end p95 10-13 s is the provider's; our code is ~5 ms | p95 under the 5 s target is a configuration change in `.env` | higher cost per token; compare on the release gate first |
| 7 | Take analytics out of the API process: precompute daily aggregates (per member/day, per type/month) in a batch job and serve them | 5.16M rows: 188 s and 4.1 GB RSS in pandas; the warm-up competed with requests on the large DB | dashboard reads become O(aggregates), not O(ledger); API memory stays flat | a scheduled job plus aggregate tables; data is as fresh as the last run (hourly or daily is enough for these KPIs) |
| 8 | Partition the search index by region and authority, or move retrieval to a managed search service at production scale | BM25 p95 grew 8x when the corpus grew 201x | keeps search p95 near 1 ms per partition | index management; managed search adds cost but brings hybrid/vector options |
| 9 | Move from SQLite to PostgreSQL (read replicas) when writes or multi-node serving arrive | SQLite is ideal for a single read-only node; indexed balance lookup is 0.11 ms even at 5.16M rows | concurrent writers, replication, point-in-time recovery | a managed database; migrations |
| 10 | Train D1 on scheduled batch compute; keep the API image free of LightGBM/statsmodels | serving reads a versioned JSON bundle; full training takes 490 s | smaller, faster-starting API image; retraining never affects request latency | two images to maintain |
| 11 | Serve the web UI from a CDN with long cache lifetimes for hashed assets; keep gzip/brotli on API JSON | photos are most of the 515 KB first load; the API already gzips responses over 1 KB | lower bandwidth and faster repeat visits | build step to hash file names |
| 12 | Watch these metrics: p95 code time, p95 end-to-end, model calls per request, cache hit rate, tokens per call, 429 rate, analytics batch time, memory per worker | all are already emitted by `/metrics` and the load report | early warning before users notice | dashboards and alerts to configure |

## Priorities
- **Now (no code):** recommendation 4 sizing; 5 and 6 configuration; 12 dashboards.
- **Next sprint:** 1 (workers and autoscaling), 2 (shared cache), 7 (precomputed aggregates).
- **At production scale:** 3, 8, 9, 10, 11.
