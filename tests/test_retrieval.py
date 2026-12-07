"""Test document ingestion, BM25 search and retrieval metrics.
All test databases live in pytest's temporary directory."""
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from app.db import connect, init_db
from app.retrieval.ingest import DocFormatError, ingest, parse_doc, slug
from app.retrieval.search import recall_and_mrr, search_policies


def _write_doc(
    docs_dir: Path,
    doc_id: str,
    body: str,
    *,
    version: str | float = "1.0",
    effective_from: str = "2026-01-01",
    effective_to: str = "null",
    authority: str = "policy",
) -> Path:
    """Write one small Markdown policy fixture.
    Metadata overrides cover revisions and alternative authorities."""
    path = docs_dir / f"{doc_id}-{version}.md"
    path.write_text(
        f"---\ndoc_id: {doc_id}\ntitle: {doc_id.replace('-', ' ').title()}\nversion: {version!r}\n"
        f"effective_from: {effective_from}\neffective_to: {effective_to}\nauthority: {authority}\n"
        f"programme: GRI\nregion: all\n---\n{body}\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def docs_dir(tmp_path: Path) -> Path:
    """Create dated refund policies and a matched policy-guide pair.
    Include an unrelated policy to exercise search relevance."""
    docs = tmp_path / "docs"
    docs.mkdir()
    _write_doc(docs, "cancellation", "## Standard refund\nThe refund window is 30 days.", effective_to="2026-06-30")
    _write_doc(docs, "cancellation", "## Standard refund\nThe refund window is 14 days.",
               version=2.0, effective_from='"2026-07-01"')
    _write_doc(docs, "tier-policy", "## Tier status\nSilver status requires 8 completed nights.")
    _write_doc(docs, "tier-guide", "## Tier status\nSilver status requires 7 completed nights.", authority="guide")
    _write_doc(docs, "spa", "## Opening hours\nThe spa opens at eight.")
    return docs


@pytest.fixture
def indexed_db(tmp_path: Path, docs_dir: Path) -> Iterator[sqlite3.Connection]:
    """Load the policy fixtures into a scratch database.
    Give ingestion and search tests an initial index to use."""
    with closing(connect(tmp_path / "retrieval.db")) as conn:
        init_db(conn)
        ingest(conn, docs_dir)
        yield conn


@pytest.mark.parametrize("heading, expected", [("Standard refund", "standard-refund"), ("Tiers & Status!", "tiers-status")])
def test_slug(heading: str, expected: str) -> None:
    """Verify stable heading slugs for citations.
    Cover punctuation as well as spaces and case."""
    assert slug(heading) == expected


@pytest.mark.parametrize(("line", "replacement", "field"), [
    ("programme: GRI\n", "", "programme"),
    ("authority: policy", "authority: handbook", "authority"),
    ("effective_from: 2026-01-01", "effective_from: 2026-02-31", "effective_from"),
])
def test_parse_doc_rejects_invalid_metadata(tmp_path: Path, line: str, replacement: str, field: str) -> None:
    """Require helpful errors for malformed policy metadata.
    Each error identifies the document and its invalid or missing field."""
    path = _write_doc(tmp_path, "invalid", "## Test\nTest text.")
    path.write_text(path.read_text(encoding="utf-8").replace(line, replacement), encoding="utf-8")
    with pytest.raises(DocFormatError, match=rf"invalid-1\.0\.md: .*{field}"):
        parse_doc(path)


def test_parse_doc_normalises_metadata_and_ignores_intro(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check quoted and unquoted dates, a numeric version and the section body.
    Warn about introductory text that falls outside any section."""
    path = _write_doc(tmp_path, "refund", "Intro\n\n## Standard refund\nThe refund window is 14 days.",
                      version=2.0, effective_to='"2026-12-31"')
    metadata, sections = parse_doc(path)
    assert metadata["version"] == "2.0"
    assert metadata["effective_from"] == "2026-01-01"
    assert metadata["effective_to"] == "2026-12-31"
    assert sections == [("Standard refund", "The refund window is 14 days.")]
    assert "ignoring text before the first section heading" in caplog.text


def test_ingest_is_idempotent(indexed_db: sqlite3.Connection, docs_dir: Path) -> None:
    """Rebuild the same policy index twice and compare counts.
    Check the standard citation ID and that FTS rows are unique."""
    assert ingest(indexed_db, docs_dir) == ingest(indexed_db, docs_dir) == 5
    assert indexed_db.execute("SELECT chunk_id FROM chunks WHERE chunk_id = ?",
                              ("cancellation-2.0#standard-refund",)).fetchone() is not None
    counts = indexed_db.execute("SELECT COUNT(*), COUNT(DISTINCT chunk_id) FROM chunks_fts").fetchone()
    assert tuple(counts) == (5, 5)


def test_ingest_splits_at_paragraphs(indexed_db: sqlite3.Connection, docs_dir: Path) -> None:
    """Keep short sections whole and suffix the extra paragraphs of a long section.
    Preserve the heading and paragraph spacing for citations."""
    first = "\n\n\n".join(" ".join([word] * 100) for word in ("one", "two"))
    parts = [first, " ".join(["three"] * 180), " ".join(["four"] * 180)]
    _write_doc(docs_dir, "long", "## Long & detailed!\n" + "\n\n".join(parts))
    assert ingest(indexed_db, docs_dir) == 8
    rows = indexed_db.execute("SELECT chunk_id, section, text FROM chunks WHERE doc_id = ? ORDER BY chunk_id", ("long",))
    assert [tuple(row) for row in rows] == [
        (f"long-1.0#long-detailed{suffix}", "Long & detailed!", part)
        for suffix, part in zip(("", "-p2", "-p3"), parts)
    ]


def test_ingest_rejects_duplicate_headings(indexed_db: sqlite3.Connection, docs_dir: Path) -> None:
    """Reject headings that normalise to the same chunk ID.
    Keep the previous index available when document validation fails."""
    _write_doc(docs_dir, "duplicate", "## Standard refund\nOne.\n## Standard Refund!\nTwo.")
    with pytest.raises(DocFormatError, match=r"duplicate-1\.0\.md: duplicate chunk ID duplicate-1\.0#standard-refund"):
        ingest(indexed_db, docs_dir)
    assert indexed_db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 5
    assert indexed_db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 5


def test_ingest_rolls_back_on_insert_error(indexed_db: sqlite3.Connection, docs_dir: Path) -> None:
    """Fail after rebuilding starts on an autocommit connection.
    Roll back the changes to both the chunks table and the FTS index."""
    indexed_db.isolation_level = None
    indexed_db.execute("""CREATE TEMP TRIGGER reject_chunk BEFORE INSERT ON chunks
        WHEN NEW.doc_id = 'tier-guide'
        BEGIN SELECT RAISE(ABORT, 'test insert rejected'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test insert rejected"):
        ingest(indexed_db, docs_dir)
    assert indexed_db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 5
    assert indexed_db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 5


@pytest.mark.parametrize(("as_of", "version", "days"), [
    (date(2026, 3, 1), "1.0", 30),
    (date(2026, 6, 30), "1.0", 30),
    (date(2026, 7, 1), "2.0", 14),
    (date(2026, 12, 1), "2.0", 14),
])
def test_search_uses_effective_version(indexed_db: sqlite3.Connection, as_of: date, version: str, days: int) -> None:
    """Return only the policy in force on the requested date.
    Check that both ends of the effective interval are inclusive."""
    hits = search_policies(indexed_db, "refund", as_of=as_of)
    assert [hit.chunk_id for hit in hits] == [f"cancellation-{version}#standard-refund"]
    assert hits[0].version == version
    assert f"{days} days" in hits[0].text


def test_search_weights_authority_and_respects_k(indexed_db: sqlite3.Connection) -> None:
    """Prefer the policy when a guide has equivalent keyword relevance.
    With k=1, return only the higher-ranked evidence."""
    hits = search_policies(indexed_db, "completed nights", k=2)
    assert [hit.chunk_id for hit in hits] == ["tier-policy-1.0#tier-status", "tier-guide-1.0#tier-status"]
    assert hits[0].score > hits[1].score > 0
    assert search_policies(indexed_db, "completed nights", k=1) == hits[:1]
    assert search_policies(indexed_db, "completed nights", k=0) == []


@pytest.mark.parametrize("query", ["refunds", '"refund" OR (*) NEAR'])
def test_search_stemming_and_literal_terms(indexed_db: sqlite3.Connection, query: str) -> None:
    """Find a singular term from a plural or operator-heavy input.
    User punctuation and operator tokens must be safe for FTS5."""
    hits = search_policies(indexed_db, query)
    assert [hit.chunk_id for hit in hits] == ["cancellation-2.0#standard-refund"]


@pytest.mark.parametrize("query", ["???", "what is it on the"])
def test_search_without_usable_terms(indexed_db: sqlite3.Connection, query: str) -> None:
    """Return an empty result for punctuation or stopwords alone.
    This keeps empty expressions out of FTS5."""
    assert search_policies(indexed_db, query) == []


def test_recall_and_mrr() -> None:
    """Calculate both metrics on known ranks, including a miss.
    The rank-3 result counts only toward MRR when k=2."""
    results = [["a", "b"], ["c", "d"], ["e"], ["f", "g", "h"]]
    gold = [["a", "b"], ["d"], ["missing"], ["h"]]
    assert recall_and_mrr(results, gold, k=2) == pytest.approx({"recall_at_k": 0.5, "mrr": (1 + 0.5 + 1 / 3) / 4})
    assert recall_and_mrr([], []) == {"recall_at_k": 0.0, "mrr": 0.0}
    # Two gold sources, one found: recall counts each source, not just the first hit.
    assert recall_and_mrr([["a", "x"]], [["a", "b"]]) == pytest.approx({"recall_at_k": 0.5, "mrr": 1.0})


def test_repository_docs_smoke(tmp_path: Path) -> None:
    """Index the repository policies when at least 10 documents are present.
    Use a scratch database even when reading the real documents."""
    docs = Path(__file__).resolve().parents[1] / "data" / "docs"
    doc_count = len(list(docs.glob("*.md")))
    if doc_count < 10:
        pytest.skip(f"repository policy documents are incomplete ({doc_count}/10)")
    with closing(connect(tmp_path / "repository_docs.db")) as conn:
        init_db(conn)
        chunk_count = ingest(conn, docs)
        assert chunk_count >= doc_count
        assert conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == chunk_count


def test_ingest_rejects_an_empty_corpus(indexed_db: sqlite3.Connection, tmp_path: Path) -> None:
    """An empty docs folder raises and leaves the live index untouched.
    Otherwise a wrong DOCS_DIR would silently make every policy question abstain."""
    before = indexed_db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    with pytest.raises(DocFormatError):
        ingest(indexed_db, tmp_path)
    assert indexed_db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == before > 0
