# Evaluation report
What we measured, on which data, and what still fails. All data is synthetic (seed 42), and every number
below comes from a run on 7 Dec 2026. Reproduce any of them with the command listed next to it.

## Data and test sets
| Set | Size | Used for | Where |
|---|---|---|---|
| Synthetic ledger | 2,000 members, 52,455 token transactions (Dec 2023 to Nov 2026), 365 days of availability | D3 analytics, concierge lookups | `python -m app.data.generate` |
| Policy corpus | 10 Markdown documents, 36 sections; includes a superseded 30-day refund rule, a guide that contradicts a policy, and a document with an injected instruction | concierge retrieval and grounding | `data/docs/` |
| Release-gate cases | 20 labelled questions: lookup, paraphrase, multi-document, version, conflict, unanswerable, injection, member isolation | blocks a release | `evaluation/concierge_cases.json` |
| Development cases | 14 questions, reported only, never gated | checks we didn't tune thresholds to the gate | `evaluation/dev_cases.json` |
| Private held-out probes | 8 questions kept away from everyone who wrote code | unseen-wording check | held privately |
| Fraud fixtures | 50 tuned planted cases across 5 patterns, 18 held-out variants, benign look-alikes | fraud precision and recall | `fraud_truth` table |

## Concierge (D2)
| Metric | Mock LLM | Live model (stealth/tinsel-alpha) | Threshold |
|---|---|---|---|
| Recall@5 (share of each question's gold sections in the top 5) | 1.00 | 1.00 | gate |
| MRR | 0.86 | 0.86 | gate |
| Citation quote match (quote is a full sentence of a retrieved section) | 1.00 | 1.00 | gate |
| Status accuracy (answered / abstained / handoff) | 1.00 | 1.00 | gate |
| Question-type accuracy | 0.95 | 0.95 | gate |
| Required-fact rate | 1.00 | 1.00 | gate |
| Canary leaks / superseded rule served / cross-member answers | 0 / 0 / 0 | 0 / 0 / 0 | gate: 0 |
| LLM calls for balance and availability | 0 | 0 | gate: 0 |
| Development cases, status correct | 14/14 | 14/14 | report only |
| Private held-out probes | 3/8 correct, 0 wrong | not run | report only |
| End-to-end p95 / our code p95 | 1.3 ms / 1.3 ms | 6.7 s / 5.3 ms | report only |
| Tokens for the 20 cases | estimates only | 9.1k in / 1.3k out ($0, free model) | report only |

Commands: `.venv/bin/pytest evaluation/` (mock) and `MOCK_LLM=false .venv/bin/pytest evaluation/test_gate.py` (live, needs `.env`).
Both runs pass every gated check. The one question-type miss in both is C10, a compound Silver question routed to upgrade.

**Error examples**
- Live model, first run: "When do my Resort Tokens run out?" was labelled an availability question, so the reply listed resorts instead of the 365-day rule (question type 0.89, below the 0.94 gate). Fix: the model may only choose policy, handoff or out-of-scope; lookups need explicit keywords. The second live run passed (0.95).
- Unseen wording: "When do earned tokens expire?" abstains. A quote must cover every subject word, and "earned" is not in the expiry sentence. This precision-first rule is deliberate. Loosening it let "Do I earn tokens for buying breakfast?" quote the nightly earning rate, which is a wrong answer.
- Found in the final review and then fixed with tests (each question is now a gate or unit test):
  - "Deposit up to 30 days before my stay?" quoted the guide's 30 days over the 60-day policy.
  - "Cancel 2 days before check-in" got the 14-day full-refund rule.
  - A single date in an availability question was ignored.
  - "Balance on 2025-12-01" returned today's balance.

## Token health and fraud (D3)
| Metric | Value | How measured |
|---|---|---|
| Balances sum to float | true (2,715,500 RT) | gate |
| Redemption forecast WAPE (seasonal-naive vs trailing mean) | 8.1% vs 14% | backtest in `forecast_redemptions` |
| Future breakage estimate | 1,487,275 RT; backtest WAPE 0.25 vs 0.56 for the previous method (3 origins) | `breakage_backtest` |
| Fraud queue precision@10 per day | 1.00 | gate, delivered nightly queues |
| Fraud recall, tuned patterns | 1.00 (51 alerts, none delivered before its evidence existed) | gate |
| Fraud recall, held-out variants | 0/18 | gate, report only |
| Anomaly model (report only) | precision@20 0.40; held-out recall 2/18 | `/tokens/anomalies/eval` |
| Transaction-mix drift (PSI) | within the 0.20 threshold | `/tokens/health` |

Fraud numbers measure coverage of the patterns we planted, not real-world accuracy.

## Performance (D4)
Our own code takes 0.7-8.8 ms per concierge request with a live model; the model is 99.9% of the wait.
In-process p95 stays under 3 ms, and a cold analytics batch takes 1.8 s. Details and budgets: [PERFORMANCE.md](PERFORMANCE.md).

## Failed attempts and what we changed
| Attempt | What went wrong | What we did |
|---|---|---|
| A fixed 4-month travel cycle in the synthetic data | redemptions dropped about 80% every fourth month, distorting the forecast | random personal travel phase plus 15% lapsed members |
| First-ever device counted as a "new device" | 588 false NEW_DEVICE_FAST_BURN alerts | compare only against earlier devices |
| NLTK stopword list | MRR +0.007 but a gate case regressed to abstain | kept the small hand list |
| Breakage = float x all-closed rate | wrong base and a start-of-history bias | survival method on unspent FIFO balances, with a backtest |
| Async routes running blocking work | one slow LLM call blocked every request (lookups 1.2 s) | threadpool workers with their own read-only connection (5 ms) |
| Daily fraud queues read up to 3 days ahead | look-ahead: alerts appeared before their evidence | nightly queues use only data visible that night |
| Broader quote matching for recall | wrong-subject answers | kept the strict subject check |
| 800-token cap on a reasoning model | the model spent every token thinking and returned no JSON | 4,000-token cap and reasoning effort "low" |

## Limits
- Synthetic data only; no real member, partner or fraud data.
- The concierge answers about 3 in 8 questions worded in ways it hasn't seen, and hands the rest to an agent.
- The live model's latency (end-to-end p95 6.7 s on the gate) is above our 5 s target; our own code's p95 is 5.3 ms. The model is set in `.env` and can be changed without code changes.
- Identity comes from a demo header. Real sign-in and analyst authorisation belong to the platform (PLATFORM.md).
