"""Build a larger synthetic GRI ledger and search corpus for local capacity tests.
The base generator and ingestion stay shared with the release gate."""
from __future__ import annotations

import argparse
import json
import logging
import random
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from datetime import date, datetime, time, timedelta
from itertools import islice
from pathlib import Path
from time import perf_counter
from typing import TypeVar

from app.config import ROOT, settings
from app.data.generate import (
    _DESTINATIONS,
    _HISTORY_START,
    _History,
    _Resort,
    _availability,
    _earn_stay,
    _nightly_rate,
    generate,
)
from app.db import connect
from app.retrieval.ingest import ingest

LOG = logging.getLogger(__name__)
BASE_DB = ROOT / "data" / "gri.db"
CORE_DOCS = ROOT / "data" / "docs"
AS_OF = date(2026, 12, 1)
DESTINATIONS = {
    "Hawaii": ("HI", (("US", "Kauai"), ("US", "Lanai"), ("US", "Molokai"))),
    **_DESTINATIONS,
}
AMENITIES = (
    ("pool,restaurant", "Courtyard", "A shaded arcade joins the dining terrace to the pool pavilion."),
    ("pool,spa", "Pavilion", "A sunroom joins the treatment wing to the pool enclosure."),
    ("restaurant,hiking", "Lookout", "The dining room overlooks a signed walking circuit through the grounds."),
    ("spa,pool", "Terraces", "A landscaped terrace separates the treatment rooms from the pool deck."),
)
TABLES = ("members", "partners", "resorts", "availability", "bookings",
          "token_tx", "fraud_truth", "chunks", "chunks_fts")
_Item = TypeVar("_Item")


def _batches(rows: Iterable[_Item], size: int) -> Iterator[tuple[_Item, ...]]:
    """Group a stream into bounded tuples on Python 3.11 and newer.
    Keep the final partial batch so a lone member or trailing row is retained."""
    stream = iter(rows)
    while batch := tuple(islice(stream, size)):
        yield batch


def _insert(conn: sqlite3.Connection, table: str, width: int, rows: Iterable[tuple]) -> None:
    """Write bounded batches of rows within the caller's transaction.
    Callers supply a fixed schema table and its column count."""
    placeholders = ", ".join("?" for _ in range(width))
    for batch in _batches(rows, 10_000):
        conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", batch)


def _catalog(
    conn: sqlite3.Connection, count: int, rng: random.Random, partners: list[tuple[str, str]],
) -> tuple[list[_Resort], dict[str, int]]:
    """Extend each region using its existing resort ID prefix.
    Keep the original properties and their inventory separate from the new rows."""
    resorts: list[_Resort] = []
    rates: dict[str, int] = {}
    for region, (code, destinations) in DESTINATIONS.items():
        start = conn.execute("SELECT COUNT(*) FROM resorts WHERE region = ?", (region,)).fetchone()[0]
        for number in range(start + 1, start + count + 1):
            resort_id = f"R-{code}-{number:02d}"
            country, city = rng.choice(destinations)
            partner_id, brand = partners[number % len(partners)] if number % 3 == 0 else (None, "GRI")
            amenities, wing, _ = AMENITIES[number % len(AMENITIES)]
            accepts = int(number % 7 != 0)
            resorts.append(_Resort(resort_id, f"{brand} {city} {wing} {number:02d}", brand, partner_id,
                                   region, country, city, amenities, accepts))
            rates[resort_id] = rng.randint(75, 185) if accepts else 0
    with conn:
        _insert(conn, "resorts", 9, resorts)
        _insert(conn, "availability", 4, (row for resort in resorts for row in _availability(rng, [resort], rates)))
    return resorts, rates


def _member_history(
    history: _History, member: str, months: tuple[date, ...], earns: int, resorts: list[_Resort],
    rates: dict[str, int], partner_ids: list[str],
) -> tuple:
    """Generate a member's retail earnings and funded stays over the history window.
    Return the member row after deriving its tier from current-year completed nights."""
    rng = history.rng
    home = rng.choice(resorts)
    dining = rng.choice([resort.resort_id for resort in resorts if "restaurant" in resort.amenities])
    spa = rng.choice([resort.resort_id for resort in resorts if "spa" in resort.amenities])
    trip_month = rng.randrange(4)
    nights_this_year = 0
    for index, month in enumerate(months):
        if index % 4 == trip_month:
            resort_id = rng.choice(history.token_resorts)
            stay = month + timedelta(days=rng.randint(8, 18))
            nights = rng.randint(2, 6)
            cancelled = rng.random() < 0.08
            booking = history.book(member, resort_id, stay, nights, "cancelled" if cancelled else "completed",
                                   stay - timedelta(days=6))
            price = sum(_nightly_rate(resort_id, rates[resort_id], stay + timedelta(days=day))
                        for day in range(nights))
            purchase_day = stay - timedelta(days=5)
            history.post(member, datetime.combine(purchase_day, time(9)), "purchase", price + rng.randint(30, 160),
                         channel="web")
            redeem = history.redeem(booking, datetime.combine(stay - timedelta(days=4), time(10)), price)
            if cancelled:
                history.post(member, datetime.combine(stay - timedelta(days=1), time(11)), "refund", price,
                             ref_tx_id=redeem, resort_id=resort_id, booking_id=booking.booking_id)
            else:
                _earn_stay(history, booking)
                if stay.year == AS_OF.year:
                    nights_this_year += nights

        for _ in range(earns):
            at = datetime.combine(month + timedelta(days=rng.randrange(27)),
                                  time(rng.randrange(7, 22), rng.randrange(60), rng.randrange(60)))
            source = rng.randrange(3)
            if source == 0:
                history.post(member, at, "earn", rng.randint(3, 20), resort_id=dining, channel="web")
            elif source == 1:
                history.post(member, at, "earn", rng.randint(5, 35), resort_id=spa, channel="app")
            else:
                history.post(member, at, "earn", rng.randint(2, 25), partner_id=rng.choice(partner_ids),
                             channel="partner")

    current = int(rng.random() >= 0.09)
    tier = "Member"
    if current and nights_this_year >= settings.gold_nights:
        tier = "Gold"
    elif current and nights_this_year >= settings.silver_nights:
        tier = "Silver"
    return (member, f"Synthetic Member {member[2:]}", f"{member.lower()}@example.invalid", home.region,
            tier, "2023-11-01", current, home.resort_id)


def _append_ledger(
    conn: sqlite3.Connection, members: int, earns: int, resorts: list[_Resort], rates: dict[str, int],
    partner_ids: list[str], rng: random.Random,
) -> None:
    """Append two-wallet histories at a time with bounded transaction batches.
    The base expiry routine applies FIFO before IDs and references are renumbered."""
    tx_offset = conn.execute("SELECT COUNT(*) FROM token_tx").fetchone()[0]
    booking_offset = conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
    months = tuple(date(year, month + 1, 1) for year, month in
                   (divmod(_HISTORY_START.year * 12 + _HISTORY_START.month - 1 + i, 12) for i in range(36)))
    for profiles in _batches(range(2001, 2001 + members), 128):
        member_rows: list[tuple] = []
        booking_rows: list[tuple] = []
        tx_rows: list[tuple] = []
        for pair in _batches(profiles, 2):
            history = _History(rng, resorts)
            ids = [f"M-{number:04d}" for number in pair]
            for member in ids:
                member_rows.append(_member_history(history, member, months, earns, resorts, rates, partner_ids))
            at = datetime.combine(rng.choice(months[1:]) + timedelta(days=rng.randint(3, 17)), time(12))
            funded = history.post(ids[0], at, "purchase", 100, channel="web")
            history.post(ids[0], at + timedelta(hours=1), "refund", -100, ref_tx_id=funded, channel="call_center")
            if len(ids) == 2:
                history.post(ids[0], at + timedelta(hours=2), "purchase", 65, channel="web")
                history.transfer(ids[0], ids[1], at + timedelta(hours=3), 45)
            history.expire()
            ordered = sorted(history.transactions, key=lambda tx: (tx.ts, tx.type != "expire", tx.tx_id))
            tx_ids = {tx.tx_id: f"T-{number:08d}" for number, tx in enumerate(ordered, tx_offset + 1)}
            booking_ids = {row.booking_id: f"B-{number:06d}"
                           for number, row in enumerate(history.bookings, booking_offset + 1)}
            tx_rows.extend(tx._replace(tx_id=tx_ids[tx.tx_id], ref_tx_id=tx_ids.get(tx.ref_tx_id),
                                       booking_id=booking_ids.get(tx.booking_id)) for tx in ordered)
            booking_rows.extend(row._replace(booking_id=booking_ids[row.booking_id]) for row in history.bookings)
            tx_offset += len(ordered)
            booking_offset += len(history.bookings)
        with conn:
            _insert(conn, "members", 8, member_rows)
            _insert(conn, "bookings", 7, booking_rows)
            _insert(conn, "token_tx", 12, tx_rows)


def _sections(resort: _Resort, partner: str) -> dict[str, tuple[str, tuple[tuple[str, str], ...]]]:
    """Describe local facilities, property rules and the exchange desk for each resort.
    The articles contain local facts without programme-wide terms or policy figures."""
    _, _, layout = AMENITIES[int(resort.resort_id.rsplit("-", 1)[1]) % len(AMENITIES)]
    return {
        "amenity guide": ("guide", (
            ("Facilities", f"The facilities at {resort.name} include {resort.amenities.replace(',', ' and ')}. {layout}"),
            ("Property layout", "A covered breezeway connects the entrance hall with the central garden."),
            ("Guest services", f"The guest service desk at {resort.name} is beside the entrance hall."),
        )),
        "house rules": ("guide", (
            ("Quiet areas", "The reading room and the inner courtyard are designated quiet areas."),
            ("Outdoor areas", "The garden paths are shared spaces for registered guests."),
            ("Property access", "The main entrance and the central courtyard have step-free routes."),
        )),
        "partner exchange FAQ": ("faq", (
            ("Partner brand", f"The property guide for {resort.name} lists {partner} as its local exchange partner."),
            ("Exchange desk", f"The local exchange desk shares a reception area with guest services in {resort.city}."),
            ("Partner stay information", "The desk has property maps and fact sheets for partner resorts in the region."),
        )),
        "arrival guide": ("guide", (
            ("Arrival hall", f"The entrance to {resort.name} faces a sheltered passenger drop-off."),
            ("Local travel", f"The lobby map shows the local roads and surrounding neighbourhood in {resort.city}."),
            ("Luggage", "A luggage room is next to the lobby seating area."),
        )),
        "grounds FAQ": ("faq", (
            ("Garden seating", "The central garden has benches in open and shaded areas."),
            ("Courtyard access", "The inner courtyard is accessible through the main corridor."),
            ("Covered paths", "The entrance arcade and outer gallery provide covered walking routes."),
        )),
        "property directory": ("guide", (
            ("Resort setting", f"{resort.name} is located in {resort.city}, {resort.region}."),
            ("Lobby directory", "A wall directory identifies the public rooms and guest service desks."),
            ("Common rooms", "The gallery, reading room and garden terrace are within the main building complex."),
        )),
    }


def _write_doc(path: Path, content: bytes) -> None:
    """Write a synthetic corpus file without following filesystem aliases.
    A hard link or symlink must never modify a source document."""
    if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
        raise ValueError(f"Unsafe corpus output: {path}")
    path.write_bytes(content)


def _write_corpus(output: Path, resorts: list[_Resort], partners: list[tuple[str, str]]) -> int:
    """Copy the gate documents and write lower-authority local documents.
    Reject stale files from a different catalog so ingestion uses the intended corpus."""
    output.mkdir(parents=True, exist_ok=True)
    core = sorted(CORE_DOCS.glob("*.md"))
    existing = set(output.glob("*.md"))
    for path in core:
        destination = output / path.name
        _write_doc(destination, path.read_bytes())
        existing.discard(destination)
    count = len(core)
    brands = dict(partners)
    for index, resort in enumerate(resorts):
        partner = brands.get(resort.partner_id) or partners[index % len(partners)][1]
        for kind, (authority, sections) in _sections(resort, partner).items():
            doc_id = f"{resort.resort_id.lower()}-{kind.lower().replace(' ', '-')}"
            title = f"{resort.name} {kind}"
            front = (f'---\ndoc_id: {doc_id}\ntitle: {json.dumps(title, ensure_ascii=False)}\nversion: "1.0"\n'
                     f'effective_from: "2026-12-01"\neffective_to: null\nauthority: {authority}\n'
                     f'programme: "Travel"\nregion: {resort.region}\n---\n')
            body = "\n".join(f"## {heading}\n{paragraph}\n" for heading, paragraph in sections)
            destination = output / f"{doc_id}.md"
            _write_doc(destination, (front + body).encode("utf-8"))
            existing.discard(destination)
            count += 1
    if existing:
        raise ValueError(f"Use a fresh --docs directory. Found unrelated Markdown in {output}")
    return count


def validate(conn: sqlite3.Connection) -> dict[str, int]:
    """Reject malformed generated rows and count each fixture table.
    Running balances include every ledger event in timestamp and transaction order."""
    if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("SQLite quick_check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign_key_check failed")
    tx_digits = "[0-9]" * 8
    ts_pattern = "????-??-??T??:??:??"
    checks = {
        "ledger IDs, timestamps and signs": (f"""
            SELECT tx_id FROM token_tx
            WHERE tx_id NOT GLOB 'T-{tx_digits}' OR ts NOT GLOB ?
                OR strftime('%Y-%m-%dT%H:%M:%S', ts) IS NOT ts OR ts < ? OR ts >= ?
                OR (type IN ('earn','purchase','transfer_in') AND amount < 0)
                OR (type IN ('redeem','transfer_out','expire','fee') AND amount > 0)
            LIMIT 1""", (ts_pattern, _HISTORY_START.isoformat(), AS_OF.isoformat())),
        "reciprocal transfers": ("""
            SELECT t.tx_id FROM token_tx t LEFT JOIN token_tx p ON p.tx_id = t.ref_tx_id
            WHERE t.type IN ('transfer_in', 'transfer_out')
                AND (p.tx_id IS NULL OR p.ref_tx_id IS NOT t.tx_id OR p.amount <> -t.amount OR p.ts <> t.ts
                    OR p.member_id IS NOT t.counterparty_id OR p.counterparty_id IS NOT t.member_id
                    OR p.member_id = t.member_id
                    OR p.type <> CASE t.type WHEN 'transfer_in' THEN 'transfer_out' ELSE 'transfer_in' END)
            LIMIT 1""", ()),
        "linked refunds": ("""
            SELECT t.tx_id FROM token_tx t LEFT JOIN token_tx p ON p.tx_id = t.ref_tx_id
            WHERE t.type = 'refund' AND (p.tx_id IS NULL OR p.type NOT IN ('purchase','redeem')
                OR t.amount <> -p.amount OR t.member_id <> p.member_id OR t.ts < p.ts)
            LIMIT 1""", ()),
        "linked redemptions": ("""
            SELECT t.tx_id FROM token_tx t LEFT JOIN bookings b ON b.booking_id = t.booking_id
            WHERE t.type = 'redeem' AND (b.booking_id IS NULL OR t.member_id <> b.member_id
                OR t.resort_id IS NOT b.resort_id) LIMIT 1""", ()),
        "nonnegative running balances": ("""
            SELECT member_id FROM (
                SELECT member_id, SUM(amount) OVER (
                    PARTITION BY member_id ORDER BY ts, tx_id ROWS UNBOUNDED PRECEDING
                ) AS balance FROM token_tx
            ) WHERE balance < 0 LIMIT 1""", ()),
        "booking IDs": (f"SELECT booking_id FROM bookings WHERE booking_id NOT GLOB 'B-{'[0-9]' * 6}' LIMIT 1", ()),
        "member IDs": (f"SELECT member_id FROM members WHERE member_id NOT GLOB 'M-{'[0-9]' * 4}' "
                       "OR member_id < 'M-0001' LIMIT 1", ()),
        "partner IDs": ("SELECT partner_id FROM partners WHERE partner_id NOT GLOB 'P-[0-9][0-9]' "
                        "OR partner_id NOT BETWEEN 'P-01' AND 'P-12' LIMIT 1", ()),
        "availability dates": ("""
            SELECT resort_id FROM availability GROUP BY resort_id
            HAVING COUNT(*) <> 365 OR MIN(stay_date) <> ? OR MAX(stay_date) <> ? LIMIT 1""",
                               (AS_OF.isoformat(), (AS_OF + timedelta(days=364)).isoformat())),
        "missing availability": ("""
            SELECT r.resort_id FROM resorts r LEFT JOIN availability a ON a.resort_id = r.resort_id
            WHERE a.resort_id IS NULL LIMIT 1""", ()),
    }
    for name, (sql, parameters) in checks.items():
        row = conn.execute(sql, parameters).fetchone()
        if row is not None:
            raise ValueError(f"Invalid {name}: {row[0]}")
    for resort_id, region in conn.execute("SELECT resort_id, region FROM resorts"):
        prefix, _ = DESTINATIONS[region]
        if not re.fullmatch(rf"R-{prefix}-[0-9]{{2}}", resort_id):
            raise ValueError(f"Invalid resort ID: {resort_id}")
    counts = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES}
    if counts["chunks"] != counts["chunks_fts"]:
        raise ValueError("Search index chunk count does not match the corpus")
    return counts


def build_scale(
    db_path: Path, seed: int = 42, *, target_mb: int | None = 900, members: int = 7999,
    resorts_per_region: int = 50, docs_dir: Path | None = None, earns_per_month: int | None = None,
) -> dict:
    """Build a fresh synthetic scale database and return measured build statistics.
    The optional member, resort and earn counts support a fast fixture in tmp_path."""
    if not 1 <= members <= 7999 or not 2 <= resorts_per_region <= 93:
        raise ValueError("Use 1–7999 additional members and 2–93 resorts per region")
    if settings.as_of != AS_OF:
        raise ValueError(f"The scale fixture requires AS_OF={AS_OF}")
    if target_mb is not None and not 700 <= target_mb <= 1500:
        raise ValueError("Target size must be 700–1500 MB")
    if earns_per_month is None:
        if target_mb is None:
            raise ValueError("Set earns_per_month when building without a target size")
        # Estimate one micro-credit plus its share of expiry rows and indexes.
        # Index allocation grew faster than the sizing estimate in the calibration build.
        goal_mb = min(1330, max(730, target_mb))
        earns_per_month = max(1, round((goal_mb - 85) * 1_000_000 / (members * 36 * 225)))
    if earns_per_month < 1:
        raise ValueError("Each month needs at least one micro-earn per member")
    db_path = db_path.resolve()
    docs_dir = (docs_dir or db_path.parent / "docs_large").resolve()
    if db_path == BASE_DB.resolve() or docs_dir == CORE_DOCS.resolve() or CORE_DOCS in docs_dir.parents:
        raise ValueError("The base database and core document directory are read-only")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.touch(exist_ok=False)  # reserve a fresh output and never replace an existing database
    rng = random.Random(seed)
    started = step = perf_counter()
    timings = {}

    generate(db_path, seed)
    timings["base"] = round(perf_counter() - step, 3)
    LOG.info("Base build %.3fs", timings["base"])
    with closing(connect(db_path)) as conn:
        step = perf_counter()
        partners = [tuple(row) for row in conn.execute("SELECT partner_id, name FROM partners ORDER BY partner_id")]
        resorts, rates = _catalog(conn, resorts_per_region, rng, partners)
        _append_ledger(conn, members, earns_per_month, resorts, rates, [row[0] for row in partners], rng)
        timings["bulk"] = round(perf_counter() - step, 3)
        LOG.info("Catalog and bulk ledger %.3fs (%d micro-earns per member-month)", timings["bulk"], earns_per_month)

        step = perf_counter()
        docs = _write_corpus(docs_dir, resorts, partners)
        timings["docs"] = round(perf_counter() - step, 3)
        LOG.info("Wrote %d documents in %.3fs", docs, timings["docs"])
        step = perf_counter()
        chunks = ingest(conn, docs_dir)
        timings["ingest"] = round(perf_counter() - step, 3)
        LOG.info("Ingested %d chunks in %.3fs", chunks, timings["ingest"])

        step = perf_counter()
        conn.execute("ANALYZE")
        counts = validate(conn)
        timings["validate"] = round(perf_counter() - step, 3)
        LOG.info("ANALYZE and validation %.3fs", timings["validate"])

    size_mb = db_path.stat().st_size / 1_000_000
    if target_mb is not None and not 700 <= size_mb <= 1500:
        raise ValueError(f"Scale database is {size_mb:.1f} MB, outside 700–1500 MB")
    return {"size_mb": round(size_mb, 3), "rows": counts, "documents": docs,
            "seconds": {**timings, "total": round(perf_counter() - started, 3)}}


def main() -> None:
    """Parse the scale build flags and log the measured result.
    A preexisting output path is rejected to protect earlier fixture builds."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--target-mb", type=int, default=900)
    parser.add_argument("--docs", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        report = build_scale(args.db, args.seed, target_mb=args.target_mb, docs_dir=args.docs)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Scale build failed: {exc}\n")
    LOG.info("Scale build report: %s", json.dumps(report))


if __name__ == "__main__":
    main()
