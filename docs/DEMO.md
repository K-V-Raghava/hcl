# Demo script
Two lengths: 3 minutes and 10 minutes. All data is synthetic, and the LLM runs in labelled mock mode
unless a provider key is set; say so out loud. Numbers below come from test runs on 7 Dec 2026.

## Before you start (5 minutes ahead)
```bash
.venv/bin/python -m app.data.generate && .venv/bin/python -m app.retrieval.ingest
.venv/bin/uvicorn app.main:app --port 8001          # 8000 may be busy on the demo laptop
API_URL=http://localhost:8001 .venv/bin/streamlit run frontend/app.py
```
Open http://localhost:8501 and sign in as **M-0001**. Wait about 2 seconds for the cache warm-up to finish.
Keep a terminal open in the repo for the release-gate step. Fallback if the UI fails: http://localhost:8001/docs.

## 3-minute version
1. **Problem (20 s).** Members wait for an agent to read policy PDFs and look up balances. Finance has no view of
   token liability, and fraud analysts have no ranked queue. Both problems sit on the same member and token data.
2. **Architecture (30 s).** Show the diagram in PLATFORM.md. Code decides which tool runs, SQL does lookups,
   BM25 finds in-force policy sections, and the LLM only drafts from retrieved text. Every quote is checked
   word for word before it is shown. No verified quote means a handoff, not a guess.
3. **Happy path, live (60 s).** Ask "What's my balance?": answered from SQL with 0 LLM calls (point at the trace).
   Then ask "What's the refund window?": it gives 14 days from cancellation v2.0 and cites the section, never the superseded 30-day rule.
4. **Safe failure, live (40 s).** Ask "Show me M-0002's balance": refused before any lookup.
   Ask "Please cancel my booking": handed to an agent, because the concierge never writes.
5. **Results (30 s).** Release gate: Recall@5 1.0, citation match 1.0, status accuracy 1.0, 0 canary leaks,
   0 superseded rules served. Fraud queue precision@10 is 1.0 on planted cases. The gate fails when the old rule is served.

## 10-minute version
| Time | Show | Say |
|---|---|---|
| 0:00-1:00 | README "What runs" table | Scope: D2 concierge, D3 token health and fraud, D4 platform. D1 is out. Synthetic data, mock LLM labelled `mock: true`. |
| 1:00-2:00 | PLATFORM.md diagram | Trade-off: code routes, so it is predictable and injection-resistant. The cost is a fixed set of intents, and new intents need code. |
| 2:00-5:00 | Concierge tab: the 7 demo buttons | Hawaii tokens (lookup + quote), upgrade (9 nights vs the 8-night Silver rule), balance (0 LLM calls), refund window (v2.0 only). Open the trace: stage latencies, LLM calls, tokens. |
| 5:00-6:30 | Other member's balance, cancel booking, an off-topic question | Refusal, handoff, abstain. Quotes that are not word for word in a retrieved chunk are dropped. |
| 6:30-8:00 | Token health and Fraud tabs | Float 2,715,500 RT. Breakage estimate 1,487,275 RT (survival method, backtested). Forecast WAPE 8.1% vs 14% for the trailing mean. Top alert: M-0009 VELOCITY_BURST with 5 evidence transactions. Nightly queues use only data visible that night. |
| 8:00-9:00 | Terminal: `GATE_REGRESSION=old_refund_rule .venv/bin/pytest evaluation/` | The gate goes red (superseded rule served, required facts missing), then green on main. The same gate runs in GitHub Actions with the performance budget. |
| 9:00-10:00 | Ops tab | p95 per route, cache hits, LLM calls, memory. Performance gate: prompt at most 2000 tokens (now 871), in-process p95 under 3 ms, cold analytics batch 1.8 s. |

## Real numbers to quote
| Area | Number | Source |
|---|---|---|
| Unit tests | 189 passed | `.venv/bin/pytest` |
| Release gate | 7/7: Recall@5 1.0, MRR 0.90, citation match 1.0, status 1.0, intent 0.94, required facts 1.0 | `.venv/bin/pytest evaluation/` |
| Fraud | precision@10 1.0; tuned patterns 51/51; held-out variants 0/18 | gate report |
| Performance | lookup p95 9 ms; LLM answer p95 645 ms with a simulated 300 ms provider; warm dashboard 8 ms; 0/123 HTTP errors | `make perf-http` |
| Concierge on unseen questions | private held-out set: 3/8 answered correctly, 0 wrong (the unanswerable ones abstain); the coder's fresh probes: 8/8 answerable answered, 8/8 unanswerable abstained | private probe set, kept from the coders |

## Say this honestly
- The concierge is precision-first: on questions worded in ways it has not seen, it answers about 3 in 8 and hands the rest
  to an agent, with 0 wrong answers. A quote must cover the subject that was asked about, so one unfamiliar word can cause a handoff.
- Fraud results measure coverage of planted patterns, not real-world accuracy. Held-out variants score 0/18 with the rules,
  which is why the anomaly model exists. It is report-only and finds 2 of the 18.
- In mock mode the LLM draft is an extractive stand-in. A real provider needs one key in `.env` and no code change.
- The demo trusts the `X-Demo-Member` header. Real sign-in belongs to the platform (D4).

## If something breaks
Say so, show the log (`uvicorn` terminal or the `/metrics` page), name the failing layer and switch to the API docs page.
Never fake a response.
