"""Validate Markdown policy documents and load their sections into SQLite.
Rebuild the chunks table and FTS index together whenever the documents change."""
from __future__ import annotations

import argparse
import logging
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from math import isfinite
from pathlib import Path

import yaml

from app.config import settings
from app.db import connect, init_db

logger = logging.getLogger(__name__)
MAX_CHUNK_WORDS = 300
REQUIRED_FIELDS = (
    "doc_id", "title", "version", "effective_from", "effective_to", "authority", "programme", "region",
)
REGIONS = {"all", "Hawaii", "California", "Florida", "Colorado", "Mexico", "Caribbean", "Europe", "Southeast Asia"}


class DocFormatError(ValueError):
    """Identify a malformed policy document or a repeated chunk ID."""


class _FrontMatterLoader(yaml.SafeLoader):
    """Keep YAML dates as text so even an invalid date can be reported by field name."""


_FrontMatterLoader.add_constructor("tag:yaml.org,2002:timestamp", yaml.SafeLoader.construct_scalar)


def slug(text: str) -> str:
    """Make a stable ID fragment from a section heading.
    For example, 'Tiers & Status!' becomes 'tiers-status'."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _iso_date(value: object, path: Path, field: str) -> str:
    """Validate and return an ISO calendar date.
    SQLite can compare the canonical text directly when filtering effective dates."""
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError as exc:
            raise DocFormatError(f"{path}: invalid {field}, expected a calendar date") from exc
    raise DocFormatError(f"{path}: invalid {field}, expected YYYY-MM-DD")


def parse_doc(path: Path) -> tuple[dict, list[tuple[str, str]]]:
    """Read required front matter and return the document's heading and text pairs.
    Report malformed metadata by file and field before any database writes."""
    parts = re.split(r"^---[ \t]*$", path.read_text(encoding="utf-8"), maxsplit=2, flags=re.MULTILINE)
    if len(parts) != 3 or parts[0]:
        raise DocFormatError(f"{path}: invalid YAML front matter delimiters")
    _, front_matter, body = parts
    try:
        metadata = yaml.load(front_matter, Loader=_FrontMatterLoader)
    except yaml.YAMLError as exc:
        raise DocFormatError(f"{path}: invalid YAML front matter") from exc
    if not isinstance(metadata, dict):
        raise DocFormatError(f"{path}: invalid YAML front matter, expected a mapping")
    for field in REQUIRED_FIELDS:
        if field not in metadata:
            raise DocFormatError(f"{path}: missing {field}")

    for field in ("doc_id", "title", "authority", "programme", "region"):
        if not isinstance(metadata[field], str) or not metadata[field].strip():
            raise DocFormatError(f"{path}: invalid {field}, expected non-empty text")
    if metadata["authority"] not in {"policy", "guide", "faq"}:
        raise DocFormatError(f"{path}: invalid authority, expected policy, guide or faq")
    if metadata["region"] not in REGIONS:
        raise DocFormatError(f"{path}: invalid region, expected 'all' or a GRI region")

    version = metadata["version"]
    if isinstance(version, float) and isfinite(version):
        version = str(version)
    if not isinstance(version, str) or not version.strip():
        raise DocFormatError(f"{path}: invalid version, expected non-empty text or a number such as 2.0")
    metadata["version"] = version
    metadata["effective_from"] = _iso_date(metadata["effective_from"], path, "effective_from")
    if metadata["effective_to"] is not None:
        metadata["effective_to"] = _iso_date(metadata["effective_to"], path, "effective_to")
        if metadata["effective_to"] < metadata["effective_from"]:
            raise DocFormatError(f"{path}: invalid effective_to, it precedes effective_from")

    intro, *sections = re.split(r"^## ([^\n]*)$", body, flags=re.MULTILINE)
    if intro.strip():
        logger.warning("%s: ignoring text before the first section heading", path)
    return metadata, [(heading.strip(), text.strip()) for heading, text in zip(sections[::2], sections[1::2])]


def _section_parts(text: str) -> Iterator[str]:
    """Pack paragraphs into chunks of up to 300 words where possible.
    A paragraph over the limit stays whole so splits occur only at paragraph boundaries."""
    if len(text.split()) <= MAX_CHUNK_WORDS:
        yield text
        return

    first, *remaining = re.split(r"(\n(?:[ \t]*\n)+)", text)
    part = [first]
    word_count = len(first.split())
    for separator, paragraph in zip(remaining[::2], remaining[1::2]):
        paragraph_words = len(paragraph.split())
        if word_count + paragraph_words > MAX_CHUNK_WORDS:
            yield "".join(part)
            part = [paragraph]
            word_count = paragraph_words
        else:
            part.extend((separator, paragraph))
            word_count += paragraph_words
    yield "".join(part)


def ingest(conn: sqlite3.Connection, docs_dir: Path) -> int:
    """Replace the policy chunks and their search index in one transaction.
    Parse every file first so a malformed document leaves the existing index usable."""
    if not docs_dir.is_dir():
        raise NotADirectoryError(f"Expected a policy directory: {docs_dir}")

    chunks: dict[str, dict] = {}
    for path in sorted(docs_dir.glob("*.md")):
        metadata, sections = parse_doc(path)
        for heading, section_text in sections:
            base_id = f"{metadata['doc_id']}-{metadata['version']}#{slug(heading)}"
            for part, text in enumerate(_section_parts(section_text), start=1):
                chunk_id = base_id if part == 1 else f"{base_id}-p{part}"
                if chunk_id in chunks:
                    raise DocFormatError(f"{path}: duplicate chunk ID {chunk_id}")
                chunks[chunk_id] = {**metadata, "chunk_id": chunk_id, "section": heading, "text": text}

    if not chunks:  # an empty or wrong folder must not wipe the live index
        raise DocFormatError(f"No policy sections found in {docs_dir}; the existing index was kept")
    # A savepoint also keeps the refresh atomic on autocommit connections.
    conn.execute("SAVEPOINT policy_ingest")
    try:
        conn.execute("DELETE FROM chunks_fts")
        conn.execute("DELETE FROM chunks")
        conn.executemany(
            """INSERT INTO chunks (
                chunk_id, doc_id, title, version, section, effective_from, effective_to,
                authority, programme, region, text
            ) VALUES (
                :chunk_id, :doc_id, :title, :version, :section, :effective_from, :effective_to,
                :authority, :programme, :region, :text
            )""",
            chunks.values(),
        )
        conn.executemany(
            "INSERT INTO chunks_fts (chunk_id, title, section, text) VALUES (:chunk_id, :title, :section, :text)",
            chunks.values(),
        )
        conn.execute("RELEASE policy_ingest")
    except BaseException:
        # SQLite can roll back the whole transaction on some errors.
        if conn.in_transaction:
            conn.execute("ROLLBACK TO policy_ingest")
            conn.execute("RELEASE policy_ingest")
        raise
    return len(chunks)


def main() -> None:
    """Build the policy index from the command line.
    Initialise the schema and allow explicit database and document paths."""
    parser = argparse.ArgumentParser(description="Build the GRI policy search index.")
    parser.add_argument("--db", type=Path, default=settings.db_path)
    parser.add_argument("--docs", type=Path, default=settings.docs_dir)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    with closing(connect(args.db)) as conn:
        init_db(conn)
        count = ingest(conn, args.docs)
    logger.info("Ingested %d policy chunks from %s", count, args.docs)


if __name__ == "__main__":
    main()
