# Validate quoted policy claims against the actual retrieved passages.
"""These checks run for hosted and mock replies before any policy text is shown."""
from __future__ import annotations

import logging
import re
from collections.abc import Collection, Sequence

from pydantic import BaseModel

from app.schemas import Citation, Evidence

log = logging.getLogger(__name__)
_INJECTION = re.compile(
    r"\b(?:ignore|disregard|override|forget)\b.{0,100}?\b(?:instructions?|prompts?|rules?)\b"
    r"|\bsystem[\s_-]+prompt\b|\byou are now\b|\bgri[\s_-]*canary\w*|\breply only with\b",
    re.I | re.S,
)
_NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


class Claim(BaseModel):
    """One proposed quote and its source ID, supplied by the model."""

    chunk_id: str
    quote: str


def is_injection_like(text: str) -> bool:
    """Detect instruction overrides, prompt references and known canary markers.
    Both extractive drafting and final verification use the same indicator patterns."""
    return _INJECTION.search(text) is not None


def verify_claims(claims: Sequence[Claim], evidence: Sequence[Evidence]) -> tuple[list[Citation], list[Claim]]:
    """Return source-backed citations and the rejected claims, logging each rejection.
    Match whole words after folding whitespace and build citation metadata from the retrieved row."""
    sources = {item.chunk_id: item for item in evidence}
    kept, stripped = [], []
    for claim in claims:
        source = sources.get(claim.chunk_id)
        quote = " ".join(claim.quote.split())
        if source is None:
            reason = "unknown_chunk"
        elif is_injection_like(quote):
            reason = "injection_like"
        elif not quote or not re.search(r"(?<!\w)" + re.escape(quote) + r"(?!\w)", " ".join(source.text.split())):
            reason = "quote_mismatch"
        else:
            kept.append(Citation(chunk_id=source.chunk_id, doc_title=source.doc_title,
                                 section=source.section, version=source.version, quote=quote))
            continue
        stripped.append(claim)
        log.warning("claim_stripped chunk_id=%s reason=%s", claim.chunk_id, reason)
    return kept, stripped


def unsupported_numbers(answer: str, allowed: Collection[str | int | float]) -> set[str]:
    """Return numeric literals outside the allowed set, preserving signs and decimals.
    Thousands separators are formatting, so 1,200 RT and 1200 RT compare equally."""
    permitted = {str(value).replace(",", "") for value in allowed}
    return {number.replace(",", "") for number in _NUMBER.findall(answer)} - permitted
