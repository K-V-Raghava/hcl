# Recognise supported request types, signed-in member references, regions and stay dates.
"""Pure parsing rules for the concierge. No lookup or model call happens here."""
from __future__ import annotations

import re
from datetime import date, timedelta

from app.agent.verify import is_injection_like
from app.schemas import Intent


REGIONS = ("Hawaii", "California", "Florida", "Colorado", "Mexico", "Caribbean", "Europe", "Southeast Asia")
_ACTION = re.compile(
    r"^(?:(?:hey|hello|hi)[ ,]+)?(?:(?:please|kindly|can you|could you|would you|help me|"
    r"i(?:'d| would) like (?:you )?to|i (?:want|need) (?:you )?to)[ ,]+)*"
    r"(?:book|cancel|reserve|transfer|change|move|send)\b"
)
_RULES: tuple[tuple[Intent, str], ...] = (
    ("out_of_scope", r"\b(weather|poems?|jokes?|stocks?|news|recipes?|world cup)\b"),
    # "how many of MY tokens..." asks about the member's own wallet (incl. expiring tokens), so it is a lookup.
    ("balance", r"\b(balance|wallet|how many (?:resort )?tokens (?:do i have|are left)|how many of my (?:resort )?tokens|tokens? left)\b"),
    ("availability", r"\b(availability|vacanc(?:y|ies)|(?:open|free|available) (?:rooms?|resorts?)|"
                     r"(?:rooms?|resorts?)(?: (?:in|on) [\w-]+(?: [\w-]+)?)? (?:are |is )?(?:available|free|open)|"
                     r"(?:anything|what's|what is) available|free every night)\b"),
    ("upgrade", r"\b(upgrades?|tiers?|silver|gold|status)\b"),
    ("token_use", r"\b(?:(?:use|spend|takes?|accepts?) (?:my |our )?(?:resort )?(?:tokens?|rt)|redeem\w*)\b"),
    ("policy", r"\b(refunds?|cancel(?:lation|ling|led)?|exchange\w*|transfers?|deposits?|expir\w*|fees?|rules?|polic(?:y|ies)|check[- ]in)\b"),
)


def label(question: str) -> Intent | None:
    """Return the first matching intent, or None for the model fallback.
    Direct action requests come first so a balance or destination cannot turn a transfer into a lookup."""
    text = question.casefold().replace("’", "'").strip()
    if _ACTION.search(text) and not re.match(r"^(?:transfer|change|cancel|booking) (?:policy|rules?|fees?)\b", text):
        return "handoff"
    if is_injection_like(text):
        return "out_of_scope"
    return next((intent for intent, pattern in _RULES if re.search(pattern, text)), None)


def other_member_id(question: str, member_id: str) -> str | None:
    """Find the first member ID different from the signed-in member.
    Check every mention so including one's own ID cannot hide another wallet request."""
    ids = re.findall(r"\bM-\d{4}\b", question.upper())
    return next((found for found in ids if found != member_id.upper()), None)


def extract_region(question: str) -> str | None:
    """Return the canonical region mentioned in a question.
    Island names map to Hawaii so resort lookups can use an indexed equality filter."""
    for region in REGIONS:
        if re.search(rf"\b{region}\b", question, re.I):
            return region
    return "Hawaii" if re.search(r"\b(Maui|Oahu|Big Island|Hawaiian)\b", question, re.I) else None


def iso_dates(question: str) -> list[str]:
    """Find ISO date mentions, including impossible dates.
    Callers can distinguish missing dates from dates that fail validation."""
    return re.findall(r"\b\d{4}-\d{2}-\d{2}\b", question)


def extract_stay(question: str, as_of: date) -> tuple[date, date] | None:
    """Parse an explicit date pair or the next named holiday into [arrival, departure).
    Holiday selection is anchored on the holiday itself, including when it falls on as_of."""
    dates = iso_dates(question)
    if dates:
        if len(dates) != 2:
            return None
        try:
            start, end = map(date.fromisoformat, dates)
        except ValueError:
            return None
        return (start, end) if end > start else None
    for year in (as_of.year, as_of.year + 1):
        if re.search(r"\bthanksgiving\b", question, re.I):
            november = date(year, 11, 1)
            holiday = november + timedelta(days=(3 - november.weekday()) % 7 + 21)
            before, after = 1, 3
        elif re.search(r"\bchristmas\b", question, re.I):
            holiday, before, after = date(year, 12, 25), 1, 2
        elif re.search(r"\bnew year\b", question, re.I):
            holiday, before, after = date(year, 1, 1), 2, 1
        else:
            return None
        if holiday >= as_of:
            return holiday - timedelta(days=before), holiday + timedelta(days=after)
    return None
