# Project monthly net redemptions and compare two forecasts on the latest actuals.
from collections.abc import Sequence
from datetime import date
from sqlite3 import Connection
from statistics import mean

import pandas as pd

from app.schemas import MonthPoint, RedemptionForecast
from app.tokens.metrics import NET_REDEEMED_SQL


def _wape(actual: Sequence[int], predicted: Sequence[int | float]) -> float | None:
    """Measure total absolute forecast error relative to total actual redemptions.
    A zero actual total leaves WAPE undefined."""
    total = sum(actual)
    return sum(abs(a - p) for a, p in zip(actual, predicted, strict=True)) / total if total else None


def forecast_redemptions(conn: Connection, as_of: date, months: int = 3) -> RedemptionForecast:
    """Forecast the unclosed month onwards from the same months one year earlier.
    With less than 15 full months, project the mean of up to three recent months."""
    if months < 0:
        raise ValueError("months must be nonnegative")

    month = pd.Period(as_of, freq="M")
    cutoff = month.start_time.date().isoformat()
    monthly = dict(conn.execute(f"""
        SELECT SUBSTR(tx.ts, 1, 7), SUM({NET_REDEEMED_SQL})
        FROM token_tx AS tx
        LEFT JOIN token_tx AS original
            ON tx.type = 'refund' AND tx.ref_tx_id = original.tx_id AND original.ts < :cutoff
        WHERE tx.ts < :cutoff
        GROUP BY 1
    """, {"cutoff": cutoff}))
    calendar = pd.period_range(min(monthly), month - 1, freq="M") if monthly else []
    history = [MonthPoint(month=str(period), redeemed_rt=monthly.get(str(period), 0)) for period in calendar]
    actuals = [point.redeemed_rt for point in history]
    wape = None
    projection = []

    if len(history) >= 15:
        wape = _wape(actuals[-3:], actuals[-15:-12])
        # Each baseline prediction uses only actuals available before its own month.
        baseline = _wape(actuals[-3:], [mean(actuals[i - 3:i]) for i in range(len(actuals) - 3, len(actuals))])
        seasonal_label = f"{wape:.2f}" if wape is not None else "unavailable"
        baseline_label = f"{baseline:.2f}" if baseline is not None else "unavailable"
        method = f"seasonal-naive (backtest WAPE {seasonal_label} vs trailing-mean {baseline_label})"
        by_month = {point.month: point.redeemed_rt for point in history}
        for offset in range(months):
            period = month + offset
            estimate = by_month[str(period - 12)]
            projection.append(MonthPoint(month=str(period), redeemed_rt=estimate))
            by_month[str(period)] = estimate
    else:
        method = "trailing-mean"
        estimate = round(mean(actuals[-3:])) if actuals else 0
        projection = [MonthPoint(month=str(month + offset), redeemed_rt=estimate) for offset in range(months)]

    return RedemptionForecast(history=history, projection=projection, method=method, wape=wape)
