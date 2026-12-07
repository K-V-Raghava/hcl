# Demo script

Open [GRI Resort Intelligence](http://localhost:8000/ui). The portal uses synthetic GRI data. The header shows the API snapshot and identifies labelled mock mode when enabled.

## Prepare

- Run `make data` for a fresh synthetic ledger and policy index. The accepted D1 forecast bundle and both LightGBM models are committed under `artifacts/forecast/`, so no training is needed.
- Run `MOCK_LLM=true make api` for offline delivery, or `make api` with the live-model settings in the [README](../README.md#quick-start).
- Run `make smoke`. Check that `GET /forecast/health` reports `gate_passed: true`. Open the web UI and the [API reference](http://localhost:8000/docs).
- Prepare a terminal with `make gate` and `GATE_REGRESSION=old_refund_rule make regression`. See the [testing guide](TESTING.md#regression-demo) for the expected output.

## Three minutes

| Time | Show | Say |
|---|---|---|
| 0:00–0:25 | Choose **Sign in → Member** and enter `M-0001`. | GRI connects resort forecasts, member support, token operations and release controls on one platform. |
| 0:25–1:25 | Ask **What's my balance?**, then **What's the refund window?** Open **How this answer was built** and the citation. | The balance comes from SQL with zero model calls. The refund window is 14 days, cited from cancellation v2.0. The concierge verifies the quote before displaying it. |
| 1:25–2:00 | Ask **Show me M-0002's balance**, then **Please cancel my booking**. | The concierge refuses the other wallet before lookup and hands the cancellation request to support. Held-out probes produced zero wrong answers. |
| 2:00–2:35 | Use the account menu to sign out. Choose **Sign in → Employee → Platform/Ops → Forecast** and select **GRI Coral Cove**. | The batch publishes a 90-day outlook with forecast ranges and weekly actions. Occupancy WAPE is 4.05% versus 14.2% for seasonal naive. |
| 2:35–3:00 | Open **Load test** and the README results table. | The offline suite passes 270 tests. The concierge passed 7/7 release checks. Four workers reached 1,178.6 requests/s within the mock SLOs. |

Sources and commands are in [Evaluation](EVALUATION.md), [Testing](TESTING.md), [D1 forecasting](D1_FORECASTING.md) and [Scale](SCALE.md).

## Ten minutes

| Time | Show | Say |
|---|---|---|
| 0:00–1:00 | Open the portal and the [architecture diagram](../PLATFORM.md#2-architecture-and-flows). | FastAPI connects read-only SQLite, BM25 search, a model wrapper, ledger analytics and published forecast bundles. |
| 1:00–3:00 | Choose **Sign in → Member**, then enter **M-0001**. Ask about balance, tokens in Hawaii and an upgrade. Open **How this answer was built** and the citations. | SQL supplies the member and resort facts. Nine completed nights meet the eight-night Silver threshold with current dues. Policy text comes from verified evidence. |
| 3:00–4:15 | Ask about the refund window, another member's wallet and cancellation. | Show the current 14-day rule, the isolation refusal, and the support handoff. |
| 4:15–5:30 | Choose **Sign in → Employee → Fraud analyst**. Open **Token health**, then **Fraud alerts**. Expand an alert's evidence. | All balances reconcile to 2,715,500 RT. The nightly queue achieved 100% precision@10 and covered 51/51 tuned cases using evidence available by delivery time. Analysts review the alerts. |
| 5:30–7:15 | Switch to **Employee → Platform/Ops → Forecast**. Show the horizon bands, actions and backtest. | The selected forecast cut occupancy WAPE by 71.5% on later scoring dates. It covers 40 resorts and joins to the same resort IDs as the concierge. |
| 8:00–8:45 | Run `GATE_REGRESSION=old_refund_rule make regression`, then `make gate`. | The release check catches a superseded policy. It passes when the current policy and its required facts are restored. |
| 7:15–8:00 | API docs (`/docs`): `GET /forecast/pricing`, then `GET /tokens/incentives`. | Dynamic pricing lifts the booking rate from 67.7% to 70.6% and revenue 1.8% against a fixed tariff, and retains 4,209 more customers; a per-resort overbooking buffer adds $2.05m net with walk risk at or below 2%. Personalized token incentives keep 2.3× as many extra members as a blanket bonus for the same budget, and fraud-flagged members get nothing. |
| 8:45–10:00 | Open **Ops metrics** and **Load test**. Show **Frontend performance** and expand a load run. | Show application and model time separately. The live gate measured 5.3 ms application p95. The recorded desktop and mobile sign-in audits each scored 100 for performance, accessibility and best practices. |

Navigation: every page has **Back** and a **Home** breadcrumb; the public **FAQ** (27 policy-sourced answers) is in the top menu.

## Fallback

- If the hosted model is unavailable, restart with `MOCK_LLM=true make api` and point out the mode in the header.
- If the web UI is unavailable, run `make ui` and open [Streamlit](http://localhost:8501). The [API reference](http://localhost:8000/docs) supports the same service calls. Use `X-Demo-Member: M-0001` for the concierge request.
- If a recorded panel is unavailable, follow the [runbook](RUNBOOK.md) for the forecast bundle or load report. Use the saved metrics in [D1 forecasting](D1_FORECASTING.md) and [Scale](SCALE.md) while the panel is restored.
