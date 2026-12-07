# Build the executive summary from computed figures in the same snapshot.
from datetime import date, timedelta
from sqlite3 import Connection

from app.config import settings
from app.schemas import Summary
from app.tokens.forecast import forecast_redemptions
from app.tokens.fraud import _daily_alerts
from app.tokens.metrics import compute_kpis


def summary(conn: Connection, as_of: date) -> Summary:
    """Describe outstanding tokens, projected demand, and yesterday's review queue.
    Keep the computed figures available alongside the rendered sentences."""
    kpis = compute_kpis(conn, as_of)
    forecast = forecast_redemptions(conn, as_of)
    alert_count = len(_daily_alerts(conn, as_of - timedelta(days=1), settings.analyst_capacity, as_of))
    projected_rt = sum(point.redeemed_rt for point in forecast.projection)
    numbers = kpis.model_dump(exclude={"as_of"}, exclude_none=True)
    numbers.update(projected_redemptions_rt=projected_rt, alerts_yesterday=alert_count)
    return Summary(
        text=(
            f"Outstanding tokens total {kpis.float_rt:,} RT with an estimated fulfillment exposure "
            f"of ${kpis.est_exposure_usd:,.2f}. Members redeemed a net {kpis.redemptions_last_month_rt:,} RT "
            f"last month. Projected net redemptions total {projected_rt:,} RT. "
            f"Analyst alerts yesterday totaled {alert_count:,}."
        ),
        numbers=numbers,
        mock=False,
    )
