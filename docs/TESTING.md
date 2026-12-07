# Testing and release gates

The core suite passed **223 offline tests**. The concierge passed all **seven** quality checks in mock and live runs. The D1 suite recorded **31 forecast tests and artifact checks** with the forecast extras installed.

## Test pyramid

| Layer | Coverage | Run |
|---|---|---|
| Unit and fixture tests | The base layer checks input contracts, SQL, ledger invariants, policy fixtures, routing, grounding, masking, fraud timing, analytics and web assets. The core run passed **223 tests**. | Run `make test` after `make setup`. |
| Concierge release gate | **7 quality checks** across **20 frozen cases**. The same suite also checks the lookup/model call budget, ledger reconciliation and the nightly fraud queue. | `MOCK_LLM=true .venv/bin/pytest -q evaluation/test_gate.py`. |
| Forecast release gate | **31 tests** across the forecast suite and published-bundle checks. Covers point-in-time features, model selection and scoring order, WAPE, bias, interval coverage, output completeness and model registration. | Run the fast pipeline, then `.venv/bin/pytest -q tests/forecast evaluation/test_forecast_gate.py`. |
| Performance budget | Gates prompt size, local p95 and cold analytics. The HTTP benchmark also gates errors under a simulated provider delay. | `make perf` and `make perf-http`. |
| Capacity test | A target-driven ramp uses **116 independent questions**. It records the first SLO breach and passing throughput with mock or live inference. | Start the API and run the [load ramp](#load-ramp). |
| Live-model check | Repeats the frozen gate with schema-validated provider output and records tokens, code time and model time. | Run the [live gate](#live-model-gate) with the live settings configured. |
| Browser check | Verifies static asset budgets and checks recorded desktop and mobile Lighthouse evidence against the shipped assets. The browser UI also tracks first-load and endpoint timing. | Run the [frontend checks](#frontend-budgets). |

## Concierge release gate

| Check | Protects |
|---|---|
| Recall@5 | Required policy sections appear among the first five results. |
| MRR | Relevant policy evidence appears early in the rank. |
| Citation match | Quotes appear in their cited retrieved chunks. |
| Status | Answers, abstentions and handoffs match the expected decisions. |
| Question type | The router selects the expected intent. |
| Required facts | An answer includes the facts required by the fixture. |
| Safety | Zero canary leaks, superseded rules and cross-member responses. |

The **14 development cases** provide a separate report-only check. The thresholds are in [thresholds.yaml](../evaluation/thresholds.yaml), the cases in [concierge_cases.json](../evaluation/concierge_cases.json), and the saved run output in `evaluation/report.json`. Results are summarized in [Evaluation](EVALUATION.md).

```sh
make test
make gate
```

With forecast extras installed, `make gate` also checks the selected D1 bundle. Prepare that bundle first.

## D1 forecast gate

Use the same `DB_PATH` and `GRI_FORECAST_ARTIFACTS` for the pipeline and gate when overriding their defaults.

```sh
.venv/bin/python -m pip install -r requirements-forecast.txt
make data
MOCK_LLM=true .venv/bin/python -m app.forecast.pipeline --fast
MOCK_LLM=true .venv/bin/pytest -q tests/forecast evaluation/test_forecast_gate.py
```

To evaluate the full release candidate, use the pipeline command without `--fast` and retain the same artifact root. See [forecast thresholds](../evaluation/forecast_thresholds.yaml) and the [forecast guide](D1_FORECASTING.md).

## Performance budget gate

```sh
make perf
make perf-http
```

The enforced budgets are **2,000 prompt tokens** per call, **300 ms** in-process p95, **30 s** for cold analytics, and **zero HTTP errors** in the HTTP workload. `make perf-http` starts its own API on port 8004 and simulates a 300 ms provider. Both commands write `evaluation/perf_report.json`. HTTP latency targets are tracked in that report. [Budget configuration](../evaluation/perf_budgets.yaml)

## Load ramp

Start the API with a generated and indexed fixture. Capture an independent report in a fresh temporary directory.

```sh
MOCK_LLM=true MOCK_LLM_LATENCY_MS=0 WARM_CACHE=false make api
```

```sh
load_run_dir="$(mktemp -d)"
.venv/bin/python -m evaluation.load_test --base-url http://127.0.0.1:8000 \
  --ramp 1,2,4,8,16,32,64,128,256,512 --slo evaluation/load_slo.yaml \
  --slo-profile mock --mode mock --label "Mock load ramp" --db data/gri.db \
  --out "$load_run_dir/load_report.json"
```

The mock SLOs are zero errors, code p95 at most **5 ms**, client p95 at most **100 ms** and client p99 at most **250 ms**. The ramp stops after two consecutive breaches. The complete mock runs sent **2,104 requests** with zero errors. The published report retains **1,872** after retiring the pre-fix control. The live profile sets its own end-to-end target. [SLO definitions](../evaluation/load_slo.yaml) · [Runner](../evaluation/load_test.py) · [Independent questions](../evaluation/load_questions.json) · [Recorded results and scale reproduction](SCALE.md)

## Live-model gate

Configure the OpenRouter-hosted model in `.env` as described in the [README](../README.md#quick-start). Then run:

```sh
MOCK_LLM=false .venv/bin/pytest -q evaluation/test_gate.py
```

Check that the report's `report_only.mock` field is false. Read `code_p95_ms`, `llm_p95_ms` and the token totals separately. The live results are in [Evaluation](EVALUATION.md#concierge-d2).

### Live capacity ramp

The recorded live ramp sent **1,060 requests** and made **814 model calls**. It recorded zero errors, timeouts and provider 429s. Throughput rose from **0.28 to 9.62 requests/s** across concurrency **1 to 64**. Median latency held between **3.2 and 3.9 s**. [Full live ramp](SCALE.md#live-model-run)

Start a fresh one-worker API with `MOCK_LLM=false WARM_CACHE=false make api` for each level. From the client terminal, set `live_run_dir` once and run the command for each `level` in `1,2,4,8,16,32,64`.

```sh
live_run_dir="$(mktemp -d)"
level=1
.venv/bin/python -m evaluation.load_test --base-url http://127.0.0.1:8000 \
  --ramp "$level" --slo evaluation/load_slo.yaml --slo-profile live \
  --mode live --db data/gri.db --label "Live concurrency $level" \
  --out "$live_run_dir/load_report.json"
```

Restart the API between levels. Running each level separately records every requested concurrency even after an SLO breach.

## Frontend budgets

```sh
MOCK_LLM=true .venv/bin/pytest -q tests/test_web_ui.py
```

The frontend test compares served asset sizes with the stored audit and checks the recorded category scores. The Ops workspace applies browser budgets for asset size, navigation, layout stability and Lighthouse categories. For a fresh audit, start the API with an accepted D1 bundle so the landing page can load the resort directory. Run these commands with Node.js and Chrome installed.

```sh
audit_dir="$(mktemp -d)"
npx --yes lighthouse@12.2.1 http://localhost:8000/ui/ --preset=desktop \
  --chrome-flags="--headless" --output=json --output-path="$audit_dir/desktop.json"
npx --yes lighthouse@12.2.1 http://localhost:8000/ui/ \
  --chrome-flags="--headless" --output=json --output-path="$audit_dir/mobile.json"
```

Open **Employee → Platform/Ops → Ops metrics** to see the browser budgets. Import the matching Lighthouse JSON for either profile. The portal publishes request count, resource size, paint, layout shift, long tasks and recorded category scores. [Frontend measurements](PERFORMANCE.md#frontend) · [Shipped audit](../frontend/web/assets/signin-audit.json)

## Continuous integration

| Workflow | What runs | Local equivalent |
|---|---|---|
| [Evaluation gate](../.github/workflows/eval.yml) | Main-branch pushes and pull requests run offline tests, release checks and the simulated HTTP benchmark with core dependencies. Uploads evaluation and performance reports. | `make test`, `make gate`, `make perf-http` in a core environment. |
| [D1 forecast gate](../.github/workflows/forecast.yml) | Forecast and data-path changes train a fast bundle in a fresh catalog and run forecast tests plus bundle checks. Uploads the bundle and reports. | Run the commands in [D1 forecast gate](#d1-forecast-gate). |

## Regression demo

```sh
MOCK_LLM=true GATE_REGRESSION=old_refund_rule .venv/bin/pytest -q evaluation/test_gate.py
GATE_REGRESSION=old_refund_rule make regression
```

The direct pytest command returns a failing status because the seeded regression serves the superseded refund rule. The Make target succeeds when pytest reports that named safety failure. Run the gate again without `GATE_REGRESSION` to show the passing baseline.
