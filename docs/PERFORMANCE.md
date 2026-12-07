# Performance and budgets

Local application p95 was **under 3 ms** in process. The warm dashboard completed in **8 ms**, and the cold analytics batch took **1.8 s** on the seed-42 synthetic fixture. The largest estimated mock prompt was **871 tokens** against a **2,000-token** budget.

## Application benchmarks

| Measure | Measured | Budget or target | Method |
|---|---:|---:|---|
| Prompt size per call | 871 tokens | ≤ 2,000 tokens | Maximum estimated mock prompt in the concierge matrix |
| In-process lookup, uncached policy and handoff | p95 < 3 ms | p95 ≤ 300 ms per class | Repeated frozen cases with in-process tracing |
| Cold analytics batch | 1.8 s | ≤ 30 s | Fresh connection on the synthetic ledger |
| Warm dashboard | 8 ms | ≤ 2 s | Repeat the simulated HTTP dashboard reads |
| Simulated HTTP errors | 0 | 0 | Mixed HTTP workload with the simulated provider |
| Model calls for lookups | 0 | 0 | Check the frozen release cases and request traces |

`make perf` runs the in-process benchmark. `make perf-http` also measures HTTP with a **300 ms** simulated provider. Both write `evaluation/perf_report.json`. CI uploads it with `evaluation/report.json`. HTTP latency is reported as a target and HTTP errors are gated in the simulated run. [Budget definitions](../evaluation/perf_budgets.yaml) · [Benchmark runner](../evaluation/benchmark.py)

## Live model

Application code time is trace duration minus the model stage, which includes the provider round trip and inference. The API reports both in `/metrics`, and the gate reports `code_p95_ms` and `llm_p95_ms`.

| Measure | Measured |
|---|---:|
| Application code per request in the live trace sample | 0.7–8.8 ms |
| Application p95 on the live release gate | 5.3 ms |
| End-to-end p95 on the live release gate | 6.7 s |
| Model share of observed wait | About 99.9% |
| Usage on the 20 gate cases | 9.1k input tokens, 1.3k output tokens, $0 |

Use `MOCK_LLM=false .venv/bin/pytest -q evaluation/test_gate.py` with an OpenRouter-hosted model configured in `.env`. The recorded run passed all gated checks. The service estimates production cost from configured input and output prices. [Quality results](EVALUATION.md#concierge-d2)

### Live capacity ramp

The fresh-process-per-level run sent **1,060 live requests** and made **814 model calls** using an OpenRouter-hosted model. It recorded zero errors, timeouts and provider 429s. Throughput rose **34×**, from **0.28 requests/s** at concurrency 1 to **9.62 requests/s** at concurrency 64. Median latency stayed between **3.2 and 3.9 s**. Model time dominated the **10–13 s** end-to-end p95. Application p95 was **4.4–4.6 ms** at concurrency 1–2 and at most **6.1 ms** through concurrency 16. [Per-level results](SCALE.md#live-model-run) · [How to reproduce](TESTING.md#live-capacity-ramp)

## Application optimizations

| Change | Measured effect | Workload |
|---|---|---|
| Move blocking route work to the threadpool with worker-owned read-only connections | Lookup time fell from **1.2 s** to **5 ms**. | Concurrent HTTP requests with a simulated model delay |
| Reuse one ledger scan for the daily fraud queues | `alerts_by_day` fell from **12.66 s** to **0.37 s**. | Same date range and queue output |
| Cache fully verified policy answers | Model calls fell from **106** to **57**, **46% fewer**. | Cold then warm single-worker passes of the **116-question** load workload |
| Cache compiled resort and city patterns | Large-fixture availability lookup fell from **11.8 ms** to **1.4 ms**, about **8.5×** faster. | Availability profiling on the scaled resort catalog |

The load ramp records service time, client latency, throughput and errors at each concurrency level. The **955 MB** fixture isolates ledger and search scaling from live inference. [Load and scale measurements](SCALE.md) · [Reproduction](TESTING.md#load-ramp)

## Frontend

The recorded Lighthouse **12.2.1** audit covers the audited web sign-in build. The page loaded all assets from the application origin.

| Metric | Desktop | Mobile |
|---|---:|---:|
| Performance / accessibility / best practices | 100 / 100 / 100 | 100 / 100 / 100 |
| First contentful paint | 0.3 s | 0.8 s |
| Largest contentful paint | 0.3 s | 1.1 s |
| Total blocking time | 0 ms | 0 ms |
| Cumulative layout shift | 0 | 0 |

The measured first load transferred **25 KiB** across **6 requests**, with **zero external requests**. The web sign-in payload was about **112× lighter** than the Streamlit baseline. [Recorded category scores](../frontend/web/assets/signin-audit.json) · [Frontend budgets and repeatable audit](TESTING.md#frontend-budgets)
