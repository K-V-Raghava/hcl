# Tests the synthetic fixture through temporary SQLite databases.
# Each check reads the same generated dataset except the deterministic replacement test.
from __future__ import annotations

import hashlib
import sqlite3
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.config import settings
from app.data.generate import generate
from app.db import connect

_REGIONS = {"Hawaii", "California", "Florida", "Colorado", "Mexico", "Caribbean", "Europe", "Southeast Asia"}
_PATTERNS = {
    "VELOCITY_BURST", "NEW_DEVICE_FAST_BURN", "DORMANT_REACTIVATION",
    "PURCHASE_REFUND_CYCLE", "TRANSFER_RING",
}


@pytest.fixture(scope="module")
def generated_db(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict]:
    """Generate the default seed once in a temporary directory.
    Share the database path and report across the module's tests."""
    path = tmp_path_factory.mktemp("gri_data") / "gri.db"
    return path, generate(path)


@pytest.fixture(scope="module")
def conn(generated_db: tuple[Path, dict]) -> Iterator[sqlite3.Connection]:
    """Open the fixture database read-only for assertions.
    Closing the connection also releases the temporary database handle."""
    with closing(connect(generated_db[0], readonly=True)) as connection:
        yield connection


def _expiring_rt(conn: sqlite3.Connection, member: str) -> int:
    """Replay a wallet's credits and debits using FIFO.
    Sum remainder from lots expiring in the next 30 days at the snapshot."""
    lots: deque[tuple[datetime, int]] = deque()
    for ts, amount in conn.execute(
        "SELECT ts, amount FROM token_tx WHERE member_id = ? AND ts < ? ORDER BY ts, tx_id",
        (member, settings.as_of.isoformat()),
    ):
        if amount > 0:
            lots.append((datetime.fromisoformat(ts), amount))
            continue
        remaining_debit = -amount
        while remaining_debit:
            earned, credit = lots.popleft()
            used = min(credit, remaining_debit)
            remaining_debit -= used
            if used < credit:
                lots.appendleft((earned, credit - used))
    start = settings.as_of
    stop = start + timedelta(days=30)
    return sum(amount for ts, amount in lots if start <= ts.date() + timedelta(days=365) < stop)


def test_fixed_resorts(conn: sqlite3.Connection) -> None:
    """Check the Hawaii names, islands and token eligibility.
    The three rates must match across all nights in the availability window."""
    rows = conn.execute(
        """
        SELECT r.resort_id, r.name, r.city, r.accepts_tokens, MIN(a.rt_per_night), MAX(a.rt_per_night)
        FROM resorts AS r JOIN availability AS a ON r.resort_id = a.resort_id
        WHERE r.region = ? GROUP BY r.resort_id ORDER BY r.resort_id
        """,
        ("Hawaii",),
    )
    assert [tuple(row) for row in rows] == [
        ("R-HI-01", "GRI Coral Cove", "Maui", 1, 120, 120),
        ("R-HI-02", "GRI Palm Bay", "Oahu", 0, 0, 0),
        ("R-HI-03", "GRI Lava Ridge", "Big Island", 1, 95, 95),
    ]


def test_demo_members(conn: sqlite3.Connection) -> None:
    """Check the three member profiles and the qualifying 2026 stays.
    The concierge example also needs a meaningful balance and near-term expiry."""
    demo = ("M-0001", "M-0002", "M-0003")
    profiles = conn.execute(
        "SELECT tier, dues_current, home_region FROM members WHERE member_id IN (?, ?, ?) ORDER BY member_id",
        demo,
    ).fetchall()
    assert [tuple(row)[:2] for row in profiles] == [("Member", 1), ("Gold", 1), ("Silver", 0)]
    assert profiles[0]["home_region"] == "California"
    nights = conn.execute(
        """
        SELECT SUM(nights) FROM bookings
        WHERE member_id IN (?, ?) AND status = 'completed' AND check_in >= ? AND check_in < ?
        GROUP BY member_id ORDER BY member_id
        """,
        (*demo[:2], "2026-01-01", "2027-01-01"),
    )
    assert [row[0] for row in nights] == [9, 22]
    balance = conn.execute("SELECT SUM(amount) FROM token_tx WHERE member_id = ?", (demo[0],)).fetchone()[0]
    assert 1500 <= balance <= 4000
    assert _expiring_rt(conn, demo[0]) >= 100
    assert conn.execute("SELECT 1 FROM fraud_truth WHERE case_member_id IN (?, ?, ?)", demo).fetchone() is None


def test_running_balances_and_ledger_dates(conn: sqlite3.Connection) -> None:
    """Replay the ledger in timestamp and ID order.
    Every event must be inside the history window and all member balances stay nonnegative."""
    balances: dict[str, int] = defaultdict(int)
    for member, ts, amount in conn.execute("SELECT member_id, ts, amount FROM token_tx ORDER BY ts, tx_id"):
        assert "2023-12-01T00:00:00" <= ts < "2026-12-01T00:00:00"
        balances[member] += amount
        assert balances[member] >= 0, (member, ts)
    assert len(balances) == 2000
    assert balances["M-0001"] > 0 and balances["M-0002"] > 0


def test_transfer_and_refund_links(conn: sqlite3.Connection) -> None:
    """Check transfer reciprocity and full refund reversals.
    A reference must resolve to the expected counterparty, original type or signed amount."""
    legs = {
        row["tx_id"]: row for row in conn.execute(
            "SELECT * FROM token_tx WHERE type IN ('transfer_out', 'transfer_in')"
        )
    }
    assert legs and sum(leg["amount"] for leg in legs.values()) == 0
    for leg in legs.values():
        other = legs[leg["ref_tx_id"]]
        assert other["ref_tx_id"] == leg["tx_id"]
        assert other["ts"] == leg["ts"]
        assert other["member_id"] == leg["counterparty_id"]
        assert other["counterparty_id"] == leg["member_id"]
        assert (leg["amount"] < 0) == (leg["type"] == "transfer_out")
        assert other["type"] != leg["type"]
        assert other["amount"] == -leg["amount"]

    refunds = conn.execute(
        """
        SELECT r.member_id, r.amount, r.ts, o.member_id, o.amount, o.ts, o.type
        FROM token_tx AS r LEFT JOIN token_tx AS o ON r.ref_tx_id = o.tx_id
        WHERE r.type = 'refund'
        """
    ).fetchall()
    assert {row[6] for row in refunds} == {"purchase", "redeem"}
    for member, amount, when, original_member, original_amount, original_when, original_type in refunds:
        assert member == original_member and when >= original_when
        assert amount == -original_amount
        assert (amount < 0) == (original_type == "purchase")


def test_truth_has_each_pattern_and_valid_transactions(conn: sqlite3.Connection) -> None:
    """Check coverage of tuned and held-out cases for all five patterns.
    Each truth row labels an existing transaction by the member who made it."""
    rows = conn.execute(
        """
        SELECT f.pattern, f.is_holdout, f.case_date, f.case_member_id, t.member_id, t.type
        FROM fraud_truth AS f LEFT JOIN token_tx AS t ON f.tx_id = t.tx_id
        """
    )
    cases: dict[tuple[str, int], set[str]] = defaultdict(set)
    for pattern, is_holdout, case_date, case_member, tx_member, tx_type in rows:
        assert case_member == tx_member
        assert "2026-09-01" <= case_date <= "2026-11-30"
        if pattern == "TRANSFER_RING":
            assert tx_type == "transfer_out"
        cases[pattern, is_holdout].add(case_date)
    assert set(cases) == {(pattern, holdout) for pattern in _PATTERNS for holdout in (0, 1)}
    for pattern in _PATTERNS:
        assert len(cases[pattern, 0]) == 6
        assert len(cases[pattern, 1]) == 2


def test_availability_window_and_thanksgiving(conn: sqlite3.Connection) -> None:
    """Check one full availability year for every resort.
    The Hawaii demo requires an available token option, a sold-out night and a cash-only option."""
    rows = conn.execute(
        "SELECT COUNT(*), MIN(stay_date), MAX(stay_date) FROM availability GROUP BY resort_id"
    ).fetchall()
    assert len(rows) == 40
    assert {tuple(row) for row in rows} == {(365, "2026-12-01", "2027-11-30")}
    units = {
        (resort, day): count for resort, day, count in conn.execute(
            """
            SELECT a.resort_id, a.stay_date, a.available_units
            FROM availability AS a JOIN resorts AS r ON r.resort_id = a.resort_id
            WHERE r.region = ? AND a.stay_date >= ? AND a.stay_date < ?
            """,
            ("Hawaii", "2027-11-24", "2027-11-28"),
        )
    }
    assert len(units) == 12
    for day in range(24, 28):
        assert 1 <= units["R-HI-01", f"2027-11-{day}"] <= 3
        assert units["R-HI-02", f"2027-11-{day}"] > 0
    assert units["R-HI-03", "2027-11-26"] == 0


def test_dataset_sizes_and_regions(conn: sqlite3.Connection, generated_db: tuple[Path, dict]) -> None:
    """Check seed dataset sizes, region names and reported ledger invariants.
    Both profiles and resorts must use the frozen region vocabulary."""
    report = generated_db[1]
    counts = report["row_counts"]
    assert counts["partners"] == 12 and counts["resorts"] == 40 and counts["members"] == 2000
    assert counts["availability"] == 40 * 365 and 35_000 <= counts["token_tx"] <= 65_000
    assert counts["bookings"] > 0 and counts["fraud_truth"] > 0
    assert all(report["checks"].values()) and report["transfer_net_rt"] == 0
    assert {row[0] for row in conn.execute("SELECT DISTINCT region FROM resorts")} == _REGIONS
    assert {row[0] for row in conn.execute("SELECT DISTINCT home_region FROM members")} == _REGIONS


def test_bookings_and_stay_earns(conn: sqlite3.Connection) -> None:
    """Check the bookings have the expected status/date and linked ledger events.
    A completed stay should yield exactly its nights times 10 RT at checkout."""
    bookings = {row["booking_id"]: row for row in conn.execute("SELECT * FROM bookings")}
    assert {row["status"] for row in bookings.values()} == {"booked", "completed", "cancelled"}
    completed = set()
    for booking_id, amount, ts in conn.execute(
        "SELECT booking_id, amount, ts FROM token_tx WHERE type = 'earn' AND booking_id IS NOT NULL"
    ):
        booking = bookings[booking_id]
        check_in = date.fromisoformat(booking["check_in"])
        assert booking["status"] == "completed" and booking_id not in completed
        assert check_in < settings.as_of and amount == 10 * booking["nights"]
        assert datetime.fromisoformat(ts).date() == check_in + timedelta(days=booking["nights"])
        completed.add(booking_id)
    assert completed == {key for key, row in bookings.items() if row["status"] == "completed"}
    for booking in bookings.values():
        if booking["status"] == "booked":
            check_in = date.fromisoformat(booking["check_in"])
            assert settings.as_of <= check_in
            assert check_in + timedelta(days=booking["nights"]) <= settings.as_of + timedelta(days=365)
    token_resorts = {
        row[0] for row in conn.execute("SELECT resort_id FROM resorts WHERE accepts_tokens = 1")
    }
    for resort, booking_id, member in conn.execute(
        "SELECT resort_id, booking_id, member_id FROM token_tx WHERE type = 'redeem'"
    ):
        assert resort in token_resorts and resort == bookings[booking_id]["resort_id"]
        assert member == bookings[booking_id]["member_id"]


def _ledger_checksum(conn: sqlite3.Connection) -> str:
    """Hash every value in the ledger in stable transaction ID order.
    Comparing digests avoids retaining two copies of the transaction rows."""
    digest = hashlib.sha256()
    for row in conn.execute("SELECT * FROM token_tx ORDER BY tx_id"):
        digest.update(repr(tuple(row)).encode("utf-8"))
    return digest.hexdigest()


def test_deterministic_replacement_preserves_documents(conn: sqlite3.Connection, tmp_path: Path) -> None:
    """Regenerate the same seed over a populated database.
    The ledger should return to its original checksum and ingestion rows should survive."""
    path = tmp_path / "regenerated.db"
    with closing(connect(path)) as copy:
        conn.backup(copy)
        with copy:
            copy.execute(
                """
                INSERT INTO chunks (
                    chunk_id, doc_id, title, version, section, effective_from, authority, programme, region, text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("test-1.0#example", "test", "Example", "1.0", "Example", "2026-01-01", "guide", "GRI", "all", "Fixture"),
            )
            copy.execute("INSERT INTO chunks_fts VALUES (?, ?, ?, ?)", ("test-1.0#example", "Example", "Example", "Fixture"))
            copy.execute("UPDATE token_tx SET channel = ? WHERE tx_id = ?", ("call_center", "T-00000001"))
        expected = _ledger_checksum(conn)
        assert _ledger_checksum(copy) != expected

    generate(path, seed=42)

    with closing(connect(path, readonly=True)) as regenerated:
        assert _ledger_checksum(regenerated) == expected
        assert regenerated.execute("SELECT chunk_id FROM chunks").fetchone()[0] == "test-1.0#example"
        assert regenerated.execute(
            "SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH ?", ("Fixture",)
        ).fetchone()[0] == "test-1.0#example"
