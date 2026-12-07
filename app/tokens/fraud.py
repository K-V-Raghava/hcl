# Score ledger evidence per member and day for the analyst review queue.
import logging
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import accumulate
from math import prod
from operator import attrgetter
from sqlite3 import Connection
from typing import NamedTuple

import networkx as nx
import pandas as pd

from app.config import settings
from app.schemas import FraudAlert


_LOG = logging.getLogger(__name__)
_WEIGHTS = {
    "TRANSFER_RING": 0.9,
    "NEW_DEVICE_FAST_BURN": 0.8,
    "VELOCITY_BURST": 0.7,
    "DORMANT_REACTIVATION": 0.6,
    "PURCHASE_REFUND_CYCLE": 0.6,
}
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_FORTNIGHT = 14 * _DAY
_WEEK = 7 * _DAY


class _Transaction(NamedTuple):
    tx_id: str
    member_id: str
    ts: datetime
    kind: str
    amount: int
    ref_tx_id: str | None
    counterparty_id: str | None
    device_id: str


@dataclass
class _Case:
    observed: date
    reasons: set[str] = field(default_factory=set)
    evidence: dict[str, int] = field(default_factory=dict)


_Cases = dict[tuple[str, date], _Case]


def _record(
    cases: _Cases, member: str, day: date, reason: str, rows: Iterable[_Transaction],
    *, observed: date | None = None,
) -> None:
    """Combine the reasons available on a case's first observable evening.
    A later hit cannot rewrite or reissue the alert already sent for this member-day."""
    observed = observed or day
    case = cases.get((member, day))
    if case is None or observed < case.observed:
        case = cases[member, day] = _Case(observed)
    if observed != case.observed:
        return
    case.reasons.add(reason)
    case.evidence.update((row.tx_id, row.amount) for row in rows)


def _velocity(spend: list[_Transaction], start: date, end: date, cases: _Cases) -> None:
    """Find bursts of outgoing transfers and redemptions with a rolling hour.
    Assign a burst to the day of the debit that completes the window."""
    left = total = 0
    covered_day = None
    covered_through = -1
    for right, row in enumerate(spend):
        total -= row.amount
        while row.ts - spend[left].ts > _HOUR:
            total += spend[left].amount
            left += 1
        day = row.ts.date()
        if right - left + 1 >= 5 and total >= 1_000 and start <= day <= end:
            # The window only moves forward. Skip evidence already recorded for this day.
            first = max(left, covered_through + 1) if day == covered_day else left
            _record(cases, row.member_id, day, "VELOCITY_BURST", spend[first:right + 1])
            covered_day, covered_through = day, right


def _burn_windows(
    rows: list[_Transaction], debit_positions: list[int], start: date, end: date, cases: _Cases
) -> None:
    """Check debit totals after first device use or a return from dormancy.
    Prefix sums and binary search measure each window against its opening balance."""
    debits = [rows[i] for i in debit_positions]
    debit_times = [row.ts for row in debits]
    totals = list(accumulate((-row.amount for row in debits), initial=0))
    devices: set[str] = set()
    balance = 0
    for i, row in enumerate(rows):
        day = row.ts.date()
        if start <= day <= end:
            windows = []
            # A member's very first device is their baseline, not a "new" device: without this,
            # every member's first purchase-and-redeem trip would look like a fast burn.
            if devices and row.device_id not in devices:
                windows.append(("NEW_DEVICE_FAST_BURN", _DAY, 70))
            if i and row.ts - rows[i - 1].ts >= 180 * _DAY:
                windows.append(("DORMANT_REACTIVATION", 2 * _DAY, 60))
            for reason, duration, percent in windows:
                first = bisect_left(debit_positions, i)
                stop = bisect_right(debit_times, row.ts + duration)
                required = max(500, (percent * balance + 99) // 100)
                crossing = bisect_left(totals, totals[first] + required, first + 1, stop + 1)
                if crossing <= stop:
                    observed = debits[crossing - 1].ts.date()
                    # Include supporting spend through this evening, within the rule's time window.
                    stop = bisect_left(debit_times, pd.Timestamp(observed + _DAY), crossing, stop)
                    _record(cases, row.member_id, day, reason, [row, *debits[first:stop]], observed=observed)
        devices.add(row.device_id)
        balance += row.amount


def _refund_cycles(rows: list[_Transaction], start: date, end: date, cases: _Cases) -> None:
    """Find clusters of three or more purchases promptly reversed by refunds.
    A purchase contributes once, and the latest qualifying refund dates the case."""
    purchases = {row.tx_id: row for row in rows if row.kind == "purchase"}
    pairs: dict[str, tuple[_Transaction, _Transaction]] = {}
    for refund in rows:
        if refund.kind == "refund" and refund.amount < 0 and refund.ref_tx_id in purchases:
            purchase = purchases[refund.ref_tx_id]
            if timedelta(0) <= refund.ts - purchase.ts <= 2 * _DAY:
                pairs.setdefault(purchase.tx_id, (purchase, refund))
    if len(pairs) < 3:
        return

    ordered = sorted(pairs.values(), key=lambda pair: pair[0].ts)
    purchase_times = [purchase.ts for purchase, _ in ordered]
    for purchase, refund in ordered:
        day = refund.ts.date()
        if not start <= day <= end:
            continue
        first = bisect_left(purchase_times, purchase.ts - _FORTNIGHT)
        stop = bisect_right(purchase_times, purchase.ts + _FORTNIGHT)
        eligible = [
            pair for pair in ordered[first:stop]
            if (pair[1].ts, pair[1].tx_id) <= (refund.ts, refund.tx_id)
        ]
        current = eligible.index((purchase, refund))
        left = 0
        first_match = None
        last_match = current
        for right in range(current, len(eligible)):
            while eligible[right][0].ts - eligible[left][0].ts > _FORTNIGHT:
                left += 1
            if left > current:
                break
            if right - left >= 2:
                if first_match is None:
                    first_match = left
                last_match = right
        if first_match is not None:
            # Every matched window includes the current purchase, so their union is contiguous.
            evidence = (row for pair in eligible[first_match:last_match + 1] for row in pair)
            _record(cases, refund.member_id, day, "PURCHASE_REFUND_CYCLE", evidence)


def _walk_ring(
    graph: nx.DiGraph, legs: tuple[_Transaction, ...], visited: set[str]
) -> Iterator[tuple[_Transaction, ...]]:
    """Extend a transfer path with strictly later, similarly sized legs.
    Stop at five legs and yield only closures with at least three members."""
    first, last = legs[0], legs[-1]
    for target, edge in graph[last.counterparty_id].items():
        closes = target == first.member_id
        if (closes and len(legs) < 2) or (not closes and (target in visited or len(legs) == 4)):
            continue
        transfers = edge["transfers"]
        offset = bisect_right(transfers, last.ts, key=attrgetter("ts"))
        while offset < len(transfers) and transfers[offset].ts - first.ts <= _WEEK:
            row = transfers[offset]
            offset += 1
            if 5 * abs(row.amount - first.amount) > -first.amount:
                continue
            path = (*legs, row)
            if closes:
                yield path
            else:
                yield from _walk_ring(graph, path, visited | {target})


def _transfer_rings(ledger: pd.DataFrame, start: date, end: date, cases: _Cases) -> None:
    """Look for temporal transfer cycles inside strongly connected components.
    Group parallel transfers on an edge so timelines can be searched independently."""
    transfers = ledger.loc[
        (ledger["kind"] == "transfer_out") & (ledger["amount"] < 0)
        & ledger["counterparty_id"].notna() & (ledger["member_id"] != ledger["counterparty_id"])
        & (ledger["ts"] >= pd.Timestamp(start - _WEEK)) & (ledger["ts"] < pd.Timestamp(end + _DAY))
    ]
    edges: defaultdict[tuple[str, str], list[_Transaction]] = defaultdict(list)
    for row in map(_Transaction._make, transfers.itertuples(index=False, name=None)):
        edges[row.member_id, row.counterparty_id].append(row)

    graph = nx.DiGraph()
    graph.add_edges_from((sender, receiver, {"transfers": rows}) for (sender, receiver), rows in edges.items())
    for members in nx.strongly_connected_components(graph):
        if len(members) < 3:
            continue
        component = graph.subgraph(members)
        for sender, receiver, data in component.edges(data=True):
            for first in data["transfers"]:
                for legs in _walk_ring(component, (first,), {sender, receiver}):
                    day = legs[-1].ts.date()
                    if day >= start:
                        for leg in legs:
                            _record(cases, leg.member_id, day, "TRANSFER_RING", legs)


def _scan(conn: Connection, start: date, end: date, as_of: date) -> dict[date, list[FraudAlert]]:
    """Rank uncapped cases by the evening their evidence first meets a rule.
    Burn windows can open two days before delivery, so check those pattern dates too."""
    end = min(end, as_of - _DAY)
    if end < start:
        return {}
    ledger = pd.read_sql_query("""
        SELECT tx_id, member_id, ts, type AS kind, amount, ref_tx_id, counterparty_id, device_id
        FROM token_tx WHERE ts < ? ORDER BY member_id, ts, tx_id
    """, conn, params=((end + _DAY).isoformat(),), parse_dates=["ts"])

    cases: _Cases = {}
    pattern_start = start - 2 * _DAY
    in_range = ledger["ts"] >= pd.Timestamp(pattern_start)
    active = ledger.loc[in_range, "member_id"]
    for _, group in ledger[ledger["member_id"].isin(active)].groupby("member_id", sort=False):
        rows = list(map(_Transaction._make, group.itertuples(index=False, name=None)))
        # Spending rules track member-initiated redemption and transfer debits.
        debit_positions = [
            i for i, row in enumerate(rows)
            if row.kind in {"redeem", "transfer_out"} and row.amount < 0
        ]
        _velocity([rows[i] for i in debit_positions], pattern_start, end, cases)
        _burn_windows(rows, debit_positions, pattern_start, end, cases)
        _refund_cycles(rows, pattern_start, end, cases)
    _transfer_rings(ledger, pattern_start, end, cases)

    # BR10: these cases go to an analyst for review. They do not block transactions.
    ranked = []
    for (member, day), case in cases.items():
        if case.observed < start:
            continue
        reasons = [reason for reason in _WEIGHTS if reason in case.reasons]
        score = 1 - prod(1 - _WEIGHTS[reason] for reason in reasons)
        risk = sum(-amount for amount in case.evidence.values() if amount < 0)
        alert = FraudAlert(
            member_id=member, case_date=day, score=score, reasons=reasons,
            evidence_tx_ids=sorted(case.evidence),
        )
        ranked.append((case.observed, -score, -risk, member, day, alert))
    _LOG.debug("Scored %d token fraud cases for %s through %s", len(ranked), start, end)
    demand: dict[date, list[FraudAlert]] = {}
    for observed, *_, alert in sorted(ranked):
        demand.setdefault(observed, []).append(alert)
    return demand


def _review_queue(cases: list[FraudAlert], limit: int) -> list[FraudAlert]:
    """Keep the highest-ranked case per member within one evening's capacity.
    Two pattern dates for the same member can become observable on the same day."""
    seen: set[str] = set()
    queue = []
    for alert in cases:
        if len(queue) >= limit:
            break
        if alert.member_id not in seen:
            queue.append(alert)
            seen.add(alert.member_id)
    return queue


def _daily_alerts(conn: Connection, day: date, limit: int, as_of: date) -> list[FraudAlert]:
    """Return a snapshot's daily review queue up to the requested capacity.
    Share capacity handling between the public queue and executive summary."""
    return alerts_by_day(conn, day, day, limit, as_of=as_of).get(day, [])


def fraud_alerts(conn: Connection, day: date, limit: int = settings.analyst_capacity) -> list[FraudAlert]:
    """Return the highest-priority distinct member alerts for a single day.
    Rank by score, debit evidence in RT, and member ID in that order."""
    return _daily_alerts(conn, day, limit, settings.as_of)


def scan(conn: Connection, start: date, end: date) -> list[FraudAlert]:
    """Return every case first observable in the inclusive date range.
    Preserve the daily ordering before member deduplication and the capacity cut."""
    return [case for cases in _scan(conn, start, end, settings.as_of).values() for case in cases]


def alerts_by_day(
    conn: Connection, start: date, end: date, limit: int = settings.analyst_capacity,
    *, as_of: date = settings.as_of,
) -> dict[date, list[FraudAlert]]:
    """Build capacity-limited queues for an inclusive date range in one scan.
    Preserve the scan's daily ranking and allow health reports to use their snapshot cutoff."""
    if limit <= 0:
        return {}

    return {day: _review_queue(cases, limit) for day, cases in _scan(conn, start, end, as_of).items()}
