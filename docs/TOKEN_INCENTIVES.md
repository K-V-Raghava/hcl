# Resort Token incentives

The campaign recommends member-specific bonuses, expiry reminders, and token-sale bundles within one monthly budget. The evaluation uses the synthetic GRI ledger.

## Member snapshot

| Feature | Definition at snapshot date T |
| --- | --- |
| Recency | Days since the last completed stay or posted redemption. A booking-linked `earn` records checkout in the synthetic ledger. Partner earns do not count. |
| Frequency | Distinct completed stays and posted redemptions in the trailing 12 calendar months. |
| Monetary | Number and gross RT amount of purchases in the trailing 12 calendar months. |
| Balance | Sum of signed ledger postings with `ts < T`, including refunds, fees and posted expiries. |
| Expiring balance | Outstanding FIFO RT due to expire in `[T, T + 90 days)`. Credits last 365 days. Subtract younger credits from the balance and cap the remainder by credits in the expiry window. |
| Profile | Tenure comes from the join date. Tier and dues are available at the configured current snapshot. Historical snapshots leave both fields unknown because the member table stores only current status. |
| Segment | Use the dashboard rules on wallet activity excluding expiry. Dormant starts beyond 365 days of inactivity and Drifting beyond 180. Hoarders have a top-quartile balance and no redemption in the past 180 days. Other wallets are Active. Members with no ledger activity are Dormant. |
| Fraud | Count uncapped rule cases first observable in the past 90 days. Rank scored members by their highest Isolation Forest member-day score over the same window. |

The snapshot excludes midnight on T and all later events. A redemption remains an activity event even if it is later refunded.

## Churn score and backtest

Apply a logistic transform to this fixed score. `R` is recency in days. Use tenure when the member has neither stayed nor redeemed.

```text
log_odds = -4 + min(R, 730) / 100
    + 0.35 × max(0, 3 - stays)
    + 0.18 × max(0, 2 - redemptions)
    + 0.35 × (no purchases)
churn_probability = 1 / (1 + exp(-log_odds))
```

The backtest uses features at 2025-12-01 and checks for a stay or redemption from 2025-12-01 through 2026-05-31. There were 218 churned members out of 1,927. Precision uses the top 193 scores. Break ties by member ID. The recency-only comparator ranks a member with no observed stay or redemption above the longest observed gap.

| Ranker | ROC AUC | Precision at top 10% |
| --- | ---: | ---: |
| Recency only | 0.8672 | 80.83% |
| Fixed churn score | 0.8570 | 77.20% |

Recency led on both metrics. The score is a heuristic. Its probabilities drive the simulation as assumptions and have no calibration claim.

## Monthly allocation

| Offer | Eligibility and terms |
| --- | --- |
| Bonus tokens | Active members with at least two stays and Drifting members with at least one stay in 12 months. Grant 100 RT plus 100 RT per stay and an extra 200 RT for Drifting members, capped at 1,000 RT. |
| Expiry nudge | Hoarders with RT expiring within 90 days receive a reminder and zero RT. |
| Token-sale bundle | Active members with two stays and at least three purchases in 12 months. Size the purchase from their average past order, rounded to 100 RT. Use a 10% bonus for three purchases or 15% for four or more. Adjust the purchase size to keep the bonus within 100–1,000 RT. |

The sale bundle takes priority when an Active member qualifies for both funded offers. Each recommendation explains the offer and includes the amount due to expire within 90 days. The ranking divides expected incremental member value by the dollar exposure of the bonus. Average spend is represented by an assumed $75 non-token contribution per completed stay.

```text
budget = budget_rt if supplied, otherwise floor(0.01 × outstanding RT)
blocked = recent fraud cases ∪ top 1% of members with an anomaly score
for each eligible member with a funded offer:
    priority = churn_probability × segment uplift × (12-month stays × $75)
               / (bonus RT × configured dollars per RT)
walk funded offers by descending priority, then expiring RT and member ID
skip blocked members and offers whose full bonus exceeds the remaining budget
reserve the full bonus for every selected offer
mark grants above 750 RT for analyst review
append eligible free expiry nudges in descending expiry amount order
```

The top 1% cutoff rounds up. The fraud guard also suppresses free reminders. Evaluation adds every planted-fraud member to the exclusion set. The API uses observed signals. The report counts withheld RT by running the same ranking and budget with the guard disabled and summing the bonus RT that would go to excluded members. The API also reports the total bonus RT attached to their candidates before budgeting.

The allocator uses whole offers. This can leave budget unused, while keeping the bundle terms intact. After feature computation, sorting takes `O(m log m)` time for `m` candidate offers. Both budget passes are linear.

## Synthetic simulation

The campaign starts on 2026-12-01 with 2,000 members and 2,715,500 RT in outstanding float. Both policies have a 27,155 RT promotional budget. Each reserves 27,100 RT. The blanket policy chooses 271 members uniformly at random for the same 100 RT offer. The personalized plan recommends 63 bonuses, 10 sale bundles and 56 expiry nudges. The simulation excludes 78 members in total, including 60 flagged by observed signals. No excluded member qualified for a funded personalized offer in this fixture.

- Run 32 seeds with the same retention draw per member across policies. Baseline retention probability is one minus the churn score.
- Assume retention uplift of 12 percentage points for Drifting, 4 for Active, 3 for Hoarders and 1 for Dormant. Bonuses have the same linear response in both policies and reach full uplift at 300 RT. A Hoarder reminder gets the full 3-point uplift with zero issuance.
- Assume 25% incremental take-up for sale bundles at $0.02 per paid RT. A bundle produces issuance, revenue and retention uplift only when taken. Grants pending analyst review stay reserved and contribute no issuance or uplift.
- Value a retained member at half their trailing annual contribution proxy over the six-month horizon. Exposure applies `settings.cost_per_rt_usd` to all newly issued RT, including purchased RT. ROI divides incremental retention contribution plus token-sale revenue minus exposure by that exposure.

Figures are means with the observed seed range in parentheses. View full precision in the [JSON report](../evaluation/results/incentives_report.json).

| Metric | No incentives | Blanket bonus | Personalized |
| --- | ---: | ---: | ---: |
| Members retained | 1,689.44 (1,665–1,713) | 1,693.38 (1,668–1,715) | 1,698.34 (1,676–1,719) |
| Retention rate | 84.47% (83.25–85.65%) | 84.67% (83.40–85.75%) | 84.92% (83.80–85.95%) |
| Additional retained | 0 | 3.94 (1–8) | 8.91 (4–16) |
| Incremental token-sale revenue | $0 | $0 | $48.13 ($0–$120) |
| Added liability in RT | 0 | 27,100 | 28,746.88 (26,100–32,700) |
| Added exposure in USD | $0 | $271 | $287.47 ($261–$327) |
| ROI | Undefined | 39.67% (−58.49–190.59%) | 77.06% (−24.59–239.29%) |
| Bonus RT withheld by fraud guard | 0 | 1,090.63 (400–1,700) | 0 |

## Trade-offs

- **Liability and retention.** More paid RT increases fulfillment exposure. Reminders avoid new issuance but could increase redemption costs by reducing breakage. The simulator prices newly issued RT only.
- **Gaming.** Members could delay stays to qualify for win-back offers or inflate purchase frequency. Rule alerts, anomaly screening and analyst review limit issuance. False positives can also suppress legitimate offers.
- **Fairness.** Prior stay and purchase requirements favor members with longer or richer histories. Tier and dues do not affect the score or ranking. Measure offer coverage and fraud exclusions across tenure and spend bands before any live use.
- **Evidence.** The uplift, price, and contribution are assumptions. The ledger contains existing members, so this evaluates retention and token-sale growth within that roster. Acquisition and actual campaign effects require additional evidence.

## Run

From the repository root with the synthetic database ready, generate the report and run the tests.

```sh
.venv/bin/python -m evaluation.incentives_sim
MOCK_LLM=true .venv/bin/pytest -q tests/test_incentives.py
MOCK_LLM=true .venv/bin/pytest -q
```

With the API running, request the first 20 offers with a custom 10,000 RT budget.

```sh
curl 'http://127.0.0.1:8000/tokens/incentives?limit=20&budget_rt=10000'
```

`limit` defaults to 50 and accepts 1–500. The budget defaults to floored 1% of the float and accepts zero for free reminders only. Campaign totals describe the full selection. The result limit affects only the returned offer list. Offers above the review threshold are recommendations pending analyst approval.
