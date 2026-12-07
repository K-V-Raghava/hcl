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
    programme guide rule rules resort resorts s
    that the their them they there these this to what when where which who will with would you your
    coral cove palm bay lava ridge maui oahu big island hawaiian""".split())
_STOP.update(" ".join(router.REGIONS).lower().split())
_SYNONYMS = {"qualify": "tier", "upgrade": "tier", "upgrades": "tier", "status": "tier",
             "tiers": "tier", "tokens": "token", "rt": "token", "refunds": "refund", "cancellation": "cancel",
             "redeeming": "redeem", "redemption": "redeem", "redemptions": "redeem",
             "credited": "credit", "credits": "credit", "disappear": "expire", "swap": "exchange",
             "costs": "fee", "cost": "fee", "fees": "fee", "price": "fee", "charge": "fee", "charged": "fee",
             "swapping": "exchange", "swaps": "exchange", "exchanging": "exchange", "trade": "exchange",
             "bought": "purchase", "buy": "purchase", "buying": "purchase", "purchased": "purchase",
             "refunded": "refund", "refundable": "refund", "depositing": "deposit", "parking": "park",
             "expiry": "expire", "expires": "expire", "expiration": "expire", "earning": "earn",
             "transfers": "transfer", "accepts": "accept"}
# A price, time or unit is a requested fact. Alone it cannot identify the activity being priced or timed.
_FACETS = set("fee refund deadline expire window time days day many much long far early ahead current full".split())
_CONTEXT = set("owned week partner token pay paying must need take per mean".split())
_RULE_WORDS = {"exchange", "deposit", "dues", "book", "expire", "earn", "fee", "refund"}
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


def _terms(text: str) -> set[str]:
    """Extract content words, folding common inflections and equivalent membership terminology.
    For example, an upgrade question can match a section describing Silver status."""
    # Strip branded names such as "GRI Sorrento Lodge" without another database lookup.
    text = re.sub(r"\bGRI\s+(?:[A-Z][\w'’-]*\s+){1,3}(?:Retreat|Lodge|Gardens|Haven)\b", "", text)
    text = re.sub(r"\brun out\b", "expire", text, flags=re.I)
    words = re.findall(r"[a-z]+", text.casefold())
    return {_SYNONYMS.get(word, word) for word in words if word not in _STOP}


def _on_topic(intent: Intent, wanted: set[str], text: str, section: str) -> bool:
    """Require the requested fact in the sentence and its subject in the sentence or heading.
    A price needs the named activity, and a refund for a purchase needs evidence about purchases."""
    words, heading = _terms(text), _terms(section)
    context = words | heading
    if "check-in" in text.lower():
        context.add("stay")
    if "fee" in wanted:
        subjects = wanted - _FACETS - _CONTEXT
        price = "fee" in words or "free" in words or ("fee" in heading and re.search(r"\d+\s*RT\b", text, re.I))
        return bool(subjects and subjects <= context and price)
    if "refund" in wanted:
        subjects = wanted - _FACETS - _CONTEXT - {"close", "check"}
        return ("refund" in words or "forfeit" in words) and subjects <= context and (
            ("purchase" in wanted) == ("purchase" in context))
    if intent == "upgrade":
        tiers = wanted & {"silver", "gold"}
        if tiers and not tiers & words:
            return False
        if "book" in wanted:
            return "book" in words and bool(context & {"silver", "gold", "tier"})
        return bool(words & {"silver", "gold", "tier"}) and bool(re.search(r"night|dues|requir|qualif|eligib", text, re.I))
    if intent == "token_use":
        subjects = wanted - _FACETS - _CONTEXT - {"use", "redeem", "accept", "spend"}
        return subjects <= context and "token" in words and bool(
            re.search(r"\b(accept|participat|redeem|use|spend|pay)\w*", text, re.I))
    if "airport" in wanted:
        subjects = wanted - _FACETS - _CONTEXT - {"arrange", "arranging", "reach", "through", "hotel", "shuttle"}
        return subjects <= context and bool(words & {"airport", "shuttle"})
    if "expire" in wanted:
        subjects = wanted - _FACETS - {"last"}
        return "expire" in words and subjects <= context
    if "dues" in wanted and "mean" in wanted:
        return "dues" in words
    if "deposit" in wanted or ("exchange" in wanted and wanted & {"far", "early", "deadline"}):
        if wanted & {"deadline", "far", "early"}:
            return "deposit" in context and bool(re.search(r"\b\d+\s+(?:days?|weeks?|months?)\b", text, re.I))
        return "deposit" in words
    if "exchange" in wanted:
        return bool(words & {"exchange", "deposit"})
    if "earn" in wanted:
        return "earn" in words
    anchors = wanted - _FACETS - _CONTEXT - {"back"}
    return bool(anchors and anchors <= context and wanted & words)


def policy_query(question: str, intent: Intent) -> str:
    """Expand common member terminology before retrieval as well as during quote selection.
    Including both phrasings lets the same query find formal policies and plain-language guides."""
    question = re.sub(r"\brun out\b", "expire", question, flags=re.I)
    words = re.findall(r"[a-z]+", question.lower())
    expanded = dict.fromkeys(_SYNONYMS[word] for word in words if word in _SYNONYMS
                             and _SYNONYMS[word] in {"fee", "exchange", "purchase", "expire"})
    return " ".join(filter(None, (question, " ".join(expanded), _SEARCH_HINTS.get(intent, ""))))


def _subjects(question: str) -> list[str]:
    """Identify up to two explicitly asked questions.
    Split at a question mark or a conjunction followed by a fresh question word."""
    return re.split(r"(?:[?]\s+(?:and\s+)?|\band\s+)(?=(?:how|what|when|where|which|why|who|can|do|does|is|are)\b)",
                    question, maxsplit=1, flags=re.I)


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
    subjects = [_terms(part) for part in _subjects(question)]
    # A common fact such as "fee" is only comparable if both chunks support the same subject.
    topics: dict[str, set[tuple[int, str]]] = {}
    for hit in hits:
        terms = _terms(hit.section + " " + hit.text)
        topics[hit.chunk_id] = set()
        for index, subject in enumerate(subjects):
            rules = subject & _RULE_WORDS & terms
            if rules and _on_topic(intent, subject, hit.text, hit.section):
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


def _select_quotes(question: str, intent: Intent, candidates: list[Citation], records: list[ToolResult]) -> list[Citation]:
    """Choose one complete quote per distinct question, preferring direct and quantitative answers.
    Skip a second question already covered by the first quote, and break tier ties with account facts."""
    preferred = ""
    for record in records:
        if record.name == "completed_nights":
            preferred = templates.nights_tier(record.result["nights"]).lower()
    if any(record.result.get("dues_current") is False for record in records):
        preferred = "dues"

    selected: list[Citation] = []
    for subject in _subjects(question):
        wanted = _terms(subject)
        if any(_on_topic(intent, wanted, c.quote, c.section) for c in selected):
            continue
        quantity = bool(wanted & {"fee", "refund", "deadline", "many", "much", "early", "far", "expire"}
                        or re.search(r"\bwhen\b", subject, re.I) or (intent == "upgrade" and preferred))
        best = None
        chosen = None
        for citation in candidates:
            if not _on_topic(intent, wanted, citation.quote, citation.section):
                continue
            words = _terms(citation.quote)
            numeric = quantity and bool(re.search(r"\d", citation.quote))
            score = (len(wanted & words) + numeric, numeric, preferred in words)
            if best is None or score > best:
                best, chosen = score, citation
        if chosen is None:
            return []
        selected.append(chosen)
    return selected


def _mock_draft(question: str, evidence: list[Evidence], records: list[ToolResult], intent: Intent) -> dict:
    """Draft from the same authority-filtered passages visible to the provider.
    A weak top match or a question with no supported subject produces empty claims."""
    terms = _terms(policy_query(question, intent))
    candidates = []
    if terms & _terms(evidence[0].text + " " + evidence[0].section):
        for item in evidence:
            for quote in source_sentences(item.text):
                if is_injection_like(quote):
                    log.info("sentence_stripped chunk_id=%s reason=injection_like", item.chunk_id)
                    continue
                candidates.append(Citation(chunk_id=item.chunk_id, doc_title=item.doc_title, section=item.section,
                                           version=item.version, quote=quote))
    selected = _select_quotes(question, intent, candidates, records)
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


def _facts(conn: sqlite3.Connection, turn: _Turn, member_id: str, records: list[ToolResult]) -> str:
    """Run the lookups for one intent and write its deterministic member-facing text.
    The policy route needs no member lookup, and availability only needs a profile for a default region."""
    today = settings.as_of
    intent, region = turn.intent, turn.region
    if intent == "availability":
        if region is None:
            region = _lookup(records, conn, tools.get_profile, member_id=member_id)["home_region"]
        start, end = turn.stay or (today, today + timedelta(days=7))
        resorts = _lookup(records, conn, tools.check_availability, region=region, start=start, end=end)
        return templates.availability(region, start, end, resorts)
    if intent == "upgrade":
        profile = _lookup(records, conn, tools.get_profile, member_id=member_id)
        nights = _lookup(records, conn, tools.completed_nights, member_id=member_id, year=today.year)
        return templates.upgrade(profile["tier"], profile["dues_current"], nights, today.year)
    if intent == "balance":
        wallet = _lookup(records, conn, tools.get_balance, member_id=member_id, as_of=today)
        return templates.balance(**wallet)
    resorts = _lookup(records, conn, tools.find_resorts, region=region, accepts_tokens=True)
    wallet = _lookup(records, conn, tools.get_balance, member_id=member_id, as_of=today)
    return templates.token_use(region, resorts, wallet["balance_rt"])


def _prompt(question: str, member_id: str, records: list[ToolResult], evidence: list[Evidence]) -> str:
    """Format the member's request, allowlisted lookup fields and evidence as delimited data.
    Escape embedded markup so an evidence passage cannot close its own wrapper."""
    request = {"question": question, "member_id": member_id,
               "tools": [record.model_dump(mode="json") for record in records]}
    passages = [f'<evidence id="{escape(item.chunk_id)}">{escape(item.text, quote=False)}</evidence>'
                for item in evidence]
    return _PROMPTS["context"].format(request=escape(json.dumps(request), quote=False), passages="\n".join(passages))


def _model_question(question: str) -> str:
    """Mask introduced names, email addresses, telephone and account numbers before model calls.
    Short member IDs and ISO dates remain available to the router and policy questions."""
    text = re.sub(r"[\w.%+-]+@[\w.-]+\.[a-z]{2,}", "[email]", question, flags=re.I)
    text = re.sub(r"\bM-\d{4}\b|\b\d{4}-\d{2}-\d{2}\b|\+?\(?\d+(?:[(). -]+\d+)*",
                  _mask_number, text, flags=re.I)
    return re.sub(r"\b(my name is|my name's|call me)\s+[^,.;!?\n]+?(?=\s+and\b|[,.;!?\n]|$)",
                  r"\1 [name]", text, flags=re.I)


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
              intent: Intent, question: str) -> _Reply:
    """Decide whether the policy portion can be shown and attach its verified sources.
    Render only kept quotes so uncited prose cannot borrow credibility from an unrelated valid claim."""
    citations, _ = verify_claims(draft.claims, evidence)
    kept = _select_quotes(question, intent, citations, records)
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
        for citation in kept:
            allowed.update(unsupported_numbers(citation.quote, set()))
        if not unsupported_numbers(remaining_text, allowed):
            quotes = dict.fromkeys(citation.quote for citation in kept)
            return _Reply("answered", " ".join(quotes), citations=kept)
        reason = "unsupported_numbers"
    METRICS.incr(f"draft_stripped:{reason}")
    log.warning("draft_stripped reason=%s", reason)
    return _Reply("abstained", templates.abstain(), reason)


def _policy(conn: sqlite3.Connection, question: str, member_id: str, intent: Intent,
            records: list[ToolResult], tracer: Tracer) -> _Reply:
    """Retrieve current policy and draft only when the best hit clears the score floor.
    Limit each passage to keep the prompt compact and give the mock the same visible text as the provider."""
    with tracer.stage("search"):
        hits = search_policies(conn, policy_query(question, intent), k=settings.top_k)
        if not hits or hits[0].score < MIN_SCORE:
            return _Reply("abstained", templates.abstain(), "no_evidence" if not hits else "low_score")
        hits, losers = _authoritative_hits(conn, hits, question, intent)
    # A cut mid-sentence can reverse the meaning. Stop at a complete sentence when trimming.
    evidence = []
    for hit in hits:
        text = hit.text
        if len(text) > 1200:
            end = max((m.end() for m in re.finditer(r"[.!?](?=\s|$)", text) if m.end() <= 1200), default=0)
            text = text[:end]
        evidence.append(hit.model_copy(update={"text": text}))
    try:
        safe_question = _model_question(question)
        draft = _call(tracer, _PROMPTS["answer"], _prompt(safe_question, member_id if records else "", records, evidence),
                      DraftAnswer, lambda: _mock_draft(safe_question, evidence, records, intent))
    except llm_client.LLMError:
        reply = _Reply("handoff", templates.handoff(), "llm_invalid_output")
    else:
        with tracer.stage("verify"):
            reply = _verified(draft, evidence, records, intent, safe_question)
    if losers and reply.reason:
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
            intent = router.label(question)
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
                cache_key = _policy_key(conn, question)
                if cache_key:
                    with tracer.stage("cache"):
                        reply = _recent(_policy_cache, cache_key)
                    if reply:
                        intent = "policy"
                        METRICS.incr("cache_hit:policy")
            if intent is None and not other:
                try:
                    intent = _call(tracer, _PROMPTS["label"], _model_question(question),
                                   Label, lambda: {"intent": "policy"}, model=settings.llm_label_model or None).intent
                except llm_client.LLMError:
                    intent = "policy"
                    cache_key = None  # The fallback must not seed a shared answer.
            intent = intent or "policy"

        region = router.extract_region(question) or (previous.region if previous else None)
        stay = router.extract_stay(question, settings.as_of) or (previous.stay if previous else None)
        turn = _Turn(question, intent, region, stay)
        if other:
            METRICS.incr("refusal:other_member")
            log.info("refusal request_id=%s reason=other_member", tracer.request_id)
            reply = _Reply("abstained", templates.other_member(), "other_member")
        elif intent == "handoff":
            reply = _Reply("handoff", templates.handoff(), "action_request")
        elif intent == "out_of_scope":
            reply = _Reply("abstained", templates.out_of_scope(), "out_of_scope")
        elif reply is None:
            if intent != "policy":
                with tracer.stage("sql"):
                    facts = _facts(conn, turn, member_id, records)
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
                if intent == "policy" and cache_key and reply.status == "answered":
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
