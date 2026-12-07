# D1 pricing, retention and overbooking

Across five synthetic demand seeds, daily pricing driven by LightGBM increased occupied room share by **2.88 percentage points**, cash room revenue by **$540,022**, and retained customers by **4,209** against the fixed tariff. Using the same rule with seasonal-naive occupancy filled 421 more rooms on average. LightGBM earned $53,269 more in cash room revenue and had 1,337 fewer denials.

## Run

```sh
.venv/bin/python -m evaluation.pricing_sim
MOCK_LLM=true .venv/bin/pytest -q tests/forecast/test_pricing.py
MOCK_LLM=true .venv/bin/pytest -q
```

Use the committed full D1 bundle and a generated 40-resort catalog. The simulator opens the catalog read-only. Run `make data` if you need to build the synthetic catalog. Use `DB_PATH` to specify its path. The simulation uses the forecasting dependencies installed for D1 and runs offline. It writes `artifacts/forecast/pricing_report.json`, with all metrics and paired differences as mean, minimum and maximum across seeds. [D1 forecasting setup](D1_FORECASTING.md)

`GET /forecast/pricing` serves the report summary, 90 nightly quotes per resort, and the per-resort buffer recommendations. The route returns 404 if the report is missing and 503 if it cannot be read. The report identifies its source forecast version. Regenerate it when using a different accepted bundle.

## Evaluation design

- **Holdout window** is December 1, 2026 through February 28, 2027, inclusive. It includes 40 resorts and 3,600 resort-days. The five seeds are 1101 through 1105. Each policy sees exactly the same requests, price sensitivity, show decisions and retention draws within a seed.
- **Parameter selection** uses dated rolling-origin LightGBM predictions for September 2 through November 30, 2026 and demand seeds 1001 and 1002. The tuning origin is September 1. Interval residuals and booking history were available by that origin. Year-ago pace uses historical bookings active at the equivalent cutoff, with a 364-day offset. The grid searches 36 combinations. It maximizes room nights subject to at least matching the fixed tariff's portfolio and peak cash revenue in tuning. If no combination meets both floors, it maximizes the weaker revenue ratio, breaking ties on nights. The selected `a=1.00`, `b=0.05`, `c=0.10`, and target `0.88` are fixed across the holdout.
- **Fixed tariff** uses the simulator's constant base USD rate per resort. Seasonal-naive occupancy supplies the planning reference, and the constant tariff gives a fixed cash conversion probability.
- **Dynamic naive** uses same-weekday occupancy from 52 weeks earlier. **Dynamic LightGBM** uses published `occ_p50`. Both use the same pace, interval width and coefficients to isolate the point forecast's effect. The committed D1 backtest scores 4.05% occupancy WAPE for LightGBM and 14.20% for seasonal naive.
- **Unconstrained demand** uses D1's pre-admission arrival intensity, including the climate profile, weekday mix, holiday and event lifts, growth, AR(1) noise and 12% over-ask. The simulation convolves each segment's daily check-in intensity with its D1 stay-length distribution and samples Poisson requests for each night. It models one synthetic customer per room-night request. A single real multi-night trip would create correlated nights and can have different outcomes.
- **Cash response** uses constant elasticity −1.2 and 75% conversion at the base rate. The simulator assigns tariffs by calendar and booking characteristics, so it supplies no causal estimate of elasticity. Cash shoppers convert with probability `0.75 × (quote / tariff)^(-1.2)`. The cash shopper pool is scaled by `1 / 0.75` so its expected base-rate qualifying demand matches D1. D1 redistributes demand across eligible segments at resorts that decline tokens. Owner, exchange and token requests are price-insensitive and generate zero cash room revenue.

## Pricing and admission

```text
pace = on-books occupancy − last-year on-books occupancy (0 if missing)
width = occ_p90 − occ_p10
desired = base_rate × clip(1 + a × (occ_p50 − target) + b × pace − c × width, 0.80, 1.35)
quote = desired constrained to 90–110% of the previous day's quote
start the previous quote at the base tariff and enforce both limits in cents

for each customer request in resort-day order:
    classify a cash guest who fails the price draw as priced out
    otherwise admit in request order up to capacity + buffer
    classify a qualifying guest above that limit as denied
for each accepted guest who shows:
    serve the first capacity arrivals and classify any excess as walked
classify other accepted guests as booked
apply the outcome's retention probability to the customer's fixed retention draw
```

The replay applies one public cash quote per resort-night to the full synthetic request pool. It holds inventory during a single booking wave and applies cancellations by arrival. D1 releases inventory as cancellations occur and forbids overbooking. Use the estimates as a controlled pricing and buffer comparison for the single-wave admission model.

## Held-out pricing results

Values are means with observed seed ranges in parentheses. Booking rate is occupied room-nights divided by open capacity. ADR is cash room revenue divided by occupied cash nights. RevPAR divides cash room revenue by available room-nights across all segments. Denied requests qualified at the price but hit the booking limit.

| Metric | Fixed tariff | Dynamic naive | Dynamic LightGBM |
|---|---:|---:|---:|
| Booking rate | 67.74% (67.32–68.36%) | 70.72% (70.25–71.37%) | 70.62% (70.18–71.30%) |
| Room nights sold | 290,814 (289,019–293,488) | 303,589 (301,597–306,375) | 303,168 (301,281–306,079) |
| Cash room revenue | $30.100m ($29.879m–$30.383m) | $30.587m ($30.348m–$30.872m) | $30.640m ($30.424m–$30.936m) |
| Cash ADR | $255.96 ($255.77–$256.10) | $235.22 ($234.84–$235.57) | $237.34 ($236.97–$237.77) |
| Cash RevPAR | $70.11 ($69.60–$70.77) | $71.25 ($70.69–$71.91) | $71.37 ($70.87–$72.06) |
| Unsold nights | 138,486 (135,812–140,281) | 125,711 (122,925–127,703) | 126,132 (123,221–128,019) |
| Denied requests | 54,992 (51,015–57,358) | 53,769 (49,423–56,294) | 52,432 (48,467–54,787) |

| Forecast-defined cohort | Resort-days | Fixed occupancy | LightGBM occupancy | LightGBM cash lift |
|---|---:|---:|---:|---:|
| Shoulder weeks, forecast weekly mean 50% to under 75% | 1,133 | 56.96% | 62.88% | +$227,923 |
| Ten lowest-occupancy resorts by 90-day forecast mean | 900 | 52.87% | 59.10% | +$273,048 |
| Peak nights, forecast occupancy at least 85% | 1,521 | 80.20% | 79.95% | +$222,173 |

The cohorts can overlap. Shoulder-week denials rose from 1,162 to 2,348 when discounts brought more customers to some limited nights. Peak denials fell from 47,984 to 42,103 while cash revenue increased by 1.42%.

## Retention

Each one-night customer is booked, priced out, denied or walked. The probability of returning is assumed to be 80%, 55%, 40% or 20%, respectively. Voluntary cancellations count as booked for retention and contribute no occupied nights. A customer can still return after a denial, walk or price-out. Lost customers in these categories are the ones whose return draw failed.

| Mean customers across seeds | Fixed tariff | Dynamic LightGBM |
|---|---:|---:|
| Requests | 468,487 | 468,487 |
| Retained | 338,912 | 343,121 |
| Retention rate | 72.34% | 73.24% |
| Lost after being priced out | 24,891 | 19,238 |
| Lost after denial | 33,032 | 31,488 |
| Lost after a walk | 0 | 0 |
| Lost from the three improper booking outcomes | 57,923 | 50,726 |

Dynamic LightGBM retained **4,209 additional customers** (4,128–4,262) and improved retention by **0.898 percentage points** (0.893–0.912). Another 74,641 booked customers did not return on average, compared with 71,652 under the fixed tariff.

## Overbooking buffer

D1 admits a reservation only when its entire stay fits available inventory, so the current buffer is zero. For this analysis, estimate show rates from the simulator's accepted bookings with arrival dates before each cutoff. Use creation-to-arrival bands of 0–7, 8–30, 31–90, 91–180, 181–365 and 366+ days. The simulator records cancellations and models no separate no-show category. Draw each request's lead band from the resort's historical mix, and draw its show outcome from that band's rate. The pooled show rate `p` is the weighted mean. Independent draws give `arrivals ~ Binomial(bookings, p)`. Use the largest integer `k` with `P(arrivals > capacity | bookings = capacity + k) ≤ 2%`. This bound is for the chance of any walk on a fully booked resort-night.

Across the 40 resorts, proposed buffers range from **3 to 27 rooms** or **7.32% to 15.88% of capacity**. The largest modeled walk probability at the proposed limit is **1.96%**. Coral Cove has a 5-room buffer for its 52 rooms, or 9.62%, with a 1.52% probability at the limit. The report lists rooms, percentages, lead-band show rates and modeled risk for all 40 resorts.

| Metric | Dynamic LightGBM, zero buffer | Dynamic LightGBM, proposed buffer |
|---|---:|---:|
| Occupied room-nights | 303,168 | 321,966 |
| Additional occupied room-nights vs zero buffer | 0 | 18,798 (17,199–19,475) |
| Expected walks at simulated booking counts | 0 | 35.90 (33.77–37.23) |
| Walks observed in seeded simulation | 0 | 43 (35–54) |
| Cash revenue after walk costs | $30.640m | $32.691m |

Walk costs are 1.5 times the night's quoted cash ADR per walked guest. Net revenue is gross cash room revenue less that cost. The simulation uses independent shows and historical acceptance patterns. Group travel, weather, channel mix and changing cancellation timing can invalidate its walk probabilities.

## Operating trade-offs

- Fairness comes from one public rate per resort-night and the same cap for each cash guest. Keep confirmed quotes fixed when applying future recommendations. Steep date-to-date increases can still affect affordability within the cap.
- Cash uplift depends on elasticity and conversion assumptions. The five-seed range measures variation under the chosen model. Real elasticity would need price-response data and a controlled experiment.
- The buffer is a capacity-planning experiment. Early cancellations can refill through normal booking. Re-estimate residual show-up risk from actual on-the-books reservations at decision time before accepting extra bookings.
