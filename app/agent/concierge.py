# Route one member question through authorised lookups, policy search and quote verification.
"""answer() is the request entry point. Only the executed stages appear on its trace."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from html import escape
from pathlib import Path
from typing import Any, TypeVar, cast

import yaml
from pydantic import BaseModel

from app.agent import llm_client, router, templates, tools
from app.agent.verify import Claim, is_injection_like, unsupported_numbers, verify_claims
from app.config import settings
from app.observability import Tracer
from app.retrieval.search import search_policies
from app.schemas import AskResponse, Citation, Evidence, Intent, Status, ToolResult

log = logging.getLogger(__name__)
_PROMPTS = yaml.safe_load(Path(__file__).with_name("prompts.yaml").read_text(encoding="utf-8"))
# On the synthetic docs, generic "members" and "resort" scored below 0.000002.
# "credits", "refund" and "airport" scored above 2.4. This floor rejects generic-only matches.
MIN_SCORE = 0.01
# Our code knows which rule an intent needs, so it adds those words to the search. Without this,
# "Do I qualify for an upgrade?" finds the upgrade-timing section, not the 8/20-night tier rule.
_SEARCH_HINTS = {"upgrade": "Silver Gold status completed nights", "token_use": "accept Resort Tokens"}
_STOP = set("""a about all am an and any are as at be before by can could do does for from get gri
    have how i if in is it me member members membership my of on or our please policy policies
    programme guide rule rules resort resorts s
    that the their them they there these this to what when where which who will with would you your
    coral cove palm bay lava ridge maui oahu big island hawaiian""".split())
_STOP.update(" ".join(router.REGIONS).lower().split())
_SYNONYMS = {"qualify": "tier", "upgrade": "tier", "upgrades": "tier", "status": "tier",
             "tiers": "tier", "tokens": "token", "rt": "token", "refunds": "refund", "cancellation": "cancel",
             "redeeming": "redeem", "redemption": "redeem", "redemptions": "redeem",
             "credited": "credit", "credits": "credit", "disappear": "expire", "swap": "exchange",
             "costs": "fee", "cost": "fee", "fees": "fee"}
_Model = TypeVar("_Model", bound=BaseModel)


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


def _call(tracer: Tracer, system: str, user: str, schema: type[_Model], mock: Callable[[], dict]) -> _Model:
    """Time and count a single validated JSON call, including a failed attempt.
    The wrapper exposes no usage on error, so the trace records zero known tokens for that attempt."""
    with tracer.stage("llm"):
        try:
            result = llm_client.complete_json(system, user, schema, mock)
        except llm_client.LLMError:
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
    words = re.findall(r"[a-z]+", text.casefold())
    return {_SYNONYMS.get(word, word) for word in words if word not in _STOP}


def _on_topic(intent: Intent, question: str, text: str) -> bool:
    """Keep policy text on the subject of lookups and commonly confused policy questions.
    For example, a booking window or a refund for a token purchase cannot establish a stay refund deadline."""
    words = _terms(text)
    if intent == "upgrade":
        return bool(words & {"silver", "gold", "tier"}) and bool(re.search(r"night|dues|requir|qualif|eligib", text, re.I))
    if intent == "token_use":
        return "token" in words and bool(re.search(r"\b(accept|participat|redeem|use|spend|pay)\w*", text, re.I))
    subject = _terms(question)
    if "refund" in subject:
        if "purchas" in text.lower() and not re.search(r"purchas|bought|buy", question, re.I):
            return False
        return bool(re.search(r"refund|forfeit", text, re.I))
    if {"exchange", "fee"} <= subject:
        return {"exchange", "fee"} <= words
    return True


def policy_query(question: str, intent: Intent) -> str:
    """Build the policy search text: the question plus the rule words its intent needs.
    Also used by the release gate, so retrieval is measured exactly as the concierge searches."""
    return f"{question} {_SEARCH_HINTS.get(intent, '')}".strip()


def _mock_draft(question: str, evidence: list[Evidence], records: list[ToolResult], intent: Intent) -> dict:
    """Select the safe sentence with the most question-term overlap, in retrieval order on ties.
    A tier computed by the lookup breaks same-score ties between Silver and Gold rules."""
    terms = _terms(question)
    empty = {"answer": "", "claims": []}
    if not terms.intersection(_terms(evidence[0].text)):
        return empty
    preferred = ""
    for record in records:
        if record.name == "completed_nights":
            preferred = templates.nights_tier(record.result["nights"]).lower()
    if any(record.result.get("dues_current") is False for record in records):
        preferred = "dues"
    best = (0, False)
    chosen = empty
    for item in evidence:
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", item.text.strip()):
            if is_injection_like(sentence):
                log.info("sentence_stripped chunk_id=%s reason=injection_like", item.chunk_id)
                continue
            words = _terms(sentence)
            overlap = len(terms & words)
            score = (overlap, preferred in words)
            if overlap and score > best and _on_topic(intent, question, sentence):
                best = score
                chosen = {"answer": sentence, "claims": [{"chunk_id": item.chunk_id, "quote": sentence}]}
    return chosen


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


def _facts(conn: sqlite3.Connection, intent: Intent, question: str, member_id: str, records: list[ToolResult]) -> str:
    """Run the lookups for one intent and write its deterministic member-facing text.
    The policy route needs no member lookup, and availability only needs a profile for a default region."""
    today = settings.as_of
    region = router.extract_region(question)
    if intent == "availability":
        if region is None:
            region = _lookup(records, conn, tools.get_profile, member_id=member_id)["home_region"]
        start, end = router.extract_stay(question, today) or (today, today + timedelta(days=7))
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
    """Mask email addresses and explicit name introductions in free-text questions sent to a model.
    Member-table names and emails are already excluded by the lookup projections."""
    text = re.sub(r"[\w.%+-]+@[\w.-]+\.[a-z]{2,}", "[email]", question, flags=re.I)
    return re.sub(r"\b(my name is|my name's|call me)\s+[^,.;!?\n]+?(?=\s+and\b|[,.;!?\n]|$)",
                  r"\1 [name]", text, flags=re.I)


def _verified(draft: DraftAnswer, evidence: list[Evidence], records: list[ToolResult],
              intent: Intent, question: str) -> _Reply:
    """Decide whether the policy portion can be shown and attach its verified sources.
    Render only kept quotes so uncited prose cannot borrow credibility from an unrelated valid claim."""
    citations, _ = verify_claims(draft.claims, evidence)
    kept = []
    for citation in citations:
        if _on_topic(intent, question, citation.quote):
            kept.append(citation)
        else:
            log.warning("claim_stripped chunk_id=%s reason=off_topic", citation.chunk_id)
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
        if not unsupported_numbers(draft.answer, allowed):
            quotes = dict.fromkeys(citation.quote for citation in kept)
            return _Reply("answered", " ".join(quotes), citations=kept)
        reason = "unsupported_numbers"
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
    # A cut mid-sentence can reverse the meaning. Stop at a complete sentence when trimming.
    evidence = []
    for hit in hits:
        text = hit.text
        if len(text) > 1200:
            end = max((m.end() for m in re.finditer(r"[.!?](?=\s|$)|\n", text) if m.end() <= 1200), default=0)
            text = text[:end]
        evidence.append(hit.model_copy(update={"text": text}))
    try:
        safe_question = _model_question(question)
        draft = _call(tracer, _PROMPTS["answer"], _prompt(safe_question, member_id, records, evidence),
                      # The mock reads the same text the search used, so an upgrade question prefers the
                      # "8 completed nights" tier rule over a generic dues sentence.
                      DraftAnswer, lambda: _mock_draft(policy_query(safe_question, intent), evidence, records, intent))
    except llm_client.LLMError:
        return _Reply("handoff", templates.handoff(), "llm_invalid_output")
    with tracer.stage("verify"):
        return _verified(draft, hits, records, intent, question)


def answer(conn: sqlite3.Connection, question: str, member_id: str) -> AskResponse:
    """Answer a signed-in member's question using a caller-supplied read-only connection.
    Finish one trace on every path, including refusals and requests needing human review."""
    tracer = Tracer()
    records: list[ToolResult] = []
    facts = ""
    reply = None
    try:
        with tracer.stage("label"):
            intent = router.label(question)
            other = router.other_member_id(question, member_id)
            if intent is None and not other:
                try:
                    intent = _call(tracer, _PROMPTS["label"], _model_question(question),
                                   Label, lambda: {"intent": "policy"}).intent
                except llm_client.LLMError:
                    intent = "policy"
            intent = intent or "policy"
        if other:
            log.info("refusal request_id=%s reason=other_member", tracer.request_id)
            reply = _Reply("abstained", templates.other_member(), "other_member")
        elif intent == "handoff":
            reply = _Reply("handoff", templates.handoff(), "action_request")
        elif intent == "out_of_scope":
            reply = _Reply("abstained", templates.out_of_scope(), "out_of_scope")
        else:
            if intent != "policy":
                with tracer.stage("sql"):
                    facts = _facts(conn, intent, question, member_id, records)
            if intent in {"balance", "availability"}:
                reply = _Reply("answered", facts)
                facts = ""
            else:
                reply = _policy(conn, question, member_id, intent, records, tracer)
    except tools.MemberNotFound:
        reply = _Reply("abstained", "I couldn't find your signed-in member account.", "member_not_found")
    except sqlite3.OperationalError:
        log.exception("lookup_failed request_id=%s", tracer.request_id)
        reply = _Reply("handoff", templates.handoff(), "lookup_unavailable")
    finally:
        trace = tracer.finish(reply.status if reply else "error")
    return AskResponse(status=reply.status, answer="\n\n".join(filter(None, (facts, reply.text))),
                       intent=intent, reason=reply.reason, citations=reply.citations, tools=records,
                       mock=llm_client.settings.mock_llm and trace.llm_calls > 0, trace=trace)
