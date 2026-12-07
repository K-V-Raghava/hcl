# Builds the synthetic GRI catalog, bookings and ledger for the concierge and token analytics.
# The offline command replaces the generator's tables together and reports its invariant checks.
from __future__ import annotations

import argparse
import logging
import random
import sqlite3
from collections import defaultdict, deque
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from faker import Faker

from app.config import settings
from app.db import connect, init_db

_LOG = logging.getLogger(__name__)
_HISTORY_START = date(2023, 12, 1)
_TOKEN_LIFE = timedelta(days=365)
_THANKSGIVING_STAY = date(2027, 11, 24)
_DEMO_MEMBERS = ("M-0001", "M-0002", "M-0003")
_PARTNER_NAMES = (
    "Azure Passage", "Sierra Escapes", "Cedar Atlas", "Pacific Loom",
    "Harbor Meridian", "Solstice Stays", "Cobalt Coast", "Terra Vista",
    "Lantern Trail", "Arbor Tide", "Crescent Isle", "Marigold Journeys",
)
_DESTINATIONS = {
    "California": ("CA", (
        ("US", "San Diego"), ("US", "Santa Barbara"), ("US", "Palm Springs"),
        ("US", "Monterey"), ("US", "Napa"), ("US", "Lake Tahoe"),
    )),
    "Florida": ("FL", (
        ("US", "Miami"), ("US", "Key West"), ("US", "Orlando"),
        ("US", "Naples"), ("US", "Clearwater"), ("US", "St. Augustine"),
    )),
    "Colorado": ("CO", (
        ("US", "Aspen"), ("US", "Vail"), ("US", "Breckenridge"),
        ("US", "Steamboat Springs"), ("US", "Estes Park"),
    )),
    "Mexico": ("MX", (
        ("Mexico", "Cancún"), ("Mexico", "Tulum"), ("Mexico", "Cozumel"),
        ("Mexico", "Puerto Vallarta"), ("Mexico", "Cabo San Lucas"),
    )),
    "Caribbean": ("CB", (
        ("Bahamas", "Nassau"), ("Jamaica", "Montego Bay"), ("Barbados", "Bridgetown"),
        ("Dominican Republic", "Punta Cana"), ("Saint Lucia", "Soufrière"),
    )),
    "Europe": ("EU", (
        ("Portugal", "Lagos"), ("Spain", "Palma"), ("Italy", "Sorrento"),
        ("Greece", "Chania"), ("France", "Nice"),
    )),
    "Southeast Asia": ("SEA", (
        ("Thailand", "Phuket"), ("Indonesia", "Ubud"), ("Vietnam", "Da Nang"),
        ("Malaysia", "Langkawi"), ("Philippines", "El Nido"),
    )),
}
_PATTERNS = (
    "VELOCITY_BURST", "NEW_DEVICE_FAST_BURN", "DORMANT_REACTIVATION",
    "PURCHASE_REFUND_CYCLE", "TRANSFER_RING",
)


class GenerationInvariantError(RuntimeError):
    """A generated dataset failed an invariant before it could be committed."""


class _Resort(NamedTuple):
    """Catalog row in schema order."""

    resort_id: str
    name: str
    brand: str
    partner_id: str | None
    region: str
    country: str
    city: str
    amenities: str
    accepts_tokens: int


_DEMO_RESORTS = (
    _Resort("R-HI-01", "GRI Coral Cove", "GRI", None, "Hawaii", "US", "Maui", "beach,pool,spa", 1),
    _Resort("R-HI-02", "GRI Palm Bay", "GRI", None, "Hawaii", "US", "Oahu", "beach,pool", 0),
    _Resort("R-HI-03", "GRI Lava Ridge", "GRI", None, "Hawaii", "US", "Big Island", "hiking,pool", 1),
)
_DEMO_RATES = dict(zip((resort.resort_id for resort in _DEMO_RESORTS), (120, 0, 95)))


class _Booking(NamedTuple):
    """Booking row in schema order."""

    booking_id: str
    member_id: str
    resort_id: str
    check_in: str
    nights: int
    status: str
    created_at: str


class _Transaction(NamedTuple):
    """Ledger row in schema order with provisional IDs until expiry is complete."""

    tx_id: str
    member_id: str
    ts: str
    type: str
    amount: int
    ref_tx_id: str | None
    counterparty_id: str | None
    resort_id: str | None
    partner_id: str | None
    booking_id: str | None
    device_id: str
    channel: str


def _at(day: date, hour: int = 0) -> datetime:
    """Return a synthetic timestamp at the given hour.
    Dates and times in the fixture use a single timezone-free clock."""
    return datetime(day.year, day.month, day.day, hour)


def _catalog(rng: random.Random, partners: list[tuple[str, str]]) -> tuple[list[_Resort], dict[str, int]]:
    """Build the resort catalog and base rates.
    The three Hawaii rows have fixed rates for the demo."""
    resorts = list(_DEMO_RESORTS)
    rates = _DEMO_RATES.copy()
    for region, (code, destinations) in _DESTINATIONS.items():
        for index, (country, city) in enumerate(destinations, 1):
            resort_id = f"R-{code}-{index:02d}"
            partner_id, brand = rng.choice(partners) if index % 3 == 0 else (None, "GRI")
            suffix = rng.choice(("Retreat", "Lodge", "Gardens", "Haven"))
            accepts = int(index != 2)
            resorts.append(_Resort(
                resort_id, f"{brand} {city} {suffix}", brand, partner_id,
                region, country, city, "pool,restaurant,spa", accepts,
            ))
            rates[resort_id] = rng.randint(70, 185) if accepts else 0
    return resorts, rates


def _nightly_rate(resort_id: str, base_rate: int, day: date) -> int:
    """Apply the seasonal rates to token-accepting resorts.
    The same formula prices historical bookings and future inventory."""
    if resort_id in _DEMO_RATES or base_rate == 0:
        return base_rate
    if day.month in (6, 7, 8, 12):
        return base_rate + 15
    if day.month in (4, 5, 9):
        return base_rate - 10
    return base_rate


def _availability(
    rng: random.Random, resorts: list[_Resort], rates: dict[str, int]
) -> list[tuple[str, str, int, int]]:
    """Build one inventory row per resort per day for the next 365 days.
    Holiday inventory is tighter, with fixed coverage for the Thanksgiving demo."""
    rows = []
    for offset in range(365):
        day = settings.as_of + timedelta(days=offset)
        thanksgiving = 0 <= (day - _THANKSGIVING_STAY).days < 4
        holiday = thanksgiving or (day.month, day.day) in {(1, 1), (7, 4), (12, 24), (12, 25), (12, 31)}
        ceiling = 4 if holiday else 8 if day.weekday() >= 4 else 12
        for resort in resorts:
            resort_id = resort.resort_id
            units = rng.randint(0, ceiling)
            if thanksgiving and resort_id in _DEMO_RATES:
                units = 0 if resort_id == "R-HI-03" and day.day == 26 else rng.randint(1, 3)
            rows.append((resort_id, day.isoformat(), units, _nightly_rate(resort_id, rates[resort_id], day)))
    return rows


class _History:
    """Collect events and assign stable links before writing the ledger."""

    def __init__(self, rng: random.Random, resorts: list[_Resort]) -> None:
        """Start an empty history for this generation run.
        Keep token-accepting resorts handy for the scripted redemptions."""
        self.rng = rng
        self.token_resorts = [resort.resort_id for resort in resorts if resort.accepts_tokens]
        self.bookings: list[_Booking] = []
        self.transactions: list[_Transaction] = []
        self.by_member: dict[str, list[_Transaction]] = defaultdict(list)

    def post(
        self, member: str, at: datetime, kind: str, amount: int, *,
        ref_tx_id: str | None = None, counterparty_id: str | None = None,
        resort_id: str | None = None, partner_id: str | None = None,
        booking_id: str | None = None, device: int = 1, channel: str = "app",
    ) -> str:
        """Record a signed ledger event and return its provisional ID.
        Refunds, transfer legs and truth rows use this ID until the final ordering."""
        tx_id = f"T-{len(self.transactions) + 1:08d}"
        row = _Transaction(
            tx_id, member, at.isoformat(timespec="seconds"), kind, amount, ref_tx_id,
            counterparty_id, resort_id, partner_id, booking_id, f"D-{member}-{device}", channel,
        )
        self.transactions.append(row)
        self.by_member[member].append(row)
        return tx_id

    def book(
        self, member: str, resort_id: str, check_in: date, nights: int, status: str, created: date
    ) -> _Booking:
        """Record a booking and return the row for related ledger events.
        Booking dates are separate from the timestamps of purchases and redemptions."""
        booking = _Booking(
            f"B-{len(self.bookings) + 1:06d}", member, resort_id, check_in.isoformat(),
            nights, status, created.isoformat(),
        )
        self.bookings.append(booking)
        return booking

    def redeem(self, booking: _Booking, at: datetime, amount: int, device: int = 1) -> str:
        """Post a redemption tied to its booking and resort.
        The returned ID can also be used to reverse a cancelled redemption."""
        return self.post(
            booking.member_id, at, "redeem", -amount, resort_id=booking.resort_id,
            booking_id=booking.booking_id, device=device,
        )

    def scenario_redemption(self, member: str, at: datetime, amount: int, device: int = 1) -> str:
        """Create a future token booking for a scripted redemption.
        Scripted amounts are chosen for the ledger scenario."""
        stay = settings.as_of + timedelta(days=self.rng.randint(15, 330))
        booking = self.book(member, self.rng.choice(self.token_resorts), stay, 2, "booked", at.date() - timedelta(days=1))
        return self.redeem(booking, at, amount, device)

    def transfer(self, sender: str, receiver: str, at: datetime, amount: int) -> str:
        """Post the reciprocal transfer legs at the same timestamp.
        Return the outbound ID because the sender initiated the transfer."""
        incoming = f"T-{len(self.transactions) + 2:08d}"
        outgoing = self.post(sender, at, "transfer_out", -amount, ref_tx_id=incoming, counterparty_id=receiver)
        self.post(receiver, at, "transfer_in", amount, ref_tx_id=outgoing, counterparty_id=sender)
        return outgoing

    def expire(self) -> dict[str, int]:
        """Post unspent credit remainders at their expiry timestamps.
        Process each wallet once in time order and return its amount expiring within 30 days."""
        cutoff = _at(settings.as_of).isoformat()
        horizon = _at(settings.as_of + timedelta(days=30)).isoformat()
        expiring = {}
        for member, events in self.by_member.items():
            credits: deque[tuple[str, int]] = deque()
            ordered = sorted(events, key=lambda tx: (tx.ts, tx.tx_id))
            # A final pass at the snapshot catches expiries after the member's last activity.
            for tx in [*ordered, None]:
                while credits and credits[0][0] < cutoff and (tx is None or credits[0][0] <= tx.ts):
                    expires_at, remaining = credits.popleft()
                    self.post(member, datetime.fromisoformat(expires_at), "expire", -remaining, channel="web")
                if tx is None:
                    break
                if tx.amount > 0:
                    expires_at = (datetime.fromisoformat(tx.ts) + _TOKEN_LIFE).isoformat()
                    credits.append((expires_at, tx.amount))
                    continue
                debit = -tx.amount
                while debit and credits:
                    expires_at, remaining = credits.popleft()
                    consumed = min(debit, remaining)
                    debit -= consumed
                    if remaining > consumed:
                        credits.appendleft((expires_at, remaining - consumed))
                if debit:
                    raise GenerationInvariantError(f"Wallet {member} goes negative at {tx.ts} ({tx.type})")
            expiring[member] = sum(amount for expires_at, amount in credits if expires_at < horizon)
        return expiring


def _earn_stay(history: _History, booking: _Booking) -> None:
    """Post 10 RT per completed night at checkout.
    Associate the earn with the completed booking for reconciliation."""
    checkout = date.fromisoformat(booking.check_in) + timedelta(days=booking.nights)
    history.post(
        booking.member_id, _at(checkout, 11), "earn", 10 * booking.nights,
        resort_id=booking.resort_id, booking_id=booking.booking_id,
    )


def _regular_history(
    history: _History, member: str, resorts: list[_Resort], rates: dict[str, int], partner_ids: list[str]
) -> None:
    """Simulate ordinary stays, funding and partner activity over three years.
    One stay per 4-month block at a fixed personal phase keeps gaps near 120 days (never dormant-looking)."""
    rng = history.rng
    # Uniform phase over a whole 120-day block, so every calendar month gets similar traffic
    # (a narrower range left the 4th month of each block almost empty). It starts at day 4 so the
    # first top-up purchase (4 days before check-in) never falls before the history start.
    travel_offset = rng.randint(4, 123)
    stay_length = rng.choice((3, 4, 5, 7, 10))
    # About 15% of members stop travelling after a random block and never return, giving realistic
    # drifting and dormant segments without creating dormant-reactivation look-alikes.
    lapse_block = rng.randint(3, 8) if rng.random() < 0.15 else None
    for month_index in range(0, 36, 4):
        if lapse_block is not None and month_index // 4 >= lapse_block:
            break
        year, month = divmod(_HISTORY_START.month - 1 + month_index, 12)
        season = date(_HISTORY_START.year + year, month + 1, 1)
        check_in = season + timedelta(days=travel_offset + rng.randint(0, 20))
        nights = rng.randint(max(1, stay_length - 4), stay_length)
        checkout = check_in + timedelta(days=nights)
        if check_in - timedelta(days=3) >= settings.as_of or check_in < settings.as_of <= checkout:
            continue  # redemption after the ledger history, or a stay still in progress on as_of
        resort = rng.choice(resorts)
        resort_id = resort.resort_id
        status = "cancelled" if rng.random() < 0.06 else "completed"
        if check_in >= settings.as_of:
            status = "booked"  # prepaid upcoming stay: tokens already redeemed, no earn yet
        booking = history.book(member, resort_id, check_in, nights, status, check_in - timedelta(days=7))
        redeem = resort.accepts_tokens and rng.random() < 0.88
        cost = sum(
            _nightly_rate(resort_id, rates[resort_id], check_in + timedelta(days=night))
            for night in range(nights)
        ) if redeem else 0
        if redeem or status == "cancelled" or rng.random() < 0.55:
            history.post(
                member, _at(check_in - timedelta(days=4), 10), "purchase",
                cost + rng.randrange(50, 500, 50), channel=rng.choice(("web", "app", "call_center")),
            )
        if redeem:
            tx_id = history.redeem(booking, _at(check_in - timedelta(days=3), 10), cost)
            if status == "cancelled":
                history.post(
                    member, _at(check_in - timedelta(days=2), 10), "refund", cost,
                    ref_tx_id=tx_id, resort_id=resort_id, booking_id=booking.booking_id,
                )
        if status == "completed":
            _earn_stay(history, booking)
            if rng.random() < 0.12:
                partner = rng.choice(partner_ids)
                history.post(member, _at(checkout, 13), "earn", rng.randint(50, 150), partner_id=partner, channel="partner")
                if rng.random() < 0.4:
                    history.post(member, _at(checkout, 14), "fee", -40, partner_id=partner, channel="partner")

    if lapse_block is None and rng.random() < 0.16:
        check_in = settings.as_of + timedelta(days=rng.randint(7, 350))
        history.book(
            member, rng.choice(resorts).resort_id, check_in, rng.randint(2, 7), "booked",
            settings.as_of - timedelta(days=7),
        )


def _demo_history(history: _History) -> None:
    """Create the three profiles' fixed stays and balances.
    M-0001 retains part of a December credit after two FIFO redemptions."""
    first, second, third = _DEMO_MEMBERS
    history.post(first, _at(date(2025, 12, 10), 10), "purchase", 2200, channel="web")
    history.post(first, _at(date(2026, 10, 3), 10), "purchase", 1700, channel="web")
    history.post(second, _at(_HISTORY_START), "purchase", 200, channel="web")
    history.post(second, _at(date(2026, 1, 4), 10), "purchase", 4200, channel="web")
    stays = (
        (first, "R-HI-01", date(2026, 2, 12), 4),
        (first, "R-HI-03", date(2026, 7, 6), 5),
        (second, "R-HI-01", date(2026, 3, 4), 8),
        (second, "R-HI-03", date(2026, 6, 19), 7),
        (second, "R-HI-01", date(2026, 10, 10), 7),
        (third, "R-HI-02", date(2026, 8, 3), 10),
    )
    for member, resort, day, nights in stays:
        booking = history.book(member, resort, day, nights, "completed", day - timedelta(days=7))
        if member != third:
            history.redeem(booking, _at(day - timedelta(days=3), 10), nights * _DEMO_RATES[resort])
        _earn_stay(history, booking)


def _funded_refund(history: _History, member: str, at: datetime, delay_hours: int) -> list[str]:
    """Post a purchase and full refund with the given turnaround time.
    The original purchase ID is retained on the reversal."""
    purchase = history.post(member, at, "purchase", 800, channel="web")
    refund = history.post(
        member, at + timedelta(hours=delay_hours), "refund", -800, ref_tx_id=purchase, channel="call_center",
    )
    return [purchase, refund]


def _fraud_history(history: _History, members: Iterator[str]) -> list[tuple[str, str, str, str, int]]:
    """Plant eight separated cases per pattern on reserved members.
    Truth identifies outbound ring legs and the activity that constitutes each other case."""
    truth = []
    for pattern_index, pattern in enumerate(_PATTERNS):
        for index in range(8):
            variant = max(0, index - 5)
            start = _at(date(2026, 9, 1) + timedelta(days=9 * index + 2 * pattern_index), 9)
            if variant == 0 and index == 5 and pattern == "VELOCITY_BURST":
                start = _at(date(2026, 11, 30), 9)
            if pattern == "TRANSFER_RING":
                count = (history.rng.randint(3, 5), 6, 4)[variant]
                step = (1, 2, 2)[variant]
                ring = [next(members) for _ in range(count)]
                for leg, sender in enumerate(ring):
                    history.post(sender, start - timedelta(days=8), "purchase", 350 if leg else 1100)
                amounts = (700, 950 if variant == 2 else 720, 680, 730, 710, 705)
                case_date = (start + timedelta(days=(count - 1) * step)).date().isoformat()
                for leg, sender in enumerate(ring):
                    receiver = ring[(leg + 1) % count]
                    tx_id = history.transfer(sender, receiver, start + timedelta(days=leg * step), amounts[leg])
                    truth.append((tx_id, pattern, sender, case_date, int(variant > 0)))
                continue

            member = next(members)
            case_date = start.date().isoformat()
            ids = []
            if pattern == "VELOCITY_BURST":
                count, minutes, amount = ((5, 10, 220), (4, 30, 400), (6, 20, 270))[variant]
                history.post(member, start - timedelta(days=10), "purchase", 2200)
                for leg in range(count):
                    ids.append(history.scenario_redemption(member, start + timedelta(minutes=minutes * leg), amount))
            elif pattern in ("NEW_DEVICE_FAST_BURN", "DORMANT_REACTIVATION"):
                if pattern == "NEW_DEVICE_FAST_BURN":
                    gap, device = 10, 2
                    delay, amount = ((6, 1050), (30, 800), (26, 950))[variant]
                else:
                    gap, device = (195, 150, 195)[variant], 1
                    delay, amount = ((26, 850), (26, 850), (72, 850))[variant]
                history.post(member, start - timedelta(days=gap), "purchase", 1500)
                first_burn = 150 if pattern == "NEW_DEVICE_FAST_BURN" and variant == 0 else 100
                ids.append(history.scenario_redemption(member, start, first_burn, device))
                ids.append(history.scenario_redemption(member, start + timedelta(hours=delay), amount, device))
            else:
                # The second variant spaces three otherwise prompt refunds outside a 14-day window.
                step, delay = ((3, 18), (9, 60), (8, 36))[variant]
                for purchase_index in range(3):
                    at = start + timedelta(days=purchase_index * step)
                    ids.extend(_funded_refund(history, member, at, delay))
                case_date = (at + timedelta(hours=delay)).date().isoformat()
            truth.extend((tx_id, pattern, member, case_date, int(variant > 0)) for tx_id in ids)
    return truth


def _lookalikes(history: _History, members: Iterator[str], partner_ids: list[str]) -> None:
    """Add six examples of each benign pattern with separate members.
    Include activity that resembles only one part of the corresponding fraud rule."""
    for index in range(6):
        at = _at(date(2026, 9, 12) + timedelta(days=12 * index), 10)
        promo, relative_a, relative_b, refund, traveler, new_phone = (next(members) for _ in range(6))
        partner = history.rng.choice(partner_ids)
        for member in (promo, relative_a, relative_b, refund, traveler, new_phone):
            history.post(member, at - timedelta(days=30), "purchase", 1800)
        for bonus in range(5):
            history.post(
                promo, at + timedelta(minutes=7 * bonus), "earn", 80,
                partner_id=partner, channel="partner",
            )
        history.transfer(relative_a, relative_b, at, 650)
        history.transfer(relative_b, relative_a, at + timedelta(days=1), 650)
        _funded_refund(history, refund, at, 20)
        history.post(traveler, at - timedelta(days=480), "purchase", 300)
        history.scenario_redemption(traveler, at, 1300)
        history.post(new_phone, at, "earn", 25, device=2, partner_id=partner, channel="partner")
        history.post(new_phone, at + timedelta(hours=2), "fee", -40, device=2, partner_id=partner, channel="partner")


def _members(
    history: _History, member_ids: list[str], resorts: list[_Resort], seed: int
) -> list[tuple[str, str, str, str, str, str, int, str]]:
    """Build synthetic profiles using completed nights and each member's first transaction.
    The first three profiles have explicit demo tiers and dues status."""
    faker = Faker("en_US")
    Faker.seed(seed)
    faker.seed_instance(seed)
    rng = history.rng
    regions = ("Hawaii", *_DESTINATIONS)
    home_resorts = {
        region: [resort.resort_id for resort in resorts if resort.region == region]
        for region in regions
    }
    yearly_nights: dict[str, int] = defaultdict(int)
    for booking in history.bookings:
        if booking.status == "completed" and date.fromisoformat(booking.check_in).year == settings.as_of.year:
            yearly_nights[booking.member_id] += booking.nights

    rows = []
    for member in member_ids:
        region = rng.choice(regions)
        dues_current = int(rng.random() >= 0.09)
        nights = yearly_nights[member]
        tier = "Member"
        if dues_current and nights >= settings.gold_nights:
            tier = "Gold"
        elif dues_current and nights >= settings.silver_nights:
            tier = "Silver"
        if member == "M-0001":
            region, tier, dues_current = "California", "Member", 1
        elif member == "M-0002":
            tier, dues_current = "Gold", 1
        elif member == "M-0003":
            tier, dues_current = "Silver", 0
        first_ts = min(tx.ts for tx in history.by_member[member])
        joined = date.fromisoformat(first_ts[:10]) - timedelta(days=rng.randint(60, 360))
        rows.append((
            member, faker.name(), f"{faker.user_name()}.{member.lower()}@example.com", region,
            tier, joined.isoformat(), dues_current, rng.choice(home_resorts[region]),
        ))
    return rows


def _demo_matches(conn: sqlite3.Connection, expiring: dict[str, int]) -> bool:
    """Check the fixed resorts, profiles and wallet example in the candidate database.
    Check the actual rows before committing the replacement."""
    resorts = conn.execute("SELECT * FROM resorts WHERE region = ? ORDER BY resort_id", ("Hawaii",))
    if [tuple(row) for row in resorts] != list(_DEMO_RESORTS):
        return False
    for resort_id, rate in _DEMO_RATES.items():
        row = conn.execute(
            "SELECT COUNT(*), MIN(rt_per_night), MAX(rt_per_night) FROM availability WHERE resort_id = ?",
            (resort_id,),
        ).fetchone()
        if tuple(row) != (365, rate, rate):
            return False
    profiles = conn.execute(
        "SELECT member_id, tier, dues_current, home_region FROM members WHERE member_id IN (?, ?, ?) ORDER BY member_id",
        _DEMO_MEMBERS,
    ).fetchall()
    if [tuple(row)[1:3] for row in profiles] != [("Member", 1), ("Gold", 1), ("Silver", 0)]:
        return False
    if profiles[0]["home_region"] != "California":
        return False
    nights = conn.execute(
        """
        SELECT SUM(nights) FROM bookings WHERE member_id IN (?, ?) AND status = 'completed'
            AND check_in >= ? AND check_in < ? GROUP BY member_id ORDER BY member_id
        """,
        (*_DEMO_MEMBERS[:2], date(settings.as_of.year, 1, 1).isoformat(), settings.as_of.isoformat()),
    )
    balances = conn.execute(
        "SELECT SUM(amount) FROM token_tx WHERE member_id IN (?, ?) GROUP BY member_id ORDER BY member_id",
        _DEMO_MEMBERS[:2],
    ).fetchall()
    demo_truth = conn.execute(
        "SELECT 1 FROM fraud_truth WHERE case_member_id IN (?, ?, ?) LIMIT 1", _DEMO_MEMBERS,
    ).fetchone()
    return (
        [row[0] for row in nights] == [9, 22]
        and len(balances) == 2 and 1500 <= balances[0][0] <= 4000 and balances[1][0] > 0
        and expiring[_DEMO_MEMBERS[0]] >= 100 and demo_truth is None
    )


def _validate(conn: sqlite3.Connection, tables: Sequence[str], expiring: dict[str, int]) -> dict:
    """Check the inserted rows and assemble the invariant report.
    A failing check raises inside the transaction so the previous dataset survives."""
    net = conn.execute("SELECT SUM(amount) FROM token_tx WHERE type IN ('transfer_out', 'transfer_in')").fetchone()[0]
    bad_transfer = conn.execute(
        """
        SELECT t.tx_id
        FROM token_tx AS t LEFT JOIN token_tx AS other ON t.ref_tx_id = other.tx_id
        WHERE t.type IN ('transfer_out', 'transfer_in') AND (
            other.tx_id IS NULL OR other.ref_tx_id IS NOT t.tx_id OR other.ts <> t.ts
            OR other.member_id IS NOT t.counterparty_id OR other.counterparty_id IS NOT t.member_id
            OR other.amount <> -t.amount OR other.type <> CASE t.type
                WHEN 'transfer_out' THEN 'transfer_in' ELSE 'transfer_out' END
        )
        LIMIT 1
        """
    ).fetchone()
    bad_refund = conn.execute(
        """
        SELECT refund.tx_id
        FROM token_tx AS refund LEFT JOIN token_tx AS original ON refund.ref_tx_id = original.tx_id
        WHERE refund.type = 'refund' AND (
            original.tx_id IS NULL OR original.type NOT IN ('purchase', 'redeem')
            OR refund.amount <> -original.amount OR refund.member_id <> original.member_id
            OR refund.ts < original.ts
        )
        LIMIT 1
        """
    ).fetchone()
    negative = conn.execute(
        """
        SELECT member_id FROM (
            SELECT member_id, SUM(amount) OVER (
                PARTITION BY member_id ORDER BY ts, tx_id ROWS UNBOUNDED PRECEDING
            ) AS balance FROM token_tx
        ) WHERE balance < 0 LIMIT 1
        """
    ).fetchone()
    bad_truth = conn.execute(
        """
        SELECT f.tx_id FROM fraud_truth AS f LEFT JOIN token_tx AS t ON f.tx_id = t.tx_id
        WHERE t.tx_id IS NULL OR f.case_member_id <> t.member_id LIMIT 1
        """
    ).fetchone()
    out_of_history = conn.execute(
        "SELECT tx_id FROM token_tx WHERE ts < ? OR ts >= ? LIMIT 1",
        (_at(_HISTORY_START).isoformat(), _at(settings.as_of).isoformat()),
    ).fetchone()
    checks = {
        "transfer_links_and_net": bad_transfer is None and net == 0,
        "refund_links": bad_refund is None,
        "nonnegative_running_balances": negative is None,
        "fraud_truth_transactions": bad_truth is None,
        "fixed_demo_rows": _demo_matches(conn, expiring),
        "ledger_timestamp_range": out_of_history is None,
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise GenerationInvariantError(f"Invalid synthetic dataset: {', '.join(failed)}")

    cases = {pattern: {"tuned": 0, "holdout": 0} for pattern in _PATTERNS}
    for pattern, held_out, count in conn.execute(
        """
        SELECT pattern, is_holdout, COUNT(DISTINCT case_date)
        FROM fraud_truth GROUP BY pattern, is_holdout
        """
    ):
        cases[pattern]["holdout" if held_out else "tuned"] = count
    return {
        "row_counts": {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables},
        "checks": checks,
        "transfer_net_rt": net,
        "fraud_cases": cases,
    }


def generate(db_path: Path, seed: int = 42) -> dict:
    """Generate GRI's synthetic catalog, inventory, bookings and ledger at db_path.
    Replace the seven owned tables atomically and return their counts and invariant checks."""
    rng = random.Random(seed)
    partners = [(f"P-{index:02d}", name) for index, name in enumerate(_PARTNER_NAMES, 1)]
    partner_ids = [partner_id for partner_id, _ in partners]
    resorts, rates = _catalog(rng, partners)
    availability = _availability(rng, resorts, rates)
    history = _History(rng, resorts)
    member_ids = [f"M-{index:04d}" for index in range(1, 2001)]
    ordinary_members = iter(member_ids[len(_DEMO_MEMBERS):])
    _demo_history(history)
    truth = _fraud_history(history, ordinary_members)
    _lookalikes(history, ordinary_members, partner_ids)
    for member in ordinary_members:
        _regular_history(history, member, resorts, rates, partner_ids)
    members = _members(history, member_ids, resorts, seed)
    expiring = history.expire()

    # Expiry takes effect before other events at the same second. Re-key all links after sorting.
    ordered = sorted(history.transactions, key=lambda tx: (tx.ts, tx.type != "expire", tx.tx_id))
    final_ids = {tx.tx_id: f"T-{index:08d}" for index, tx in enumerate(ordered, 1)}
    transactions = [
        tx._replace(
            tx_id=final_ids[tx.tx_id], ref_tx_id=final_ids[tx.ref_tx_id] if tx.ref_tx_id else None,
        )
        for tx in ordered
    ]
    tables: dict[str, Sequence[tuple]] = {
        "partners": partners,
        "resorts": resorts,
        "members": members,
        "availability": availability,
        "bookings": history.bookings,
        "token_tx": transactions,
        "fraud_truth": [(final_ids[tx_id], *case) for tx_id, *case in truth],
    }
    with closing(connect(db_path)) as conn:
        init_db(conn)
        with conn:
            for table in reversed(tables):
                conn.execute(f"DELETE FROM {table}")
            for table, rows in tables.items():
                placeholders = ", ".join("?" for _ in rows[0])
                conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
            return _validate(conn, tuple(tables), expiring)


def _main() -> None:
    """Parse the database path and seed for the offline command.
    Log the invariant report after the transaction commits."""
    parser = argparse.ArgumentParser(description="Generate and validate the synthetic GRI database.")
    parser.add_argument("--db", type=Path, default=settings.db_path, help="SQLite database path")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic random seed")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    _LOG.info("GRI generation report: %s", generate(args.db, args.seed))


if __name__ == "__main__":
    _main()
