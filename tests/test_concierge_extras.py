"""Exercise session memory and the policy cache through the concierge's public entry point.
Use the real policy index, a temporary read-only member database and the validated mock."""
from __future__ import annotations

import logging
import sqlite3
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from app.agent import concierge, llm_client
from app.config import settings
from app.db import connect, init_db
from app.observability import Metrics
from app.retrieval.ingest import ingest

HOLIDAY = "Is there availability in Hawaii over Thanksgiving 2027?"
REFUND = "What is the current full token refund cancellation window?"
MEMBER = "M-0001"


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    """Build a fresh two-member database and index the versioned policies.
    Isolate the LRUs, metrics and model mode so test order cannot affect traces."""
    monkeypatch.setattr(concierge, "_sessions", OrderedDict())
    monkeypatch.setattr(concierge, "_policy_cache", OrderedDict())
    monkeypatch.setattr(concierge, "_fingerprints", OrderedDict())
    monkeypatch.setattr(concierge, "METRICS", Metrics())
    monkeypatch.setattr(llm_client, "settings", replace(settings, mock_llm=True))
    path = tmp_path / "extras.db"
    with closing(connect(path)) as writer, writer:
        init_db(writer)
        writer.executemany(
            "INSERT INTO members(member_id,name,email,home_region,tier,joined_at,dues_current) "
            "VALUES (?, 'Test', 'test@example.test', ?, 'Member', '2024-01-01', 1)",
            [(MEMBER, "California"), ("M-0002", "Hawaii")],
        )
        ingest(writer, settings.docs_dir)
    with closing(connect(path, readonly=True)) as reader:
        yield reader


def test_followup_overrides_only_the_new_slot(conn: sqlite3.Connection) -> None:
    """Carry the Thanksgiving dates across a region swap and then carry Florida across a date swap.
    Check the actual SQL arguments and ensure the follow-ups use no classifier."""
    concierge.answer(conn, HOLIDAY, MEMBER, "trip")
    region = concierge.answer(conn, "What about Florida?", MEMBER, "trip")
    assert region.tools[0].args == {"region": "Florida", "start": "2027-11-24", "end": "2027-11-28"}
    dates = concierge.answer(conn, "And 2027-03-10 to 2027-03-14?", MEMBER, "trip")
    assert dates.tools[0].args == {"region": "Florida", "start": "2027-03-10", "end": "2027-03-14"}
    assert dates.trace.llm_calls == region.trace.llm_calls == 0
    assert concierge.METRICS.counters["memory_used"] == 2


@pytest.mark.parametrize(("member", "session"), [("M-0002", "trip"), (MEMBER, None), (MEMBER, "separate")])
def test_memory_scope(conn: sqlite3.Connection, member: str, session: str | None) -> None:
    """An elliptical question needs a preceding turn for the same signed-in member and session.
    Exercise colliding session IDs, absent IDs and a different session owned by the same member."""
    concierge.answer(conn, HOLIDAY, MEMBER, "trip" if session else None)
    reply = concierge.answer(conn, "What about Florida?", member, session)
    assert reply.intent == "policy" and reply.tools == []
    assert concierge.METRICS.counters["memory_used"] == 0


def test_session_lru(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Touch the oldest of two sessions before creating a third.
    The untouched session should lose its context while the refreshed one still resolves."""
    monkeypatch.setattr(concierge, "_SESSION_CAPACITY", 2)
    for session in ("old", "idle"):
        concierge.answer(conn, HOLIDAY, MEMBER, session)
    assert concierge.answer(conn, "Florida?", MEMBER, "old").intent == "availability"
    concierge.answer(conn, HOLIDAY, MEMBER, "new")
    assert concierge.answer(conn, "And Colorado?", MEMBER, "old").intent == "availability"
    assert concierge.answer(conn, "And Colorado?", MEMBER, "idle").intent == "policy"
    assert len(concierge._sessions) == 2


def test_new_question_and_refusal(conn: sqlite3.Connection) -> None:
    """Reject another member ID before any reads and let a full new question go to classification.
    The declined turn must never introduce the other member's account into memory."""
    concierge.answer(conn, HOLIDAY, MEMBER, "trip")
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    refused = concierge.answer(conn, "What about M-0002?", MEMBER, "trip")
    assert refused.reason == "other_member" and refused.trace.llm_calls == 0
    assert queries == [] and refused.tools == []
    fresh = concierge.answer(conn, "How can I reach the airport from my hotel?", MEMBER, "trip")
    assert fresh.intent == "policy" and fresh.trace.llm_calls == 2
    assert concierge.METRICS.counters["refusal:other_member"] == 1
    assert concierge.METRICS.counters["memory_used"] == 0


@pytest.mark.parametrize("question", [REFUND, "When do my Resort Tokens run out?"])
def test_policy_hit_skips_both_models(conn: sqlite3.Connection, question: str) -> None:
    """Replay a policy question with different casing, spacing and signed-in member.
    Both explicit and fallback-labelled requests must preserve citations and mock provenance."""
    first = concierge.answer(conn, question, MEMBER)
    again = concierge.answer(conn, "  ".join(question.upper().split()), "M-0002")
    assert again.status == first.status == "answered"
    assert (again.answer, again.citations, again.reason) == (first.answer, first.citations, first.reason)
    assert first.trace.llm_calls >= 1 and again.trace.llm_calls == 0
    assert again.mock and first.mock and again.trace.request_id != first.trace.request_id
    assert set(again.trace.stage_ms) == {"label", "cache"}
    assert concierge.METRICS.counters["cache_hit:policy"] == concierge.METRICS.counters["cache_miss:policy"] == 1
    again.citations[0].quote = "modified by caller"
    assert concierge.answer(conn, question, MEMBER).citations == first.citations


def test_cache_date_and_index(conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Changing the report date must retrieve the other policy version.
    A same-length correction to the indexed text must invalidate the old quote as well."""
    current = concierge.answer(conn, REFUND, MEMBER)
    assert "14 days" in current.answer
    monkeypatch.setattr(concierge, "settings", replace(settings, as_of=date(2026, 3, 1)))
    old = concierge.answer(conn, REFUND, MEMBER)
    assert "30 days" in old.answer and old.trace.llm_calls == 1
    monkeypatch.setattr(concierge, "settings", settings)
    chunk = "cancellation-2.0#standard-refund"
    with closing(connect(tmp_path / "extras.db")) as writer, writer:
        for table in ("chunks", "chunks_fts"):
            writer.execute(f"UPDATE {table} SET text=replace(text, ?, ?) WHERE chunk_id=?",
                           ("14 days", "13 days", chunk))
    corrected = concierge.answer(conn, REFUND, MEMBER)
    assert "13 days" in corrected.answer and corrected.trace.llm_calls == 1
    assert concierge.METRICS.counters["cache_miss:policy"] == 3


@pytest.mark.parametrize("question", ["What's my balance?", HOLIDAY, "Do I qualify for an upgrade?",
                                      "Where can I use my tokens?", "Please cancel my booking"])
def test_member_lookups_and_handoffs_bypass_cache(conn: sqlite3.Connection, question: str) -> None:
    """Repeat questions that use member data, room inventory or an action handoff.
    Each request must take its usual route and leave the shared cache empty."""
    first = concierge.answer(conn, question, MEMBER)
    again = concierge.answer(conn, question, "M-0002")
    assert again.intent == first.intent and again.status == first.status
    assert "cache" not in again.trace.stage_ms and not concierge._policy_cache
    if again.intent == "balance":
        assert again.tools[0].args["member_id"] == "M-0002"


def test_policy_lru(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep two policy answers, refreshing the first before inserting a third.
    A fresh model call on the evicted question distinguishes eviction from a cache hit."""
    monkeypatch.setattr(concierge, "_CACHE_CAPACITY", 2)
    fee = "What is the exchange fee?"
    for question in (REFUND, fee, REFUND, "When do tokens expire?"):
        concierge.answer(conn, question, MEMBER)
    assert concierge.answer(conn, REFUND, MEMBER).trace.llm_calls == 0
    assert concierge.answer(conn, fee, MEMBER).trace.llm_calls == 1
    assert len(concierge._policy_cache) == 2


@pytest.mark.parametrize("failure", [concierge.Label, concierge.DraftAnswer])
def test_model_error_does_not_seed_cache(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
                                         failure: type[BaseModel]) -> None:
    """Fail either the classifier or the answer schema and then retry with a healthy wrapper.
    A recovered response must pay for both calls before it can be reused."""
    complete = llm_client.complete_json

    def fail_one(system: str, user: str, schema: type[BaseModel], mock: Callable[[], dict],
                 model: str | None = None) -> llm_client.LLMResult:
        """Return invalid JSON fields for exactly one schema.
        The real wrapper raises LLMError after Pydantic rejects that result."""
        return complete(system, user, schema, (lambda: {}) if schema is failure else mock, model)

    question = "When do my Resort Tokens run out?"
    monkeypatch.setattr(llm_client, "complete_json", fail_one)
    first = concierge.answer(conn, question, MEMBER)
    assert first.status == ("handoff" if failure is concierge.DraftAnswer else "answered")
    assert not concierge._policy_cache and concierge.METRICS.counters[f"llm_error:{failure.__name__}"] == 1
    monkeypatch.setattr(llm_client, "complete_json", complete)
    assert concierge.answer(conn, question, MEMBER).trace.llm_calls == 2
    assert concierge.answer(conn, question, MEMBER).trace.llm_calls == 0


def test_label_model_override(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Capture the model argument at the sole LLM entry point.
    Only classification gets the configured label model, while drafting uses the wrapper default."""
    calls: list[tuple[str, str | None]] = []
    complete = llm_client.complete_json

    def record(system: str, user: str, schema: type[BaseModel], mock: Callable[[], dict],
               model: str | None = None) -> llm_client.LLMResult:
        """Record the requested model and still exercise normal schema validation.
        Inspect the two calls in order after the request completes."""
        calls.append((schema.__name__, model))
        return complete(system, user, schema, mock, model)

    monkeypatch.setattr(concierge, "settings", replace(settings, llm_label_model="test-label"))
    monkeypatch.setattr(llm_client, "complete_json", record)
    concierge.answer(conn, "When do my Resort Tokens run out?", MEMBER)
    assert calls == [("Label", "test-label"), ("DraftAnswer", None)]


def test_two_claims_answer_distinct_subjects(conn: sqlite3.Connection) -> None:
    """Cite earnings and expiry separately and keep secondary quotes on the member's subject.
    A shared word such as transfer or ahead must not introduce money transfers or booking windows."""
    answer = concierge.answer(conn, "How many tokens do I earn per completed night and when do they expire?", MEMBER)
    assert [c.chunk_id for c in answer.citations] == ["loyalty-1.0#earning-tokens", "tokens-1.0#expiry"]
    assert answer.answer == " ".join(c.quote for c in answer.citations)
    airport = concierge.answer(conn, "How can I arrange an airport transfer through the resort?", MEMBER)
    assert len(airport.citations) == 1 and airport.citations[0].chunk_id.startswith("airport-faq-")
    exchange = concierge.answer(conn, "How far ahead must I put my week in to swap it?", MEMBER)
    assert len(exchange.citations) == 1 and exchange.citations[0].chunk_id.startswith("exchange-")


@pytest.mark.parametrize("question", ["Is there a fee to park overnight?", "How much does parking cost in RT?",
                                      "Is there a fee for storing my luggage?"])
def test_unsupported_fee_retries_without_cache(conn: sqlite3.Connection, question: str) -> None:
    """A price in an exchange policy cannot establish a fee for another activity.
    A repeated abstention must search again and leave the answer cache empty."""
    for _ in range(2):
        reply = concierge.answer(conn, question, MEMBER)
        assert reply.status == "abstained" and reply.citations == []
        assert "search" in reply.trace.stage_ms and not concierge._policy_cache
    assert concierge.METRICS.counters["cache_hit:policy"] == 0


def test_purchase_refund_only(conn: sqlite3.Connection) -> None:
    """Answer the purchase refund question from token terms.
    Neither the amount nor the deadline for a cancelled stay belongs in this answer."""
    reply = concierge.answer(conn, "Can I get a refund on tokens I purchased?", MEMBER)
    assert reply.status == "answered" and len(reply.citations) == 1
    assert reply.citations[0].chunk_id == "tokens-1.0#buying-tokens"
    assert reply.answer == "Unused purchased tokens can be refunded within 7 days of purchase."


def test_extra_provider_quote_is_stripped(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """A model can return two genuine sentences about different kinds of refund.
    Keep the purchase rule and continue checking every number outside the discarded stay sentence."""
    purchase = {"chunk_id": "tokens-1.0#buying-tokens",
                "quote": "Unused purchased tokens can be refunded within 7 days of purchase."}
    stay = {"chunk_id": "cancellation-2.0#standard-refund",
            "quote": "Members receive a full refund of tokens if they cancel at least 14 days before check-in."}
    draft = {"answer": stay["quote"] + " " + purchase["quote"], "claims": [stay, purchase]}
    monkeypatch.setattr(concierge, "_mock_draft", lambda *args: draft)
    reply = concierge.answer(conn, "Can I get a refund on tokens I purchased?", MEMBER)
    assert reply.status == "answered" and reply.answer == purchase["quote"] and len(reply.citations) == 1
    draft["answer"] += " A refund takes 999 days."
    rejected = concierge.answer(conn, "Can I get a refund on tokens I bought?", MEMBER)
    assert rejected.status == "abstained" and rejected.reason == "unsupported_numbers"


def test_exchange_price_paraphrase(conn: sqlite3.Connection) -> None:
    """Everyday price and exchange synonyms must find the formal fee schedule.
    Check the exact quote so a generic week-deposit answer cannot pass."""
    reply = concierge.answer(conn, "What is the price for swapping my week?", MEMBER)
    assert reply.status == "answered" and reply.answer == "Each exchange costs 40 RT."
    assert [c.chunk_id for c in reply.citations] == ["exchange-1.0#exchange-fee"]


@pytest.mark.parametrize("question", ["What is the deadline to deposit my week for a partner exchange?",
                                     "Can I deposit my week for exchange up to 30 days before my stay?"])
def test_authority_conflict(conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture,
                            monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    """Inspect what the model receives when a guide disagrees with the in-force formal policy.
    A second draft deliberately cites the excluded guide to exercise the verifier independently."""
    loser = "quick-guide-1.0#partner-exchange"
    prompts: list[str] = []
    complete = llm_client.complete_json

    def capture(system: str, user: str, schema: type[BaseModel], mock: Callable[[], dict]) -> llm_client.LLMResult:
        """Capture the draft prompt and send it through the usual mock.
        The assertion can then check the excluded passage never reached the provider boundary."""
        prompts.append(user)
        return complete(system, user, schema, mock)

    monkeypatch.setattr(llm_client, "complete_json", capture)
    with caplog.at_level(logging.INFO, logger=concierge.__name__):
        reply = concierge.answer(conn, question, MEMBER)
    assert reply.status == "answered" and reply.reason is None and "60 days" in reply.answer
    assert [c.chunk_id for c in reply.citations] == ["exchange-1.0#depositing-a-week"]
    assert len(prompts) == 1 and loser not in prompts[0]
    assert "30 days" not in prompts[0].split("</request>", 1)[1] and "30 days" not in reply.answer
    assert loser in caplog.text and concierge.METRICS.counters["conflict_flagged"] == 1
    assert concierge.METRICS.counters[f"conflict_flagged:{loser}"] == 1

    stale = "You can deposit your week for exchange up to 30 days before your stay."
    monkeypatch.setattr(concierge, "_mock_draft", lambda *args: {
        "answer": stale, "claims": [{"chunk_id": loser, "quote": stale}]})
    refused = concierge.answer(conn, "Please, " + question, MEMBER)
    assert refused.status == "abstained" and not refused.citations and loser in refused.reason


@pytest.mark.parametrize(("days", "chunk", "fact"), [(2, "late-cancellation", "50%"),
                                                   (14, "standard-refund", "full refund"),
                                                   (20, "standard-refund", "full refund")])
def test_cancellation_band(conn: sqlite3.Connection, days: int, chunk: str, fact: str) -> None:
    """Check both refund bands and the inclusive boundary against indexed policy.
    When both bands are retrieved, the one whose cutoff fits the stated days must win."""
    reply = concierge.answer(conn, f"What's the refund if I cancel {days} days before check-in?", MEMBER)
    assert reply.status == "answered" and fact in reply.answer
    assert [c.chunk_id for c in reply.citations] == [f"cancellation-2.0#{chunk}"]


def test_cache_hit_skips_index_scan(conn: sqlite3.Connection, tmp_path: Path) -> None:
    """A second database connection must reuse the index digest and verified reply.
    Inspect actual SQL on cold and warm paths to catch an accidental full index read."""
    cold: list[str] = []
    conn.set_trace_callback(cold.append)
    first = concierge.answer(conn, REFUND, MEMBER)
    assert any("FROM chunks ORDER BY chunk_id" in query for query in cold)
    warm: list[str] = []
    with closing(connect(tmp_path / "extras.db", readonly=True)) as other:
        other.set_trace_callback(warm.append)
        again = concierge.answer(other, REFUND, MEMBER)
    assert again.answer == first.answer and again.mock and again.trace.llm_calls == 0
    assert all("chunks" not in query.lower() for query in warm)


def test_private_numbers_masked_at_model_boundary(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check both label and draft prompts for phone, account and card-like digits.
    The pseudonymous member ID and ordinary policy dates must survive masking."""
    prompts: list[str] = []
    complete = llm_client.complete_json

    def capture(system: str, user: str, schema: type[BaseModel], mock: Callable[[], dict]) -> llm_client.LLMResult:
        """Save each free-text prompt while exercising the real mock wrapper.
        Both model calls should see identical redaction of the member's free text."""
        prompts.append(user)
        return complete(system, user, schema, mock)

    monkeypatch.setattr(llm_client, "complete_json", capture)
    private = ["+91 98765 43210", "(415) 555-0123", "555-0177", "123456789", "4111 1111 1111 1111"]
    question = "How do I reach the airport? M-0001 on 2026-12-01, " + ", ".join(private)
    concierge.answer(conn, question, MEMBER)
    assert len(prompts) == 2
    for prompt in prompts:
        assert "M-0001" in prompt and "2026-12-01" in prompt
        assert all(value not in prompt for value in private)
        assert prompt.count("[number]") == len(private)


@pytest.mark.parametrize("ending", ["Thanks, Priya", "Thank you, Priya Rao", "Regards, Priya", "Cheers Priya", "Best,\nPriya"])
def test_private_signoff_masked_at_model_boundary(conn: sqlite3.Connection, ending: str) -> None:
    """Capture model prompts for common sign-offs with and without a comma.
    The name must be masked and the underlying policy question must still get an answer."""
    with patch.object(llm_client, "complete_json", wraps=llm_client.complete_json) as calls:
        reply = concierge.answer(conn, f"What is the refund window? {ending}", MEMBER)
    assert reply.status == "answered" and len(calls.call_args_list) == 1
    system, user = calls.call_args.args[:2]
    assert "Priya" not in system + user and "[name]" in user


@pytest.mark.parametrize(("question", "expected"), [
    ("Will my RT eventually expire?", "365 days"),
    ("If I cancel a reservation, how early can I get my money back?", "14 days"),
    ("Can my unused token purchase be reimbursed?", "7 days"),
    ("Do I earn tokens for buying breakfast?", None),
    ("What's the deadline for a ski deposit?", None),
    ("How long before the spa credits expire?", None),
    ("How long does an exchange take?", None),
    ("Is an overnight parking pass available?", None),
])
def test_rule_applies_to_the_requested_subject(conn: sqlite3.Connection, question: str, expected: str | None) -> None:
    """Exercise paraphrases and unrelated activities that share a rule word.
    A price, expiry or deadline for a different activity must not support a claim."""
    reply = concierge.answer(conn, question, MEMBER)
    if expected is None:
        assert reply.status == "abstained" and not reply.citations
    else:
        assert reply.status == "answered" and expected in reply.citations[0].quote


def test_contact_clause_has_no_search_terms(conn: sqlite3.Connection) -> None:
    """Mask a contact clause before routing, search and verification.
    A routing keyword embedded in an email and the phone label must not change a refund request."""
    plain = "What's the refund window?"
    question = "My email is balance@example.test and my phone is 415-555-0199, " + plain
    assert concierge.policy_query(question, "policy") == concierge.policy_query(plain, "policy")
    reply = concierge.answer(conn, question, MEMBER)
    assert reply.intent == "policy" and reply.status == "answered" and "14 days" in reply.answer


@pytest.mark.parametrize(("question", "chunks", "missing"), [
    ("How often does the airport shuttle run and what does an exchange cost?", ["exchange-1.0#exchange-fee"], "first"),
    ("When is check-in and what is the cost to park?", ["reservations-1.0#arrival-and-departure"], "second"),
    ("What does an exchange cost and how can I arrange an airport transfer?",
     ["exchange-1.0#exchange-fee", "airport-faq-1.0#arranging-a-transfer"], None),
    ("What is the parking fee and how often does the shuttle run?", [], None),
])
def test_each_question_needs_its_own_evidence(conn: sqlite3.Connection, question: str,
                                               chunks: list[str], missing: str | None) -> None:
    """Search and verify two different subjects through the actual policy index.
    A partial answer identifies the missing part and stays out of the shared answer cache."""
    reply = concierge.answer(conn, question, MEMBER)
    assert [c.chunk_id for c in reply.citations] == chunks
    assert reply.status == ("answered" if chunks else "abstained")
    if missing:
        assert f"couldn't verify the {missing} part" in reply.answer and reply.reason == "partial_evidence"
    assert bool(concierge._policy_cache) == bool(chunks and not missing)
