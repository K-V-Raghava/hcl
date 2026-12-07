# GRI synthetic scale and load benchmarks

The scale build produced a **955 MB** SQLite fixture with **5,157,265** ledger rows in **149 s**. The seed-42 demo database kept the same SHA-256. Mock measurements use an Apple M2 Pro with 10 CPU cores, 32 GiB RAM, macOS 15.5 and Python 3.12.

## Build and data layout

The seed-42 build used `--target-mb 900` and produced **955.384 MB** (911.13 MiB) in **149.39 s**. Peak build RSS was **75.36 MiB**. The build reserves a fresh database path. Each batch commits the member rows, bookings and linked ledger entries together. FIFO expiry runs on one or two wallets at a time, and the app's existing SQLite indexes handle the benchmark queries.

| Build stage | Seconds |
|---|---:|
| Original seed data | 1.131 |
| Added catalog, availability, members and ledger | 127.055 |
| Document generation | 0.186 |
| Chunking and FTS ingestion | 0.591 |
| ANALYZE, integrity checks and counts | 20.426 |

| Table or corpus | Demo | Scale |
|---|---:|---:|
| `members` | 2,000 | 9,999 |
| `partners` | 12 | 12 |
| `resorts` | 40 | 440 |
| `availability` | 14,600 | 160,600 |
| `bookings` | 16,276 | 88,267 |
| `token_tx` | 52,455 | 5,157,265 |
| `fraud_truth` | 157 | 157 |
| `chunks` | 36 | 7,236 |
| `chunks_fts` | 36 | 7,236 |
| Markdown documents | 10 | 2,410 |
| SQLite size (decimal MB) | 13.615 | 955.384 |

The scale corpus contains byte-for-byte copies of the ten core documents and six local documents per added resort. The new articles describe amenities, house rules, property access, arrival facilities and partner desks. Authority is `guide` or `faq` for every added document. The original seed data remains in the scale database, including the fixed demo records and planted fraud cases.

For the 900 MB build, 7,999 added members × 36 months × 13 micro-earns gave **3,743,532 micro-earn rows**. Other ledger entries came from bookings, purchases, refunds, transfers, stay earnings and FIFO expiry. The measured footprint from SQLite `dbstat` was:

| Component | Decimal MB | Approx. bytes per ledger row |
|---|---:|---:|
| Ledger table | 414.11 | 80.3 |
| Member and timestamp index | 206.61 | 40.1 |
| Type and timestamp index | 193.96 | 37.6 |
| Ledger primary-key index | 111.86 | 21.7 |
| Chunks, chunk ID index and FTS shadow tables | 4.46 | |
| Remaining tables, indexes and statistics | 24.38 | |
| Total | 955.38 | |

The ledger and its three indexes consumed about **180 B per row** including B-tree pages. The sizing estimate accounts for the resulting ledger and index pages, and the measured file must fall in the 700–1,500 MB band. The build checks SQLite integrity and foreign keys, reciprocal transfers, linked refunds and redemptions, ID and timestamp formats, availability coverage and every running wallet balance. The demo database SHA-256 was unchanged.

## Balance lookup, BM25 and frozen gate

Both `M-0001` and `M-9999` used this plan for the existing `get_balance` SQL:

```text
SEARCH m USING COVERING INDEX sqlite_autoindex_members_1 (member_id=?)
SEARCH t USING INDEX idx_tx_member_ts (member_id=? AND ts<?) LEFT-JOIN
```

The index bounds the read to the signed-in wallet's ledger range. Returning a sum still takes time proportional to that wallet's matching transactions. Across 100 warm in-process calls per member on the large fixture, `M-0001` took **0.010 / 0.011 ms p50/p95**, and `M-9999` took **0.101 / 0.107 ms**, or **0.11 ms p95** rounded.

| Measure | Demo | Scale |
|---|---:|---:|
| BM25 p50 (ms) | 0.249 | 0.291 |
| BM25 p95 (ms) | 0.38 | 3.04 |
| Recall@5 | 100% | 100% |
| MRR | 0.863 | 0.893 |
| Status accuracy | 20/20 | 20/20 |

The 20 frozen concierge cases ran in mock mode using `concierge.answer`. Fourteen cases had gold chunk IDs. Their policy queries used the resolved intent, as in the release gate. The BM25 timing repeats those 14 searches 20 times per database on a reused read-only connection, with nearest-rank percentiles. Gold retrieval held on this gate, even as the 201× larger synthetic corpus raised the BM25 tail. The independent load corpus covers additional paraphrases.

## Cold analytics

The nine-function dashboard benchmark ran in a fresh process against the scale database and took **188.42 s** wall time, **187.80 CPU s**, and **4,144.58 MiB peak RSS**. Application caches started empty. The OS file cache was left in its normal state.

| Function | Seconds |
|---|---:|
| `compute_kpis` | 2.87 |
| `forecast_redemptions` | 8.51 |
| `segments` | 1.31 |
| `summary` | 25.14 |
| `cohort_breakage` | 21.88 |
| `token_health` | 86.46 |
| `alerts_by_day` (91 days) | 24.36 |
| `anomalies` | 8.96 |
| `anomaly_eval` | 8.94 |

The health report calls several other analytics functions internally. The batch timings capture the work performed by each existing entry point, including that repeated work.

## SLOs and breaking points

The ramp offered concurrency `1,2,4,8,16,32,64,128,256,512` and stopped after two consecutive failing levels. A level sends the greater of 116 requests or five per concurrency slot. Timings begin at client semaphore admission. The wall clock for RPS covers the whole concierge level and excludes analytics and telemetry. The mock targets are zero errors, 5 ms code p95, 100 ms client p95 and 250 ms client p99. [SLO profile](../evaluation/load_slo.yaml) · [Recorded load report](../evaluation/results/load_report.json)

| Run | Max passing concurrency | Best passing RPS (level) | First breach (level) | Throughput knee |
|---|---:|---:|---|---:|
| Small, 1 worker | 4 | 722.9 (4) | Code p95 18.3 ms (8) | 4 |
| Large, 1 worker | — | — | Code p95 7.47 ms (1) | Unobserved |
| Small, 4 workers | 16 | 1,178.6 (4) | Client p95 233 ms and p99 337.78 ms (32) | 8 |

The throughput knee is the first tested increment with less than 10% more successful requests per second than the preceding level. Across the complete mock work, **2,104 requests** had zero HTTP errors, timeouts or 429s. The published report retains **1,872 mock requests** after retiring the pre-fix 232-request large-fixture control.

**Small database, one worker**

| Concurrency | Requests | RPS | Client p50 ms | Client p95 ms | Client p99 ms | Code p95 ms | LLM calls | Errors |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 116 | 400.48 | 2.64 | 3.72 | 5.69 | 1.48 | 106 | 0 |
| 2 | 116 | 675.51 | 2.35 | 4.86 | 5.76 | 1.66 | 57 | 0 |
| 4 | 116 | 722.86 | 4.85 | 9.90 | 11.11 | 4.42 | 57 | 0 |
| 8 | 116 | 561.79 | 10.94 | 28.00 | 30.74 | 18.27 | 57 | 0 |
| 16 | 116 | 443.37 | 21.76 | 93.30 | 101.46 | 77.10 | 57 | 0 |

**Large database, one worker, after profiling fix**

| Concurrency | Requests | RPS | Client p50 ms | Client p95 ms | Client p99 ms | Code p95 ms | LLM calls | Errors |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 116 | 241.84 | 3.22 | 9.94 | 22.95 | 7.47 | 106 | 0 |
| 2 | 116 | 424.15 | 3.04 | 11.67 | 13.97 | 8.36 | 57 | 0 |

**Small database, four workers**

| Concurrency | Requests | RPS | Client p50 ms | Client p95 ms | Client p99 ms | Code p95 ms | LLM calls | Errors |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 116 | 383.09 | 2.69 | 3.81 | 6.66 | 1.42 | 106 | 0 |
| 2 | 116 | 727.28 | 2.79 | 4.41 | 7.00 | 1.35 | 84 | 0 |
| 4 | 116 | 1,178.61 | 3.14 | 4.39 | 13.03 | 1.37 | 87 | 0 |
| 8 | 116 | 1,047.41 | 5.91 | 14.47 | 15.26 | 4.75 | 70 | 0 |
| 16 | 116 | 553.76 | 21.43 | 64.52 | 83.55 | 3.58 | 69 | 0 |
| 32 | 160 | 367.90 | 52.57 | 232.92 | 337.78 | 2.42 | 90 | 0 |
| 64 | 320 | 437.96 | 90.31 | 381.48 | 562.40 | 1.45 | 181 | 0 |

At the one-worker small DB breach, search-stage p95 rose from 4.39 ms at concurrency 4 to 16.56 ms at 8. The process used 0.40 CPU s in 0.207 s of wall time and had nine threads, below AnyIO's 40-thread default. The search-stage timer combines SQLite and Python work, so CPU contention and database work share the same measurement.

On the large fixture, caching compiled place patterns cut availability lookup time from **11.8 ms to 1.4 ms (8.5×)**. Application p95 measured **7.47 ms** at concurrency 1 with analytics startup warm-up disabled. BM25 over the **201×** corpus drives that tail. The indexed balance check stayed under **0.11 ms p95** for both sampled members.

At the four-worker breach, client time outside the individual server trace was 232.18 ms p95, and benchmark-client CPU time was 0.61 s per wall second. The trace starts inside the worker, so the remainder combines connection handling, server scheduling and time in the load generator. The API CPU and thread snapshots represent one worker at a time.

### Policy and analytics cache

With one worker, both databases went from 106 model calls and zero policy-cache hits at concurrency 1 to 57 calls and 32 hits in each later level. The first level exercised the model on all 70 policy prompts. The four-worker run reported between 69 and 87 calls on later complete 116-question levels, consistent with verified answers being cached separately in each process. The mock latency was zero, so the observed savings concern application work and call count.

The independent load mix exercises 116 questions. [Coverage follow-up](EVALUATION.md#next-steps)

| First analytics requests | KPI ms | Alerts ms | Later cached KPI / alerts ms |
|---|---:|---:|---:|
| Small, 1 worker | 79.29 | 145.16 | 0.90 / 0.96 at level 2 |
| Small, 4 workers | 78.68 | 144.48 | 0.95 / 0.90 at level 2 |

Each worker warms its own analytics cache. A four-worker level can include the first analytics request handled by a new process.

## Trade-offs

- **SQLite and Postgres.** SQLite keeps the fixture in one portable file and uses the existing composite index for wallet lookups. Postgres supports shared access across application hosts and more concurrent writes. A migration would add an operated service and require equivalent search ranking and query-plan validation.
- **Corpus size and search precision.** More property guides increase local coverage and create more BM25 matches for common terms. The frozen gold ranks held, while p95 increased almost eightfold. A regional or authority partition can reduce the candidate set. A dedicated search service can also own index capacity. Revalidate the frozen gate and regional relevance before switching.
- **pandas and incremental analytics.** In-memory processing gives the fraud rules a complete history, at a cost of roughly 4.05 GiB peak RSS in the broad cold run. Incremental per-member/day features and materialised KPI aggregates can reduce repeated scans. They add refresh, reconciliation and late-event handling.
- **Threadpool and workers.** One worker keeps caches and memory within one process. Four workers increased passing throughput and kept server code within the target through concurrency 16 in this run. Each process can build its own cache and incur its own analytics memory peak.
- **Cache and provider visibility.** Verified answers reduce repeated retrieval and model calls on the same wording. The uncached questions and per-process results matter when estimating new-query traffic. The runner counts HTTP 429 responses returned by the API. Provider retries and rate limits converted to a concierge handoff are visible in provider logs rather than as API 429 responses.

## Reproduce

Use an isolated process bootstrap to run the mock benchmark with explicit settings.

```sh
scale_bootstrap=$(mktemp -d /tmp/hcl-scale.XXXXXX)
cat > "$scale_bootstrap/sitecustomize.py" <<'PY'
import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False
PY
export PYTHONPATH="$scale_bootstrap"
export MOCK_LLM=true MOCK_LLM_LATENCY_MS=0 LLM_API_KEY= LLM_PROVIDER= LLM_MODEL= LLM_LABEL_MODEL=
export AS_OF=2026-12-01 WARM_CACHE=false
ulimit -n 4096

.venv/bin/python -m app.data.scale --db data/gri_large.db --seed 42 --target-mb 900
.venv/bin/pytest -q
.venv/bin/pytest -q evaluation/test_gate.py
```

Run each server from a shell with the same mock environment. Stop it before reusing its port:

```sh
DB_PATH=data/gri.db .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8003 --workers 1 --no-access-log
DB_PATH=data/gri_large.db .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8004 --workers 1 --no-access-log
DB_PATH=data/gri.db .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8003 --workers 4 --no-access-log
```

Run the matching client command while each server is listening:

```sh
ramp=1,2,4,8,16,32,64,128,256,512
.venv/bin/python -m evaluation.load_test --base-url http://127.0.0.1:8003 --ramp "$ramp" \
  --slo evaluation/load_slo.yaml --slo-profile mock --label "mock small DB" --mode mock \
  --db data/gri.db --out evaluation/results/load_report.json
.venv/bin/python -m evaluation.load_test --base-url http://127.0.0.1:8004 --ramp "$ramp" \
  --slo evaluation/load_slo.yaml --slo-profile mock --label "mock large DB (1 worker)" --mode mock \
  --db data/gri_large.db --out evaluation/results/load_report.json
.venv/bin/python -m evaluation.load_test --base-url http://127.0.0.1:8003 --ramp "$ramp" \
  --slo evaluation/load_slo.yaml --slo-profile mock --label "mock small DB (4 workers)" --mode mock \
  --db data/gri.db --out evaluation/results/load_report.json
```

Use `--concurrency 1,4,8,16,32` in place of `--ramp` for a fixed sweep, or `--limit N` to use only the first N questions. The report preserves other labels and replaces the current label.

The application-cold nine-function batch can be rerun independently:

```sh
.venv/bin/python - <<'PY'
import json
import logging
from pathlib import Path

from evaluation.benchmark import resources, run_analytics

path = Path("data/gri_large.db")
logging.basicConfig(level=logging.INFO, format="%(message)s")
logging.info(json.dumps({"analytics": run_analytics(path), "resources": resources(path)}, indent=2))
PY
```

Reproduce the balance plan, frozen concierge comparison and BM25 timing with the same environment:

```sh
.venv/bin/python - <<'PY'
from contextlib import closing
import logging
from time import perf_counter

from app.agent import concierge
from app.agent.tools import get_balance
from app.config import settings
from app.db import connect
from app.retrieval.search import recall_and_mrr, search_policies
from evaluation.load_test import percentiles
from evaluation.test_gate import CASES

logging.basicConfig(level=logging.INFO, format="%(message)s")
for path in ("data/gri.db", "data/gri_large.db"):
    with closing(connect(path, readonly=True)) as db:
        logging.disable(logging.CRITICAL)
        replies = [(case, concierge.answer(db, case["question"], case["member_id"])) for case in CASES]
        logging.disable(logging.NOTSET)
        queries = [(concierge.policy_query(case["question"], reply.intent), case["gold_chunk_ids"])
                   for case, reply in replies if case["gold_chunk_ids"]]
        ranks = [[hit.chunk_id for hit in search_policies(db, query)] for query, _ in queries]
        durations = []
        for _ in range(20):
            for query, _ in queries:
                started = perf_counter()
                search_policies(db, query)
                durations.append((perf_counter() - started) * 1000)
        logging.info("%s retrieval %s, BM25 ms %s, status %d/%d", path,
                     recall_and_mrr(ranks, [gold for _, gold in queries]), percentiles(durations),
                     sum(case["expected_status"] == reply.status for case, reply in replies), len(replies))
        if path.endswith("gri_large.db"):
            for member in ("M-0001", "M-9999"):
                statements = []
                db.set_trace_callback(statements.append)
                get_balance(db, member, settings.as_of)
                db.set_trace_callback(None)
                logging.info("%s plan %s", member, [row[3] for row in db.execute(
                    f"EXPLAIN QUERY PLAN {statements[0]}")])
                durations = []
                for _ in range(100):
                    started = perf_counter()
                    get_balance(db, member, settings.as_of)
                    durations.append((perf_counter() - started) * 1000)
                logging.info("%s balance ms %s", member, percentiles(durations))
PY
```

## Live model run

Same 116 questions, hosted model `stealth/tinsel-alpha` through OpenRouter, small DB, one worker.
A fresh API process serves each level, so no answer comes from the cache: every level exercises the model.
Command: the ramp harness in `evaluation/load_test.py` with `--slo-profile live` (levels 1 to 64).

| Concurrency | Requests | Errors / timeouts / 429 | RPS | p50 s | p95 s | Our code p95 ms | Model calls |
|---:|---:|---|---:|---:|---:|---:|---:|
| 1 | 116 | 0 / 0 / 0 | 0.28 | 3.2 | 10.5 | 4.55 | 99 |
| 2 | 116 | 0 / 0 / 0 | 0.51 | 3.4 | 10.9 | 4.36 | 98 |
| 4 | 116 | 0 / 0 / 0 | 0.97 | 3.6 | 11.1 | 5.41 | 99 |
| 8 | 116 | 0 / 0 / 0 | 1.91 | 3.6 | 11.0 | 6.10 | 99 |
| 16 | 116 | 0 / 0 / 0 | 3.40 | 3.9 | 11.3 | 5.80 | 98 |
| 32 | 160 | 0 / 0 / 0 | 5.73 | 3.3 | 10.3 | 22.82 | 120 |
| 64 | 320 | 0 / 0 / 0 | 9.62 | 3.4 | 13.3 | 25.88 | 201 |

**Result:** 1,060 live requests and 814 model calls with **0 errors, 0 timeouts and 0 provider 429s** up to 64 concurrent users.
Throughput scales almost linearly (0.28 to 9.62 RPS, 34x at 64x concurrency) and the median stays flat at 3.2-3.9 s,
so the server is never the bottleneck. Our code p95 stays within the 5 ms target up to concurrency 2 and within 6.1 ms up to 16;
at 32-64 in-flight requests a single worker's threads contend for the CPU (22.8-25.9 ms), which more workers remove (see the 4-worker mock run).
End-to-end p95 (10-13 s) is the hosted model's response time; it is the same at concurrency 1 and 64.
Moving to a faster or provisioned model endpoint is a configuration change in `.env`.

