"""Event analysis, basic fields: which events qualify, the stored answer, the cost guards and
claiming."""

import asyncio
import json
import uuid
from datetime import date

import httpx
import pytest

from app import config
from app.services import enrich, ops, product, quality
from app.services.store import EVENT, AnalysisRow, ClaimRow, EventRecord, MemoryStore

T0 = 1_795_000_000_000
DAY = enrich.utc_day(T0)


def _luna(country="US", region="California", label="positive", score=0.5,
          summary="Acme bought Beta on 1 Nov.", locality="San Jose", site=None,
          place_kind="organization"):
    return {"summary": summary, "sentiment": {"label": label, "score": score},
            "country": country, "region": region, "locality": locality, "site": site,
            "place_kind": place_kind}


class Fake:
    """OpenRouter on a mock transport: records each request and answers per path."""

    def __init__(self):
        self.sent = []
        self.luna = _luna()
        self.fail = {}
        self.cost = {"completions": 0.0002, "embeddings": 0.0000001}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        path = request.url.path.rsplit("/", 1)[-1]
        self.sent.append((path, body))
        if path in self.fail:
            return httpx.Response(self.fail[path][0], text=self.fail[path][1])
        usage = {"cost": self.cost[path]}
        if path == "completions":
            return httpx.Response(200, json={"choices": [{"message": {
                "content": json.dumps(self.luna)}}], "usage": usage})
        return httpx.Response(200, json={"data": [{"embedding": [0.01] * 384}],
                                         "usage": usage})

    def router(self) -> enrich.Router:
        return enrich.Router("k", "https://router.test/api", 5,
                             transport=httpx.MockTransport(self.handler))

    def calls(self, path):
        return [b for p, b in self.sent if p == path]


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(config, "ENRICH_KEY", "test-enrich-key")

    async def read(url, received_ms):
        return url, "Acme Inc. bought Beta Systems in California.", None
    monkeypatch.setattr(enrich, "_read", read)
    return Fake()


async def _event(store, confidence="reported", first_claim=True, publish_ms=T0 - 60_000,
                 hold=None, coldkey="ck1") -> EventRecord:
    ev = await store.add_event(EventRecord(
        event_type="merger_acquisition", category="finance", event_date=date(2026, 11, 1),
        fingerprint=uuid.uuid4().hex, headline="Acme Inc. and Beta Systems: acquisition",
        confidence=confidence, publish_ms=publish_ms, hold=hold))
    row = await store.create_claim(ClaimRow(
        hotkey="hk1", signature="s", nonce=uuid.uuid4().hex, signed_at=T0 // 1000,
        body_hash=uuid.uuid4().hex, body="{}", received_ms=T0 - 120_000, bucket=0,
        kind="event", category="finance", event_type="merger_acquisition", payload={},
        source_url="https://news.example/a", event_id=ev.id, coldkey=coldkey,
        route="event" if first_claim else "scoop", status="verified"))
    if first_claim:
        await store.update_event(ev.id, first_claim_id=row.id)
    return await store.get_event(ev.id)


def ev_rows(store):
    return {i: r for (k, i), r in store.analysis_rows.items() if k == EVENT}



async def _run(store, fake, now=T0):
    return await enrich.run_once(store, fake.router(), enrich.Spend(store), now)


def test_off_by_default():
    assert config.ENRICH_KEY == "" and not enrich.enabled()


async def test_off_raises_no_alarm_and_calls_nothing():
    store = MemoryStore()
    await store.add_analysis_spend(DAY, "event", 99.0)
    assert await ops._enrich_spend(store, T0) == []


async def test_which_events_qualify(on, monkeypatch):
    store = MemoryStore()
    standing = {"good": (0.85, 40), "poor": (0.4, 40), "few": (1.0, 19)}

    async def of(store, owner):
        return standing[owner]
    monkeypatch.setattr(quality, "pay_standing_of", of)
    confirmed = await _event(store, "confirmed")
    reported = await _event(store, "reported")
    good = await _event(store, "unverified", first_claim=False, coldkey="good")
    poor = await _event(store, "unverified", first_claim=False, coldkey="poor")
    few = await _event(store, "unverified", first_claim=False, coldkey="few")
    labelled = await _event(store, "unverified")
    line = await _event(store, "line")
    held = await _event(store, "reported", hold="person")
    old = await _event(store, "reported", publish_ms=T0 - 30 * 3_600_000)
    unpublished = await _event(store, "reported", publish_ms=T0 + 60_000)

    assert await enrich.discover(store, T0) == (3, 2)
    rows = ev_rows(store)
    assert {i for i, r in rows.items() if r.status == "pending"} == {
        confirmed.id, reported.id, good.id}
    assert rows[poor.id].status == rows[few.id].status == "skipped"
    for ev in (labelled, line, held, old, unpublished):
        assert ev.id not in rows
    assert await enrich.discover(store, T0) == (0, 0)

    await store.update_event(poor.id, confidence="confirmed")
    await enrich.discover(store, T0 + 1)
    assert ev_rows(store)[poor.id].status == "pending"


async def _decided(store, coldkey, n, junk=False):
    status, reason = ("rejected", "judge_reject") if junk else ("settled", None)
    for _ in range(n):
        await store.create_claim(ClaimRow(
            hotkey="hk1", signature="s", nonce=uuid.uuid4().hex, signed_at=T0 // 1000,
            body_hash=uuid.uuid4().hex, body="{}", received_ms=T0 - 120_000, bucket=0,
            kind="event", category="finance", event_type="merger_acquisition", payload={},
            source_url="https://news.example/a", coldkey=coldkey, route="event",
            status=status, reason=reason, judged_ms=T0 - 110_000, decided_ms=T0 - 100_000))


async def test_new_coldkey_scoop_does_not_qualify_until_judged(on, monkeypatch):
    monkeypatch.setattr(quality, "_now_ms", lambda: T0)
    monkeypatch.setitem(quality.EVENT_LANE, "BUDGET_FROM_MS", 0)
    store = MemoryStore()
    ev = await _event(store, "unverified", first_claim=False, coldkey="fresh")
    quality.reset()
    assert await quality.pay_standing_of(store, "fresh") == (pytest.approx(0.8), 0)
    assert not await enrich.qualifies(store, ev, "fresh")
    await _decided(store, "fresh", config.ENRICH["SCOOP_MIN_JUDGED"])
    quality.reset()
    mult, judged = await quality.pay_standing_of(store, "fresh")
    assert judged == config.ENRICH["SCOOP_MIN_JUDGED"] and mult >= 0.8
    assert await enrich.qualifies(store, ev, "fresh")
    await _decided(store, "fresh", 30, junk=True)
    quality.reset()
    assert not await enrich.qualifies(store, ev, "fresh")
    quality.reset()


@pytest.mark.parametrize("country,region,want", [
    ("US", "California", ("US", "California")),
    ("fj", "Central", ("FJ", "Central")),
    (None, "Singapore", (None, None)),
])
def test_parse_keeps_the_place_as_given(country, region, want):
    got = enrich.parse(_luna(country=country, region=region))
    assert (got["country"], got["region"]) == want
    assert got["summary"] == "Acme bought Beta on 1 Nov." and got["sentiment"] == "positive"


def test_parse_keeps_a_place_only_with_a_country():
    got = enrich.parse(_luna(locality="  San   Jose ", site="Port of Oakland", place_kind="event"))
    assert (got["locality"], got["site"], got["place_kind"]) == (
        "San Jose", "Port of Oakland", "event")
    got = enrich.parse(_luna(country=None))
    assert (got["locality"], got["site"], got["place_kind"]) == (None, None, None)
    assert enrich.parse(_luna(locality=7, place_kind="city"))["locality"] is None
    assert enrich.parse(_luna(place_kind="city"))["place_kind"] is None


def test_parties_keep_a_known_role_its_side_and_a_place_only_under_a_country():
    got = enrich.parties([
        {"name": " Acme  Inc ", "role": "acquirer", "country": "us", "region": "Ohio",
         "locality": "Akron"},
        {"name": "Beta GmbH", "role": "buyer", "country": None, "region": "Bavaria"},
        {"name": "acme inc", "role": "target"}, "junk", {"role": "partner"}])
    assert got == [
        {"name": "Acme Inc", "role": "acquirer", "side": "from", "country": "US",
         "region": "Ohio", "locality": "Akron"},
        {"name": "Beta GmbH", "role": "party", "side": "peer", "country": None,
         "region": None, "locality": None}]
    assert enrich.parties([{"name": "Acme", "role": "target"}]) is None
    many = [{"name": f"P{i}", "role": "partner"} for i in range(9)]
    assert len(enrich.parties(many)) == enrich.PARTIES_MAX
    assert enrich.parse({**_luna(), "parties": many})["parties"][0]["side"] == "peer"


def test_prompt_nulls_country_for_several_countries():
    assert "two or more countries" in enrich.SYSTEM and "not where the" in enrich.SYSTEM


def test_parse_drops_malformed_fields():
    got = enrich.parse({"summary": "  A  b ", "sentiment": {"label": "great", "score": 9},
                        "country": "USA", "region": "Ohio", "locality": "Akron",
                        "site": "Plant 2", "place_kind": "event"})
    assert got == {"summary": "A b", "sentiment": None, "score": None, "country": None,
                   "region": None, "locality": None, "site": None, "place_kind": None,
                   "parties": None}
    assert enrich.parse({"sentiment": {"label": "negative", "score": -3}})["score"] == -1.0


async def test_enriches_an_event_with_pinned_capped_requests(on):
    store = MemoryStore()
    ev = await _event(store, "confirmed")
    await enrich.discover(store, T0)
    assert await _run(store, on) == 1

    row = await store.get_analysis(EVENT, ev.id)
    assert (row.status, row.summary, row.sentiment, row.sentiment_score, row.country,
            row.region, row.confidence) == (
        "done", "Acme bought Beta on 1 Nov.", "positive", 0.5, "US", "California", "confirmed")
    assert len(store.embeddings[ev.id]) == 384
    assert row.cost_usd == pytest.approx(0.0002001)
    assert await store.analysis_spend(DAY, "event") == pytest.approx(0.0002001)

    (chat,), (emb,) = (on.calls(p) for p in ("completions", "embeddings"))
    assert {p for p, _ in on.sent} == {"completions", "embeddings"}
    s = config.ENRICH
    assert chat["model"] == "openai/gpt-6-luna" and chat["reasoning"] == {"effort": "minimal"}
    assert chat["provider"] == {"allow_fallbacks": False, "max_price": {
        "prompt": s["MAX_PROMPT"], "completion": s["MAX_COMPLETION"]}}
    assert emb["provider"]["max_price"] == {"prompt": s["EMBED_MAX_PROMPT"]}
    assert product.enrichment_json(row) == {
        "summary": "Acme bought Beta on 1 Nov.", "sentiment": {"label": "positive", "score": 0.5},
        "country": "US", "region": "California", "locality": "San Jose", "site": None,
        "place_kind": "organization", "parties": None}

    assert await _run(store, on) == 0
    assert len(on.calls("completions")) == 1


async def test_event_keeps_its_page_language(on):
    """APP-681: every analysed event carries the page's detected language."""
    store = MemoryStore()
    ev = await _event(store, "confirmed")
    await enrich.discover(store, T0)
    assert await _run(store, on) == 1
    row = await store.get_analysis(EVENT, ev.id)
    assert row.status == "done" and row.market["detected_language"] == "en"
    assert await store.event_languages([ev.id]) == {ev.id: "en"}


async def test_null_country_is_stored_as_null(on):
    store = MemoryStore()
    ev = await _event(store)
    on.luna = _luna(country=None, region=None, label="negative", score=-0.6)
    await enrich.discover(store, T0)
    await _run(store, on)
    row = await store.get_analysis(EVENT, ev.id)
    assert (row.summary, row.country, row.region, row.sentiment, row.sentiment_score) == (
        "Acme bought Beta on 1 Nov.", None, None, "negative", -0.6)
    assert product.enrichment_json(row)["country"] is None


async def test_price_refusal_waits_and_keeps_its_attempts(on, monkeypatch):
    monkeypatch.setitem(config.ENRICH, "MAX_ATTEMPTS", 1)
    store = MemoryStore()
    ev = await _event(store)
    on.fail["completions"] = (404, '{"error":{"message":"No endpoints found that satisfy the '
                                    'max price for this request"}}')
    await enrich.discover(store, T0)
    for n in range(3):
        await _run(store, on, T0 + n * enrich.REFUSED_WAIT_S * 1000)
        row = ev_rows(store)[ev.id]
        assert (row.status, row.attempts) == ("pending", 0)
        assert row.run_ms == T0 + (n + 1) * enrich.REFUSED_WAIT_S * 1000
        assert "HTTP 404" in row.error
    assert await _run(store, on, row.run_ms - 1000) == 0

    del on.fail["completions"]
    await _run(store, on, row.run_ms)
    assert ev_rows(store)[ev.id].status == "done" and ev.id in store.embeddings


async def test_an_hour_of_refusals_raises_one_alarm(on, monkeypatch):
    errors = []
    monkeypatch.setattr(enrich.logger, "error", errors.append)
    store = MemoryStore()
    spend, router = enrich.Spend(store), on.router()
    ev = await _event(store)
    on.fail["completions"] = (402, '{"error":{"message":"Insufficient credits"}}')
    await enrich.discover(store, T0)
    for n in range(4):
        await enrich.run_once(store, router, spend, T0 + n * enrich.REFUSED_WAIT_S * 1000)
    assert len(errors) == 1
    assert errors[0].startswith("[ALARM] enrich_refused: every call refused for 60 min")
    del on.fail["completions"]
    await enrich.run_once(store, router, spend, T0 + 4 * enrich.REFUSED_WAIT_S * 1000)
    assert ev_rows(store)[ev.id].status == "done" and spend._refused_since is None


async def test_failed_call_is_retried_later_then_fails(on, monkeypatch):
    monkeypatch.setitem(config.ENRICH, "MAX_ATTEMPTS", 2)
    store = MemoryStore()
    ev = await _event(store)
    on.fail["completions"] = (500, "server error")
    await enrich.discover(store, T0)
    await _run(store, on)
    row = ev_rows(store)[ev.id]
    assert (row.status, row.attempts) == ("pending", 1)
    assert row.run_ms == T0 + int(config.ENRICH["RETRY_S"] * 1000)
    assert "HTTP 500" in row.error

    await _run(store, on, row.run_ms)
    row = ev_rows(store)[ev.id]
    assert (row.status, row.attempts) == ("failed", 2)
    assert ev.id not in store.embeddings


async def test_embedding_failure_on_the_last_attempt_keeps_the_answer(on, monkeypatch):
    monkeypatch.setitem(config.ENRICH, "MAX_ATTEMPTS", 1)
    store = MemoryStore()
    ev = await _event(store)
    on.fail["embeddings"] = (502, "bad gateway")
    await enrich.discover(store, T0)
    await _run(store, on)
    row = await store.get_analysis(EVENT, ev.id)
    assert (row.status, row.summary, row.country, row.sentiment) == (
        "done", "Acme bought Beta on 1 Nov.", "US", "positive")
    assert "HTTP 502" in row.error and ev.id not in store.embeddings


async def test_daily_cap_pauses_and_alarms(on, monkeypatch):
    store = MemoryStore()
    await _event(store)
    await enrich.discover(store, T0)
    await store.add_analysis_spend(DAY, "event", config.ENRICH["DAILY_USD"])
    spend = enrich.Spend(store)
    errors = []
    monkeypatch.setattr(enrich.logger, "error", errors.append)
    assert await enrich.run_once(store, on.router(), spend, T0) == 0
    assert await enrich.run_once(store, on.router(), spend, T0 + 1) == 0
    assert on.sent == []
    assert len(errors) == 1 and errors[0].startswith("[ALARM] enrich_spend")
    (alarm,) = await ops._enrich_spend(store, T0)
    assert alarm["kind"] == "enrich_spend"
    next_day = T0 + 86_400_000
    assert await enrich.run_once(store, on.router(), spend, next_day) == 1


async def test_backfill_rows_wait_for_live_ones_and_their_own_cap(on):
    store = MemoryStore()
    old = await _event(store, publish_ms=T0 - 40 * 3_600_000)
    live = await _event(store)
    await enrich.discover(store, T0, since_ms=0, backfill=True, limit=1)
    await enrich.discover(store, T0)
    assert ev_rows(store)[old.id].backfill and not ev_rows(store)[live.id].backfill

    await store.add_analysis_spend(DAY, "event", config.ENRICH["BACKFILL_DAILY_USD"])
    taken = await store.take_analyses(EVENT, 5, enrich.LEASE_MS, T0, backfill=False)
    assert [r.subject_id for r in taken] == [live.id]
    await store.defer_analysis(EVENT, live.id, 1, T0, None, count=False)
    taken = await store.take_analyses(EVENT, 5, enrich.LEASE_MS, T0, backfill=True)
    assert [r.subject_id for r in taken] == [live.id, old.id]


async def test_claiming_is_once_per_lease(on):
    store = MemoryStore()
    ev = await _event(store)
    await enrich.discover(store, T0)
    await enrich.discover(store, T0)
    assert len(ev_rows(store)) == 1
    a, b = await asyncio.gather(store.take_analyses(EVENT, 5, enrich.LEASE_MS, T0, False),
                                store.take_analyses(EVENT, 5, enrich.LEASE_MS, T0, False))
    assert len(a) + len(b) == 1
    (row,) = a or b
    assert await store.take_analyses(EVENT, 5, enrich.LEASE_MS, T0 + 1000, False) == []

    (again,) = await store.take_analyses(EVENT, 5, enrich.LEASE_MS, T0 + enrich.LEASE_MS + 1, False)
    assert again.attempts == row.attempts + 1
    assert not await store.finish_analysis(AnalysisRow(**{**row.__dict__, "status": "done"}))
    assert not await store.defer_analysis(EVENT, ev.id, row.attempts, T0, "late")
    assert await store.finish_analysis(AnalysisRow(**{**again.__dict__, "status": "done"}))


async def test_two_workers_call_each_event_once(on):
    store = MemoryStore()
    for _ in range(6):
        await _event(store)
    await enrich.discover(store, T0)
    spend = enrich.Spend(store)
    await asyncio.gather(*(enrich.run_once(store, on.router(), spend, T0) for _ in range(3)))
    await asyncio.gather(*(enrich.run_once(store, on.router(), spend, T0) for _ in range(3)))
    assert len(on.calls("completions")) == 6
    assert {r.status for r in ev_rows(store).values()} == {"done"}


async def test_event_no_longer_qualifying_is_skipped_without_calls(on):
    store = MemoryStore()
    ev = await _event(store)
    await enrich.discover(store, T0)
    await store.update_event(ev.id, confidence="line")
    await _run(store, on)
    assert ev_rows(store)[ev.id].status == "skipped" and on.sent == []


def test_models_must_be_pinned(monkeypatch):
    enrich.check_settings()
    for slug in ("~openai/gpt-luna-latest", "openai/gpt-luna-latest", "gpt-6-luna"):
        monkeypatch.setitem(config.ENRICH, "MODEL", slug)
        with pytest.raises(RuntimeError):
            enrich.check_settings()


QUOTE = "Acme Inc. said it has bought Beta Systems."


async def _unreadable(store, on, monkeypatch, reason, readable=(), others=(), quote=QUOTE):
    """Run one pass over an event whose own page fails with `reason`; the event's row."""
    ev = await _event(store)
    claim = await store.get_claim(ev.first_claim_id)
    claim.payload["quote"] = quote

    async def read(url, received_ms):
        if url in readable:
            return url, "The whole page.", None
        raise enrich.PageFailed(f"page: {reason}", reason)

    async def sources(store, events):
        return {ev.id: [{"url": u} for u in (claim.source_url, *others)]}
    monkeypatch.setattr(enrich, "_read", read)
    monkeypatch.setattr("app.services.product.sources_of", sources)
    await enrich.discover(store, T0)
    await _run(store, on)
    return ev_rows(store)[ev.id]


async def test_blocked_page_is_analysed_from_the_claims_quote(on, monkeypatch):
    row = await _unreadable(MemoryStore(), on, monkeypatch, "blocked")
    assert (row.status, row.attempts) == ("done", 1)
    sent = on.calls("completions")[0]["messages"][-1]["content"]
    assert QUOTE in sent and "Passage quoted from the page" in sent and "Page text:" not in sent


async def test_another_trusted_page_stands_in_before_the_quote(on, monkeypatch):
    other = "https://dailythree.net/a"
    row = await _unreadable(MemoryStore(), on, monkeypatch, "blocked", (other,), (other,))
    assert row.status == "done"
    sent = on.calls("completions")[0]["messages"][-1]["content"]
    assert "The whole page." in sent and other in sent and QUOTE not in sent


async def test_a_failed_fetch_is_tried_again_before_the_quote(on, monkeypatch):
    store = MemoryStore()
    row = await _unreadable(store, on, monkeypatch, "fetch_failed")
    assert (row.status, row.attempts) == ("pending", 1) and not on.sent
    await _run(store, on, row.run_ms)
    assert ev_rows(store)[row.subject_id].status == "done"


async def test_nothing_to_read_still_fails(on, monkeypatch):
    row = await _unreadable(MemoryStore(), on, monkeypatch, "blocked", quote="")
    assert row.status == "pending" and row.error == "page: blocked" and not on.sent
