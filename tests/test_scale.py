"""Exercise the scale builder with a small isolated corpus and ledger.
The tests keep the scale and stand-in base databases in tmp_path."""
from contextlib import closing
from pathlib import Path

import pytest

from app.data import scale
from app.db import connect


def test_scale_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that the build preserves the base and writes valid extension rows.
    An odd member count exercises transfer pairs and a trailing single wallet."""
    base = tmp_path / "gri.db"
    sentinel = b"original base database"
    base.write_bytes(sentinel)
    monkeypatch.setattr(scale, "BASE_DB", base)
    docs = tmp_path / "docs_large"
    path = tmp_path / "gri_large.db"

    report = scale.build_scale(path, seed=42, target_mb=None, members=5, resorts_per_region=2,
                               docs_dir=docs, earns_per_month=2)

    assert base.read_bytes() == sentinel
    assert report["rows"]["members"] == 2005
    assert report["rows"]["availability"] == report["rows"]["resorts"] * 365
    assert report["rows"]["chunks"] == report["rows"]["chunks_fts"] == 36 + 16 * 6 * 3
    assert report["documents"] == 10 + 16 * 6
    for source in scale.CORE_DOCS.glob("*.md"):
        assert (docs / source.name).read_bytes() == source.read_bytes()

    with closing(connect(path, readonly=True)) as conn:
        assert report["rows"] == scale.validate(conn)
        assert conn.execute("SELECT MAX(member_id) FROM members").fetchone()[0] == "M-2005"
        assert conn.execute("SELECT name FROM resorts WHERE resort_id = 'R-HI-01'").fetchone()[0] == "GRI Coral Cove"
        assert conn.execute("SELECT COUNT(*) FROM fraud_truth").fetchone()[0] == 157
        assert set(dict(conn.execute(
            "SELECT type, COUNT(*) FROM token_tx WHERE member_id > 'M-2000' GROUP BY type"
        ))) == {"purchase", "earn", "redeem", "refund", "transfer_in", "transfer_out", "expire"}
        assert {row[0] for row in conn.execute(
            "SELECT DISTINCT authority FROM chunks WHERE doc_id LIKE 'r-%'"
        )} == {"guide", "faq"}

    with closing(connect(path)) as conn:
        conn.execute("UPDATE token_tx SET amount = -amount WHERE type = 'transfer_in' AND member_id = 'M-2002'")
        with pytest.raises(ValueError, match="ledger IDs, timestamps and signs"):
            scale.validate(conn)
        conn.rollback()
        conn.execute("UPDATE token_tx SET counterparty_id = 'M-2005' "
                     "WHERE type = 'transfer_in' AND member_id = 'M-2002'")
        with pytest.raises(ValueError, match="reciprocal transfers"):
            scale.validate(conn)
        conn.rollback()
        conn.execute("UPDATE token_tx SET ref_tx_id = 'T-99999999' WHERE type = 'refund' AND member_id = 'M-2001'")
        with pytest.raises(ValueError, match="linked refunds"):
            scale.validate(conn)
        conn.rollback()
        # Use a completed booking so an inconsistent refund does not mask the negative balance.
        conn.execute("""
            UPDATE token_tx SET amount = amount - 1000000
            WHERE tx_id = (
                SELECT t.tx_id FROM token_tx t JOIN bookings b ON t.booking_id = b.booking_id
                WHERE t.member_id = 'M-2001' AND t.type = 'redeem' AND b.status = 'completed'
                LIMIT 1
            )
        """)
        with pytest.raises(ValueError, match="nonnegative running balances"):
            scale.validate(conn)
        conn.rollback()


def test_scale_protects_base_and_existing_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject both aliases of the base and earlier scale outputs before generating.
    This protects the file even when the caller spells the path through a symlink."""
    base = tmp_path / "gri.db"
    base.write_bytes(b"base")
    monkeypatch.setattr(scale, "BASE_DB", base)
    alias = tmp_path / "alias.db"
    alias.symlink_to(base)
    prior = tmp_path / "earlier_scale.db"
    prior.write_bytes(b"previous scale build")

    with pytest.raises(ValueError, match="read-only"):
        scale.build_scale(alias)
    with pytest.raises(FileExistsError):
        scale.build_scale(prior)
    assert base.read_bytes() == b"base"
    assert prior.read_bytes() == b"previous scale build"
