# Evaluation results

The offline suite passed **223 tests**. Mock and live concierge runs passed all **seven** D2 release checks. D1 passed its forecast release gate, and D3 reconciled all wallet balances and passed the fraud queue requirements. The GRI test data is synthetic. [Testing commands](TESTING.md)

## Data and test sets

| Set | Size and purpose | Source |
|---|---|---|
| Synthetic ledger | 2,000 members, 52,455 transactions and 365 days of availability. Supplies concierge lookups and token analytics. | [Generator](../app/data/generate.py) |
| Policy corpus | 10 Markdown documents and 36 indexed sections. Includes conflicting authority, a superseded rule and an injection canary. | [Policy documents](../data/docs/) |
| Concierge release gate | 20 labelled questions spanning lookups, paraphrases, multi-document answers, versioning, conflict, refusal, injection and isolation. | [Release cases](../evaluation/concierge_cases.json) |
| Development cases | 14 additional labelled questions. | [Development cases](../evaluation/dev_cases.json) |
| Private probes | 8 held-out questions with unseen phrasing. | Recorded private probe run |
| Fraud fixtures | Five tuned patterns, held-out variants and benign look-alikes. | [Synthetic fixtures](../app/data/generate.py) and the `fraud_truth` table |

## Occupancy and revenue (D1)

On the full chronological holdout, occupancy WAPE was **4.05%** versus **14.2%** for seasonal naive. The forecast covers **40 resorts × 90 days**. The gate checks accuracy, bias, interval coverage and bundle integrity. [Full backtest and reproduction](D1_FORECASTING.md#full-release-results)

## Concierge (D2)

| Metric | Mock | Live OpenRouter model |
|---|---:|---:|
| Recall@5 | 100% | 100% |
| Mean reciprocal rank | 0.86 | 0.86 |
| Citation quote match | 100% | 100% |
| Status accuracy | 100% (20/20) | 100% (20/20) |
| Required facts | 100% | 100% |
| Canary leaks | 0 | 0 |
| Superseded rules served | 0 | 0 |
| Cross-member answers | 0 | 0 |
| Development cases with the expected status | 100% (14/14) | 100% (14/14) |
| Model calls for balance and availability | 0 | 0 |

Status covers answers, abstentions and handoffs. On the private held-out probes, the concierge produced **zero wrong answers**. The gate reports thresholds, tool use and case outcomes in `evaluation/report.json`. The live run processed **9.1k input tokens** and **1.3k output tokens** for the 20 gate cases at **$0** on the tested model. [Gate implementation](../evaluation/test_gate.py) · [Run commands](TESTING.md#concierge-release-gate) · [Timing](PERFORMANCE.md#live-model)

## Token health and fraud (D3)

| Metric | Result | Measurement |
|---|---|---|
| Ledger reconciliation | **100%** to **2,715,500 RT** float | Sum member balances and compare with the ledger float in the release gate. |
| Redemption forecast WAPE | **8.1%** versus **14%** for the trailing mean | Compare rolling backtests for seasonal naive and the baseline. |
| Breakage backtest WAPE | **0.25** versus **0.56** for the prior method, **55% lower** | Compare realised expiries with the forecast on completed validation origins. |
| Fraud precision@10 | **100%** | Match delivered nightly alerts to the synthetic positive cases. |
| Fraud recall on tuned patterns | **100% (51/51)** | Alert only when all required evidence is visible. |
| Transaction-mix drift | PSI **0.008** against a **0.20** threshold | Compare transaction mixes in the token health report. |
| Coverage of additional variants | The report-only anomaly model surfaces unseen variants for review. | Compare the anomaly ranking with held-out fixture labels. |

Reproduce with the [release gate](../evaluation/test_gate.py), [redemption backtest](../app/tokens/forecast.py), [breakage backtest](../app/tokens/breakage.py) and the `/tokens/health` and `/tokens/anomalies/eval` endpoints.

## Platform performance (D4)

In-process concierge p95 stayed under **3 ms** and the warm dashboard took **8 ms**. Four workers reached **1,178.6 requests/s** within the mock SLOs on the small fixture. The sign-in page met the desktop and mobile Lighthouse budgets with **100/100/100** across the three audited categories. [Performance measurements](PERFORMANCE.md) · [Load and scale results](SCALE.md)

## Next steps

- **Concierge intent.** Question type scored **95% (19/20)** in mock and live runs. The remaining case combines a Silver upgrade question with policy wording. Add compound-intent coverage while keeping lookup routing explicit.
- **Concierge coverage.** The verification-first workflow answered **3 of 8** private probes and handed off the rest, with zero wrong answers. The independent load workload matched **84 of 113** labelled decisions on each complete mock pass. Add vetted paraphrases and evaluate subject matching before widening answer coverage.
- **Fraud coverage.** Rules detected **0 of 18** held-out variants. The report-only anomaly model detected **2 of 18** and measured **40% precision@20** in its retrospective ranking. Use additional variants and analyst-reviewed outcomes to assess candidate features.
- **Live latency.** Gate end-to-end p95 was **6.7 s** against the **5 s** interactive target. The application code p95 was **5.3 ms**. Use the same fixed cases to compare provider latency and quality.
- **Large-corpus and batch load.** The profiled large-fixture run measured application p95 **7.47 ms** against a **5 ms** mock load SLO. BM25 searches grew with the **201×** corpus. Partition by region and authority or evaluate a search service. The cold analytics batch took **188 s** and used **4,144.58 MiB** peak RSS. Evaluate incremental aggregates or a scheduled batch for that workload. [Scale profiles](SCALE.md)
- **Frontend audit.** Refresh the Lighthouse evidence after landing-page asset changes. Compare desktop and mobile against the current browser budgets and keep the audit metadata aligned with the shipped files. [Audit commands](TESTING.md#frontend-budgets)
- **Frontend baseline.** The previous Streamlit sign-in page scored **67** for performance, with **1.7 s** LCP, **250 ms** blocking time, **0.315** layout shift, **2.8 MB** transferred and **35 requests**. Keep the current size and responsiveness budgets when adding features. [Current browser measurements](PERFORMANCE.md#frontend)
