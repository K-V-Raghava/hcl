# Route one member question through authorised lookups, policy search and quote verification.
"""answer() is the request entry point. Only the executed stages appear on its trace."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from html import escape
from pathlib import Path
from threading import Lock
from typing import Any, TypeVar, cast

import yaml
from pydantic import BaseModel

from app.agent import llm_client, router, templates, tools
from app.agent.verify import Claim, is_injection_like, source_sentences, unsupported_numbers, verify_claims
from app.config import settings
from app.observability import METRICS, Tracer
from app.retrieval import search
from app.schemas import AskResponse, Citation, Evidence, Intent, Status, ToolResult

log = logging.getLogger(__name__)
_PROMPT_BYTES = Path(__file__).with_name("prompts.yaml").read_bytes()
_PROMPTS = yaml.safe_load(_PROMPT_BYTES)
_PROMPT_VERSION = hashlib.sha256(_PROMPT_BYTES).hexdigest()
# On the synthetic docs, generic "members" and "resort" scored below 0.000002.
# "credits", "refund" and "airport" scored above 2.4. This floor rejects generic-only matches.
MIN_SCORE = 0.01
# Our code knows which rule an intent needs, so it adds those words to the search. Without this,
# "Do I qualify for an upgrade?" finds the upgrade-timing section, not the 8/20-night tier rule.
_SEARCH_HINTS = {"upgrade": "Silver Gold status completed nights", "token_use": "accept Resort Tokens"}
_STOP = set("""a about all am an and any are as at be before by can could do does for from get gri
    have how i if in is it may me member members membership my of on or our please policy policies
    programme guide rule rules resort resorts s ever eventually back just actually often long much should want
    that the their them they there these this to what when where which who will with would you your""".split())
_REGION_WORDS = set(" ".join(router.REGIONS).lower().split()) | {"hawaiian"}
_SYNONYMS = {"qualify": "tier", "upgrade": "tier", "upgrades": "tier", "status": "tier",
             "tiers": "tier", "tokens": "token", "rt": "token", "refunds": "refund", "cancellation": "cancel",
             "redeemed": "redeem", "redeeming": "redeem", "redemption": "redeem", "redemptions": "redeem",
             "credited": "credit", "credits": "credit", "disappear": "expire", "swap": "exchange",
             "costs": "fee", "cost": "fee", "fees": "fee", "price": "fee", "charge": "fee", "charged": "fee",
             "swapping": "exchange", "swaps": "exchange", "exchanging": "exchange", "trade": "exchange",
             "bought": "purchase", "buy": "purchase", "buying": "purchase", "purchased": "purchase",
             "refunded": "refund", "refundable": "refund", "depositing": "deposit", "parking": "park",
             "expiry": "expire", "expires": "expire", "expiration": "expire", "earning": "earn",
             "transfers": "transfer", "accepts": "accept", "reimburse": "refund", "reimbursed": "refund",
             "reimbursement": "refund", "reservation": "stay", "annual": "year", "yearly": "year",
             "day": "days", "nights": "night", "shuttles": "shuttle", "cancellations": "cancel", "forfeits": "forfeit",
             "advance": "ahead", "soon": "early", "arrive": "checkin"}
# A price, time or unit is a requested fact. Alone it cannot identify the activity being priced or timed.
_FACETS = set("fee refund deadline expire window time timing duration days day many length far early ahead current full".split())
_CONTEXT = set("owned week partner token pay paying must need take per mean".split())
_RULE_WORDS = {"exchange", "deposit", "dues", "book", "expire", "earn", "fee", "refund"}
_MODEL_INTENTS = {"policy", "handoff", "out_of_scope"}  # the only routes the label model may pick
_DAY_THRESHOLD = re.compile(r"\b(at least|less than|within|up to)\s+(\d+)\s+days?\b", re.I)
_Model = TypeVar("_Model", bound=BaseModel)
_Key = TypeVar("_Key")
_Value = TypeVar("_Value")
_PolicyKey = tuple[str, date, str, str, str]
_SESSION_CAPACITY = 1000
_CACHE_CAPACITY = 512
_state_lock = Lock()


class Label(BaseModel):
    """The only field the classification model can use to suggest a route."""

    intent: Intent


class DraftAnswer(BaseModel):
    """Untrusted answer prose and its proposed supporting quotes."""

    answer: str
    claims: list[Claim]


@dataclass
class _Reply:
    """A decision awaiting the trace that answer() finishes once per request."""

    status: Status
    text: str
    reason: str | None = None
    citations: list[Citation] = field(default_factory=list)
    mock: bool = False


@dataclass(frozen=True)
class _Turn:
    """Last question and resolved search slots for one signed-in member's session."""

    question: str
    intent: Intent
    region: str | None
    stay: tuple[date, date] | None


_sessions: OrderedDict[tuple[str, str], _Turn] = OrderedDict()
_policy_cache: OrderedDict[_PolicyKey, _Reply] = OrderedDict()
_fingerprints: OrderedDict[tuple[str, int], str] = OrderedDict()


def _recent(store: OrderedDict[_Key, _Value], key: _Key) -> _Value | None:
    """Read and promote an existing entry in a process-local LRU.
    Hold the lock for both operations so another request cannot evict the key between them."""
    with _state_lock:
        if key not in store:
            return None
        store.move_to_end(key)
        return store[key]


def _store(store: OrderedDict[_Key, _Value], key: _Key, value: _Value, capacity: int) -> None:
    """Save a completed entry and evict the least recently used when full.
    Only dictionary operations run under the lock, so other requests can still query and draft."""
    with _state_lock:
        store[key] = value
        store.move_to_end(key)
        if len(store) > capacity:
            store.popitem(last=False)


def _policy_key(conn: sqlite3.Connection, question: str) -> _PolicyKey | None:
    """Reuse the content digest across read-only connections to the same unchanged SQLite file.
    Skip private transaction snapshots, memory databases and WAL writes that bypass the main file's mtime."""
    path = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    if not path or conn.in_transaction or Path(path + "-wal").exists():
        return None
    try:
        stamp = (path, Path(path).stat().st_mtime_ns)
    except FileNotFoundError:
        return None
    fingerprint = _recent(_fingerprints, stamp)
    if fingerprint is None:
        rows = [tuple(row) for row in conn.execute(
            """SELECT chunk_id, version, effective_from, effective_to, text, authority, title, section
               FROM chunks ORDER BY chunk_id""")]
        fingerprint = hashlib.sha256(json.dumps(rows).encode()).hexdigest() if rows else ""
        _store(_fingerprints, stamp, fingerprint, _CACHE_CAPACITY)
    if not fingerprint:
        return None
    model = "mock" if llm_client.settings.mock_llm else settings.llm_model
    return " ".join(question.lower().split()), settings.as_of, fingerprint, _PROMPT_VERSION, model


def search_policies(conn: sqlite3.Connection, query: str, k: int) -> list[Evidence]:
    """Search the policy index at the concierge's configured date.
    This keeps the effective-date filter and the date in the cache key in sync."""
    return search.search_policies(conn, query, k=k, as_of=settings.as_of)


def _call(tracer: Tracer, system: str, user: str, schema: type[_Model], mock: Callable[[], dict],
          model: str | None = None) -> _Model:
    """Time and count a single validated JSON call, including a failed attempt.
    The wrapper exposes no usage on error, so the trace records zero known tokens for that attempt."""
    with tracer.stage("llm"):
        try:
            options = {"model": model} if model else {}
            result = llm_client.complete_json(system, user, schema, mock, **options)
        except llm_client.LLMError:
            METRICS.incr(f"llm_error:{schema.__name__}")
            tracer.add_llm(0, 0, "mock" if llm_client.settings.mock_llm else "unknown")
            log.warning("llm_failure schema=%s request_id=%s", schema.__name__, tracer.request_id)
            raise
        tracer.add_llm(result.tokens_in, result.tokens_out, result.model)
        return cast(_Model, result.data)


def _normalise_phrases(text: str) -> str:
    """Translate common ways of asking for a refund, expiry or frequency.
    Preserve the object of a request so unrelated credits, fees or refunds still need their own evidence."""
    text = re.sub(r"\b(money|cash|(?:resort )?tokens?|credits?|rt)\s+back\b", r"\1 refund", text, flags=re.I)
    text = re.sub(r"\b(money|cash) refund\b", "refund", text, flags=re.I)
    text = re.sub(r"\bget (?:it|them) back\b", "refund", text, flags=re.I)
    text = re.sub(r"\brun out\b", "expire", text, flags=re.I)
    if re.search(r"\bhow long\b", text, re.I):
        text = re.sub(r"\b(?:(?:stay |remain )?valid|good for|last)\b", "expire", text, flags=re.I)
        text = re.sub(r"\bhow long\b", "duration", text, flags=re.I)
    if re.search(r"\bhow much\b", text, re.I):
        text = re.sub(r"\bpay\b", "fee", text, flags=re.I)
    return re.sub(r"\bhow often\b", "frequency", text, flags=re.I)


def _policy_text(masked: str) -> str:
    """Drop contact details and their carrier clauses from the already masked request.
    Retain punctuation in ordinary questions so distinct sub-questions can still be identified."""
    placeholder = r"\[(?:email|number|name)\]"
    if not re.search(placeholder, masked, re.I):
        return masked
    clauses = re.split(r"[,;.!?\n]+\s*|\s+and\s+|\s+(?=(?:what|how|when|where|which)\b)", masked, flags=re.I)
    return " and ".join(part.strip() for part in clauses if part.strip() and not re.search(placeholder, part, re.I))


def _terms(text: str) -> set[str]:
    """Extract content words, folding common inflections and equivalent membership terminology.
    For example, an upgrade question can match a section describing Silver status."""
    text = re.sub(r"\bcheck[- ](in|out)\b", r"check\1", _normalise_phrases(text), flags=re.I)
    # A threshold's wording describes the cutoff, not the rule's subject.
    words = re.findall(r"[a-z]+", _DAY_THRESHOLD.sub("days", text).casefold())
    terms = {_SYNONYMS.get(word, word) for word in words if word not in _STOP}
    if words[:1] == ["when"]:
        terms.add("timing")
    return terms


def _on_topic(intent: Intent, wanted: set[str], text: str, section: str) -> bool:
    """Require the requested fact in the sentence and its subject in the sentence or heading.
    A price needs the named activity, and a refund for a purchase needs evidence about purchases."""
    if intent in {"out_of_scope", "handoff"}:
        return False
    words, heading = _terms(text), _terms(section)
    context = words | heading
    if "checkin" in words:
        context.add("stay")
    subjects = wanted - _FACETS - _CONTEXT
    if "frequency" in wanted:
        subjects -= {"frequency", "run"}
        frequency = re.search(r"\b(every (?:[\w-]+ )?(?:minutes?|hours?|days?)|hourly|daily|weekly)\b", text, re.I)
        return bool(subjects and subjects <= context and frequency)
    if ("time" in wanted or subjects in ({"checkin"}, {"checkout"})) and not wanted & {"refund", "fee", "expire"}:
        return bool(subjects and subjects <= context and
                    re.search(r"\b(?:\d+(?::\d+)?\s*[ap]m|noon|midnight)\b", text, re.I))
    if "fee" in wanted:
        price = "fee" in words or "free" in words or ("fee" in heading and re.search(r"\d+\s*RT\b", text, re.I))
        return bool(subjects and subjects <= context and price)
    if "refund" in wanted:
        subjects = wanted - _FACETS - _CONTEXT - {"close", "booking"}
        return ("refund" in words or "forfeit" in words) and subjects <= context and (
            ("purchase" in wanted) == ("purchase" in context))
    if intent == "upgrade":
        qualifiers = subjects - {"loyalty", "tier", "eligible", "based", "completed", "night", "earn"}
        if not qualifiers <= context:
            return False
        tiers = wanted & {"silver", "gold"}
        if tiers and not tiers & words:
            return False
        if "book" in wanted:
            return "book" in words and bool(context & {"silver", "gold", "tier"})
        return bool(words & {"silver", "gold", "tier"}) and bool(re.search(r"night|dues|requir|qualif|eligib", text, re.I))
    if intent == "token_use":
        subjects -= {"use", "redeem", "accept", "spend", "work"} | _REGION_WORDS
        return subjects <= context and "token" in words and bool(
            re.search(r"\b(accept|participat|redeem|use|spend|pay)\w*", text, re.I))
    if wanted & {"airport", "shuttle"}:
        subjects = wanted - _FACETS - _CONTEXT - {"arrange", "arranging", "reach", "through", "hotel", "shuttle"}
        return subjects <= context and bool(words & {"airport", "shuttle"})
    if "expire" in wanted:
        subjects = wanted - _FACETS - {"last"}
        return "expire" in words and bool(subjects & {"credit", "token"}) and subjects <= context
    if "dues" in wanted and "mean" in wanted:
        return subjects <= context and "dues" in words
    if "deposit" in wanted or ("exchange" in wanted and wanted & {"far", "early", "deadline"}):
        # A deposit sentence may call it simply a week. Other subjects still need support.
        qualifiers = subjects - {"deposit", "exchange", "put", "require", "formal", "quick", "says", "stay"}
        if not qualifiers <= context:
            return False
        if wanted & {"deadline", "far", "early"}:
            return "deposit" in context and bool(re.search(r"\b\d+\s+(?:days?|weeks?|months?)\b", text, re.I))
        return "deposit" in words
    if "exchange" in wanted:
        if wanted & {"duration", "timing"}:
            return subjects <= words and bool(re.search(r"\b(takes?|within|scheduled)\b", text, re.I)
                                              and re.search(r"\b\d+\s+(?:days?|weeks?|hours?)\b", text, re.I))
        return subjects <= context and "exchange" in words
    if "earn" in wanted:
        return subjects <= context and "earn" in words
    return bool(subjects and subjects <= context and wanted & words)


def policy_query(question: str, intent: Intent) -> str:
    """Expand common member terminology before retrieval as well as during quote selection.
    Including both phrasings lets the same query find formal policies and plain-language guides."""
    question = _normalise_phrases(_policy_text(_model_question(question)))
    words = re.findall(r"[a-z]+", question.lower())
    expanded = dict.fromkeys(_SYNONYMS[word] for word in words if word in _SYNONYMS
                             and _SYNONYMS[word] in {"fee", "exchange", "purchase", "expire", "refund"})
    terms = [word for word in words if word not in _STOP or word in {"resort", "gri"}]
    hints = _SEARCH_HINTS.get(intent, "")
    if _terms(question) - {"time", "timing"} in ({"checkin"}, {"checkout"}):
        hints = "arrival departure"
    return " ".join(filter(None, (" ".join(terms), " ".join(expanded), hints)))


def _subjects(question: str) -> list[str]:
    """Identify up to two explicitly asked questions.
    Split at a question mark or a conjunction followed by a fresh question word."""
    return re.split(r"(?:[?]\s+(?:and\s+)?|\band\s+)(?=(?:how|what|when|where|which|why|who|can|could|will|do|does|is|are)\b)",
                    question, maxsplit=1, flags=re.I)


def _policy_parts(question: str, intent: Intent) -> list[tuple[str, Intent]]:
    """Keep the request route for a single question or resolve each explicit part separately.
    An upgrade in the first part must not add tier hints to an expiry question in the second."""
    parts = _subjects(question)
    if len(parts) == 1:
        return [(question, intent)]
    return [(part, router.label(part) or "policy") for part in parts]


def _authoritative_hits(conn: sqlite3.Connection, hits: list[Evidence],
                        question: str, intent: Intent) -> tuple[list[Evidence], list[str]]:
    """Exclude a guide or FAQ when a retrieved policy covers the same heading or requested rule.
    Compare named rule words within the retrieved chunks and log each displaced chunk once."""
    if len(hits) < 2:
        return hits, []
    ids = [hit.chunk_id for hit in hits]
    marks = ",".join("?" for _ in ids)
    authority = dict(conn.execute(f"SELECT chunk_id, authority FROM chunks WHERE chunk_id IN ({marks})", ids))
    policies = [hit for hit in hits if authority.get(hit.chunk_id) == "policy"]
    if not policies or not {"guide", "faq"}.intersection(authority.values()):
        return hits, []
    subjects = [(_terms(part), route) for part, route in _policy_parts(question, intent)]
    # Compare the same rule subject even when the chunks phrase its cutoff differently.
    topics: dict[str, set[tuple[int, str]]] = {}
    for hit in hits:
        terms = _terms(hit.section + " " + hit.text)
        topics[hit.chunk_id] = set()
        for index, (subject, route) in enumerate(subjects):
            rules = subject & _RULE_WORDS & terms
            if rules and _on_topic(route, subject, hit.text, hit.section):
                topics[hit.chunk_id].update((index, rule) for rule in rules)
    kept, losers = [], []
    for hit in hits:
        winner = None
        if authority.get(hit.chunk_id) in {"guide", "faq"}:
            winner = next((policy for policy in policies if policy.section.casefold() == hit.section.casefold()
                           or topics[policy.chunk_id] & topics[hit.chunk_id]), None)
        if winner:
            losers.append(hit.chunk_id)
            METRICS.incr("conflict_flagged")
            METRICS.incr(f"conflict_flagged:{hit.chunk_id}")
            log.info("conflict_flagged losing_chunk=%s policy_chunk=%s", hit.chunk_id, winner.chunk_id)
        else:
            kept.append(hit)
    return kept, losers


def _matches_day_threshold(days: int | None, quote: str) -> bool:
    """Check whether a concrete day count fits a quote's stated cutoff.
    A general question can still cite a rule with any cutoff."""
    if days is None:
        return True
    for comparison, cutoff in _DAY_THRESHOLD.findall(quote):
        limit = int(cutoff)
        if not {"at least": days >= limit, "less than": days < limit,
                "within": days <= limit, "up to": days <= limit}[comparison.lower()]:
            return False
    return True


def _select_quotes(question: str, intent: Intent, candidates: list[Citation],
                   records: list[ToolResult], eligible: dict[str, set[str]] | None = None) -> list[Citation | None]:
    """Choose one complete quote or a missing result for each explicit sub-question.
    Prefer a matching location and a direct answer, breaking tier ties with verified account facts."""
    preferred = ""
    resorts = []
    for record in records:
        if record.name == "completed_nights":
            preferred = templates.nights_tier(record.result["nights"]).lower()
        elif record.name == "find_resorts":
            resorts = record.result["resorts"]
    if any(record.result.get("dues_current") is False for record in records):
        preferred = "dues"

    selected: list[Citation | None] = []
    for subject, route in _policy_parts(question, intent):
        wanted = _terms(subject)
        duration = re.search(r"\b(\d+)\s+days?\b", _DAY_THRESHOLD.sub("", subject), re.I)
        days = int(duration[1]) if duration else None
        if selected and selected[-1] and re.search(r"\b(?:they|them)\b", subject, re.I):
            wanted |= _terms(selected[-1].quote) & {"credit", "token"}
        places = [place for row in resorts for place in tools.resort_mentions(subject, row)]
        for place in places:
            wanted -= _terms(place)
        if route == "token_use" and wanted & {"use", "spend", "accept"}:
            wanted.add("redeem")
        region = router.extract_region(subject)
        quantity = bool(wanted & {"fee", "refund", "deadline", "many", "early", "far", "expire"}
                        or re.search(r"\bwhen\b", subject, re.I) or (route == "upgrade" and preferred))
        best = None
        chosen = None
        for citation in candidates:
            if eligible is not None and citation.chunk_id not in eligible[subject]:
                continue
            if not _on_topic(route, wanted, citation.quote, citation.section):
                continue
            words = _terms(citation.quote)
            numeric = quantity and bool(re.search(r"\d", citation.quote))
            named = any(tools.mentions_place(citation.quote, place) for place in places)
            if places and not named and re.search(r"\bGRI\b", citation.quote, re.I):
                continue
            local = bool(region and tools.mentions_place(citation.quote, region))
            overlap = len((wanted - _CONTEXT) & words)
            heading = len((wanted - _CONTEXT - _FACETS) & _terms(citation.section))
            # A cutoff that fits the stated days wins (2 days -> the 50% rule). If none fits, normal
            # ranking still lets the rule answer ("30 days before?" -> "at least 60 days").
            band = (days is not None and bool(_DAY_THRESHOLD.search(citation.quote))
                    and _matches_day_threshold(days, citation.quote))
            score = (band, named, local, overlap + numeric, numeric, preferred in words, heading)
            if best is None or score > best:
                best, chosen = score, citation
        selected.append(chosen)
    return selected


def _mock_draft(question: str, evidence: list[Evidence], records: list[ToolResult], intent: Intent,
                eligible: dict[str, set[str]]) -> dict:
    """Draft from the same authority-filtered passages visible to the provider.
    A weak top match or a question with no supported subject produces empty claims."""
    candidates = []
    for item in evidence:
        for quote in source_sentences(item.text):
            if is_injection_like(quote):
                log.info("sentence_stripped chunk_id=%s reason=injection_like", item.chunk_id)
                continue
            candidates.append(Citation(chunk_id=item.chunk_id, doc_title=item.doc_title, section=item.section,
                                       version=item.version, quote=quote))
    selected = [c for c in _select_quotes(question, intent, candidates, records, eligible) if c is not None]
    return {"answer": " ".join(c.quote for c in selected),
            "claims": [{"chunk_id": c.chunk_id, "quote": c.quote} for c in selected]}


def _lookup(records: list[ToolResult], conn: sqlite3.Connection, lookup: Callable[..., Any], **args: Any) -> Any:
    """Run one of the code-selected tools and record its actual arguments and result.
    ToolResult requires an object, so resort lists and the completed-night count get named fields."""
    value = lookup(conn, **args)
    if isinstance(value, list):
        result = {"resorts": value}
    elif isinstance(value, int):
        result = {"nights": value}
    else:
        result = value
    arguments = {key: value.isoformat() if isinstance(value, date) else value for key, value in args.items()}
    records.append(ToolResult(name=lookup.__name__, args=arguments, result=result))
    return value


def _facts(conn: sqlite3.Connection, turn: _Turn, member_id: str, records: list[ToolResult],
           balance_date: date | None = None) -> str:
    """Run the lookups for one intent and write its deterministic member-facing text.
    The policy route needs no member lookup, and availability only needs a profile for a default region."""
    today = settings.as_of
    intent, region = turn.intent, turn.region
    if intent == "availability":
        named = next((row for row in tools.find_resorts(conn)
                      if tools.mentions_place(turn.question, row["name"].removeprefix("GRI "))), None)
        if named:
            region = named["region"]
        if region is None:
            region = _lookup(records, conn, tools.get_profile, member_id=member_id)["home_region"]
        start, end = turn.stay or (today, today + timedelta(days=7))
        target = {"resort_id": named["resort_id"]} if named else {}
        resorts = _lookup(records, conn, tools.check_availability, region=region, start=start, end=end, **target)
        return templates.availability(region, start, end, resorts, named["name"] if named else None)
    if intent == "upgrade":
        profile = _lookup(records, conn, tools.get_profile, member_id=member_id)
        nights = _lookup(records, conn, tools.completed_nights, member_id=member_id, year=today.year)
        return templates.upgrade(profile["tier"], profile["dues_current"], nights, today.year)
    if intent == "balance":
        wallet = _lookup(records, conn, tools.get_balance, member_id=member_id, as_of=balance_date or today)
        return templates.balance(**wallet, as_of=balance_date)
    question = _policy_text(_model_question(turn.question))
    resorts = _lookup(records, conn, tools.find_resorts, region=region, token_question=question)
    named = any(tools.resort_mentions(question, row) for row in resorts)
    wallet = _lookup(records, conn, tools.get_balance, member_id=member_id, as_of=today)
    return templates.token_use(region, resorts, wallet["balance_rt"], named=named)


def _prompt(question: str, member_id: str, records: list[ToolResult], evidence: list[Evidence]) -> str:
    """Format the member's request, allowlisted lookup fields and evidence as delimited data.
    Escape embedded markup so an evidence passage cannot close its own wrapper."""
    request = {"question": question, "member_id": member_id,
               "tools": [record.model_dump(mode="json") for record in records]}
    passages = [f'<evidence id="{escape(item.chunk_id)}">{escape(item.text, quote=False)}</evidence>'
                for item in evidence]
    return _PROMPTS["context"].format(request=escape(json.dumps(request), quote=False), passages="\n".join(passages))


def _model_question(question: str) -> str:
    """Mask introduced and signed names, email addresses, and private numbers before model calls.
    Short member IDs and ISO dates remain available to the router and policy questions."""
    text = re.sub(r"[\w.%+-]+@[\w.-]+\.[a-z]{2,}", "[email]", question, flags=re.I)
    text = re.sub(r"\bM-\d{4}\b|\b\d{4}-\d{2}-\d{2}\b|\+?\(?\d+(?:[(). -]+\d+)*",
                  _mask_number, text, flags=re.I)
    text = re.sub(r"\b(my name is|my name's|call me)\s+[^,.;!?\n]+?(?=\s+and\b|[,.;!?\n]|$)",
                  r"\1 [name]", text, flags=re.I)
    signoff = r"(?:thanks|thank you|regards|cheers|best)"
    return re.sub(rf"(^|[.!?,;\n]\s*|\b(?={signoff}\s*,)){signoff}[,\s]+"
                  r"[^\W\d_]+(?:[ \t’'-]+[^\W\d_]+)*[.!]?\s*\Z", r"\1\n[name]", text, flags=re.I)


def _mask_number(match: re.Match[str]) -> str:
    """Mask groups containing nine or more digits and local seven-digit phone numbers.
    Count digits independently of country codes, parentheses or card-group separators."""
    value = match.group()
    digits = sum(char.isdigit() for char in value)
    if digits >= 9 or re.fullmatch(r"\d{3}[-. ]\d{4}", value):
        return "[number]"
    if digits in {7, 8} and re.search(r"\b(?:phone|mobile|tel|call)(?: number)?[: ]*$",
                                      match.string[:match.start()], re.I):
        return "[number]"
    return value


def _verified(draft: DraftAnswer, evidence: list[Evidence], records: list[ToolResult],
              intent: Intent, question: str, eligible: dict[str, set[str]] | None = None) -> _Reply:
    """Decide whether the policy portion can be shown and attach its verified sources.
    Render only kept quotes so uncited prose cannot borrow credibility from an unrelated valid claim."""
    citations, _ = verify_claims(draft.claims, evidence)
    parts = _select_quotes(question, intent, citations, records, eligible)
    kept = [part for part in parts if part is not None]
    remaining_text = " ".join(draft.answer.split())
    for citation in citations:
        if citation not in kept:
            METRICS.incr("claim_stripped:off_topic")
            log.warning("claim_stripped chunk_id=%s reason=off_topic", citation.chunk_id)
            # A discarded, verbatim sentence is never displayed. Still check numbers in all other prose.
            remaining_text = remaining_text.replace(citation.quote, "")
    if not kept:
        reason = "no_verified_claims"
    elif is_injection_like(draft.answer):
        reason = "injection_like"
    else:
        allowed = {str(settings.as_of.year), str(settings.silver_nights), str(settings.gold_nights)}
        for record in records:
            allowed.update(str(n) for n in record.result.values() if type(n) is int)
        # Prose is never shown; this only catches invented figures. A verified quote's numbers are
        # grounded even when the quote answered another question, so they don't count as invented.
        for citation in citations:
            allowed.update(unsupported_numbers(citation.quote, set()))
        if not unsupported_numbers(remaining_text, allowed):
            sentences = []
            for position, part in zip(("first", "second"), parts):
                sentences.append(part.quote if part else f"I couldn't verify the {position} part of your question.")
            return _Reply("answered", " ".join(dict.fromkeys(sentences)),
                          "partial_evidence" if None in parts else None,
                          list({c.quote: c for c in kept}.values()))
        reason = "unsupported_numbers"
    METRICS.incr(f"draft_stripped:{reason}")
    log.warning("draft_stripped reason=%s", reason)
    return _Reply("abstained", templates.abstain(), reason)


def _policy(conn: sqlite3.Connection, question: str, member_id: str, intent: Intent,
            records: list[ToolResult], tracer: Tracer) -> _Reply:
    """Retrieve current policy and draft only when the best hit clears the score floor.
    Limit each passage to keep the prompt compact and give the mock the same visible text as the provider."""
    safe_question = _model_question(question)
    subject_text = _policy_text(safe_question)
    with tracer.stage("search"):
        chunks: dict[str, Evidence] = {}
        eligible: dict[str, set[str]] = {}
        reason = "no_evidence"
        for part, route in _policy_parts(subject_text, intent):
            query = policy_query(part, route)
            ranked = search_policies(conn, query, k=settings.top_k)
            eligible[part] = set()
            if ranked and ranked[0].score >= MIN_SCORE:
                if (_terms(query) - _REGION_WORDS) & _terms(ranked[0].text + " " + ranked[0].section):
                    eligible[part] = {hit.chunk_id for hit in ranked if hit.score >= MIN_SCORE}
                for hit in ranked:
                    chunks.setdefault(hit.chunk_id, hit)
            elif ranked:
                reason = "low_score"
        if not chunks:
            return _Reply("abstained", templates.abstain(), reason)
        hits, losers = _authoritative_hits(conn, list(chunks.values()), subject_text, intent)
    # A cut mid-sentence can reverse the meaning. Stop at a complete sentence when trimming.
    evidence = []
    for hit in hits:
        text = hit.text
        if len(text) > 1200:
            end = max((m.end() for m in re.finditer(r"[.!?](?=\s|$)", text) if m.end() <= 1200), default=0)
            text = text[:end]
        evidence.append(hit.model_copy(update={"text": text}))
    try:
        instruction = (_PROMPTS["answer"] + " Answer each supported part, even if another part lacks evidence."
                       " Prefer a sentence naming the requested resort, island or region when available.")
        draft = _call(tracer, instruction, _prompt(safe_question, member_id if records else "", records, evidence),
                      DraftAnswer, lambda: _mock_draft(subject_text, evidence, records, intent, eligible))
    except llm_client.LLMError:
        reply = _Reply("handoff", templates.handoff(), "llm_invalid_output")
    else:
        with tracer.stage("verify"):
            reply = _verified(draft, evidence, records, intent, subject_text, eligible)
    if losers and reply.status == "abstained":
        reply.reason += " (conflict_flagged: " + ", ".join(losers) + ")"
    return reply


def answer(conn: sqlite3.Connection, question: str, member_id: str, session_id: str | None = None) -> AskResponse:
    """Answer a signed-in member's question using a caller-supplied read-only connection.
    Finish one trace on every path, including refusals and requests needing human review."""
    tracer = Tracer()
    records: list[ToolResult] = []
    facts = ""
    reply = None
    previous = None
    cache_key = None
    session = (member_id, session_id) if session_id else None
    intent: Intent | None = None
    try:
        with tracer.stage("label"):
            masked = _model_question(question)
            request = _policy_text(masked)
            if is_injection_like(question):
                intent = "out_of_scope"
            else:
                intent = router.label(request)
                if intent == "out_of_scope" and any(router.label(part) == "policy" for part in _subjects(request)):
                    intent = "policy"
            other = router.other_member_id(question, member_id)
            if session and intent is None and not other:
                elliptical = re.match(r"^\s*(?:what about|how about|and)\b", question, re.I) or len(question.split()) <= 4
                if elliptical:
                    previous = _recent(_sessions, session)
                if previous:
                    intent = previous.intent
                    METRICS.incr("memory_used")
                    log.info("memory_used request_id=%s intent=%s", tracer.request_id, intent)

            # Check before the fallback classifier so an ambiguous, already-answered question costs zero calls.
            if not other and not previous and intent in (None, "policy"):
                cache_key = _policy_key(conn, request)
                if cache_key:
                    with tracer.stage("cache"):
                        reply = _recent(_policy_cache, cache_key)
                    if reply:
                        intent = "policy"
                        METRICS.incr("cache_hit:policy")
            if intent is None and not other:
                try:
                    intent = _call(tracer, _PROMPTS["label"], masked,
                                   Label, lambda: {"intent": "policy"}, model=settings.llm_label_model or None).intent
                    # Lookups run only when the keyword rules see explicit words for them. The model may only
                    # choose policy, handoff or out_of_scope, so a mislabel can't swap a policy answer for a lookup.
                    if intent not in _MODEL_INTENTS:
                        METRICS.incr("label_overridden")
                        intent = "policy"
                except llm_client.LLMError:
                    intent = "policy"
                    cache_key = None  # The fallback must not seed a shared answer.
            intent = intent or "policy"

        region = router.extract_region(request) or (previous.region if previous else None)
        requested_stay = router.extract_stay(request, settings.as_of)
        dates = router.iso_dates(request) if intent in {"balance", "availability"} else []
        stay = requested_stay or (previous.stay if previous and not dates else None)
        balance_date = None
        if intent == "balance" and len(dates) == 1:
            try:
                balance_date = date.fromisoformat(dates[0])
            except ValueError:
                pass  # An invalid date gets a clarification without a wallet lookup.
        turn = _Turn(masked, intent, region, stay)
        if other:
            METRICS.incr("refusal:other_member")
            log.info("refusal request_id=%s reason=other_member", tracer.request_id)
            reply = _Reply("abstained", templates.other_member(), "other_member")
        elif intent == "handoff":
            reply = _Reply("handoff", templates.handoff(), "action_request")
        elif intent == "out_of_scope":
            reply = _Reply("abstained", templates.out_of_scope(), "out_of_scope")
        elif intent == "availability" and dates and not requested_stay:
            reply = _Reply("abstained", templates.STAY_DATES, "invalid_stay")
        elif intent == "balance" and dates and balance_date is None:
            reply = _Reply("abstained", templates.BALANCE_DATE, "invalid_balance_date")
        elif balance_date is not None and balance_date > settings.as_of:
            reply = _Reply("abstained", templates.BALANCE_FUTURE, "future_balance")
        elif reply is None:
            if intent != "policy":
                with tracer.stage("sql"):
                    facts = _facts(conn, turn, member_id, records, balance_date)
            if intent in {"balance", "availability"}:
                reply = _Reply("answered", facts)
                facts = ""
            else:
                policy_question = question
                if intent == "policy":
                    if previous:
                        policy_question = f"{previous.question}\n{question}"
                    else:
                        METRICS.incr("cache_miss:policy")
                reply = _policy(conn, policy_question, member_id, intent, records, tracer)
                if intent == "policy" and cache_key and reply.status == "answered" and reply.reason is None:
                    reply.mock = llm_client.settings.mock_llm and tracer.llm_calls > 0
                    _store(_policy_cache, cache_key, reply, _CACHE_CAPACITY)
        if session and not other:
            _store(_sessions, session, turn, _SESSION_CAPACITY)
    except tools.MemberNotFound:
        reply = _Reply("abstained", "I couldn't find your signed-in member account.", "member_not_found")
    except sqlite3.OperationalError:
        log.exception("lookup_failed request_id=%s", tracer.request_id)
        reply = _Reply("handoff", templates.handoff(), "lookup_unavailable")
    finally:
        trace = tracer.finish(reply.status if reply else "error")
    return AskResponse(status=reply.status, answer="\n\n".join(filter(None, (facts, reply.text))),
                       intent=intent or "policy", reason=reply.reason, tools=records,
                       citations=[citation.model_copy() for citation in reply.citations],
                       mock=reply.mock or (llm_client.settings.mock_llm and trace.llm_calls > 0), trace=trace)
