"""Calculate guarded cash rates, customer outcomes and overbooking risk.
All functions use explicit inputs and perform no I/O."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.stats import binom

CASH_ELASTICITY = -1.2
BASE_CONVERSION = 0.75
WALK_LIMIT = 0.02
WALK_COST_MULTIPLIER = 1.5
BOOKED, PRICED_OUT, DENIED, WALKED = range(4)
RETENTION = {"booked": 0.80, "priced_out": 0.55, "denied": 0.40, "walked": 0.20}


@dataclass(frozen=True)
class PriceRule:
    """Weights of forecast occupancy, pace and uncertainty in a nightly quote."""

    a: float
    b: float
    c: float
    target: float


@dataclass(frozen=True)
class Guests:
    """One-night synthetic customer requests sorted by resort-day and request order."""

    day: np.ndarray
    cash: np.ndarray
    price_draw: np.ndarray
    shows: np.ndarray
    retention_draw: np.ndarray


def nightly_prices(base_rate: np.ndarray, occupancy: np.ndarray, pace: np.ndarray,
                   width: np.ndarray, rule: PriceRule) -> np.ndarray:
    """Quote each resort's chronological stay dates in USD.
    Apply tariff bounds and a 10% step cap in cents, starting from the base rate."""
    base = np.rint(base_rate * 100).astype(int)
    multiplier = 1 + rule.a * (occupancy - rule.target) + rule.b * np.nan_to_num(pace) - rule.c * width
    desired = np.rint(base[:, None] * np.clip(multiplier, 0.80, 1.35)).astype(int)
    floor = (80 * base + 99) // 100
    ceiling = 135 * base // 100
    prices = np.empty_like(desired)
    previous = base
    for day in range(desired.shape[1]):
        low = np.maximum(floor, (90 * previous + 99) // 100)
        high = np.minimum(ceiling, 110 * previous // 100)
        prices[:, day] = np.clip(desired[:, day], low, high)
        previous = prices[:, day]
    return prices / 100


def max_buffer(capacity: int, show_rate: float, risk_limit: float = WALK_LIMIT) -> int:
    """Find the largest integer buffer with a binomial walk probability within the cap.
    The tail increases with booking count, so bracket then binary-search the limit."""
    if capacity < 0 or not 0 < show_rate <= 1 or not 0 < risk_limit < 1:
        raise ValueError("Expected nonnegative capacity, positive show rate and risk in (0, 1).")
    safe, upper = 0, 1
    while binom.sf(capacity, capacity + upper, show_rate) <= risk_limit:
        safe, upper = upper, 2 * upper
    while upper - safe > 1:
        middle = (safe + upper) // 2
        if binom.sf(capacity, capacity + middle, show_rate) <= risk_limit:
            safe = middle
        else:
            upper = middle
    return safe


def expected_walks(capacity: np.ndarray, bookings: np.ndarray, show_rate: np.ndarray) -> np.ndarray:
    """Compute expected arrivals above available capacity per resort-day.
    Use the truncated first moment of the binomial arrival count."""
    tail = binom.sf(capacity, bookings, show_rate)
    at_least_capacity = binom.sf(capacity - 1, np.maximum(bookings - 1, 0), show_rate)
    return np.maximum(0, bookings * show_rate * at_least_capacity - capacity * tail)


def _first_requests(day: np.ndarray, eligible: np.ndarray, limit: np.ndarray) -> np.ndarray:
    """Select the first eligible guests up to each resort-day's room limit.
    Count ranks within days using one linear pass over sorted requests."""
    chosen = np.flatnonzero(eligible)
    days = day[chosen]
    counts = np.bincount(days, minlength=len(limit))
    rank = np.arange(len(chosen)) - np.repeat(counts.cumsum() - counts, counts)
    return chosen[rank < limit[days]]


def simulate(guests: Guests, capacity: np.ndarray, base_rate: np.ndarray, prices: np.ndarray,
             buffer: np.ndarray) -> dict[str, np.ndarray]:
    """Count each customer's outcome and any room nights sold on their resort-day.
    The static quote has fixed conversion and all policies can reuse the same draws."""
    day = guests.day
    size = len(capacity)
    conversion = np.clip(BASE_CONVERSION * (prices / base_rate) ** CASH_ELASTICITY, 0, 1)
    eligible = ~guests.cash | (guests.price_draw < conversion[day])
    accepted = _first_requests(day, eligible, capacity + buffer)
    arriving = np.zeros(len(day), dtype=bool)
    arriving[accepted] = guests.shows[accepted]
    housed = _first_requests(day, arriving, capacity)

    outcome = np.full(len(day), PRICED_OUT, dtype=np.int8)
    outcome[eligible] = DENIED
    outcome[accepted] = BOOKED
    outcome[arriving] = WALKED
    outcome[housed] = BOOKED
    # Outcome codes follow RETENTION's insertion order.
    counts = np.bincount(day * 4 + outcome, minlength=size * 4).reshape(size, 4)
    retained = guests.retention_draw < np.asarray(list(RETENTION.values()))[outcome]
    loss_code = day[~retained] * 4 + outcome[~retained]
    lost = np.bincount(loss_code, minlength=size * 4).reshape(size, 4)
    rooms = np.bincount(day[housed], minlength=size)
    cash_rooms = np.bincount(day[housed[guests.cash[housed]]], minlength=size)
    return {
        "capacity": capacity, "room_nights_sold": rooms, "cash_room_nights": cash_rooms,
        "cash_revenue_usd": cash_rooms * prices, "unsold_room_nights": capacity - rooms,
        "requests": counts.sum(axis=1), "customers_retained": counts.sum(axis=1) - lost.sum(axis=1),
        "confirmed_requests": np.bincount(day[accepted], minlength=size),
        **{name: counts[:, i] for i, name in enumerate(RETENTION)},
        **{f"lost_{name}": lost[:, i] for i, name in enumerate(RETENTION)},
    }
