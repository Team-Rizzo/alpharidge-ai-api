"""Analysis of events and feed items: the URL rule, feed skips, the market path from the data
folder, the spend scopes, GET /analysis, the snapshot tiers, and no pay path reading any of it."""

import hashlib
import json
import os
import re
import shutil
import uuid
from dataclasses import replace
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config
from app import main as api_main
from app.routers.claims import get_store
from app.services import enrich, market, priorwire
from app.services.feeds import url_forms, url_norm
from app.services.store import (
    EVENT, FEED_ITEM, ClaimRow, EventRecord, FeedItem, MemoryStore, SourceFeed,
)
from app.utils import rate_limit

T0 = 1_795_000_000_000
DAY = enrich.utc_day(T0)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures", "market")
EN = ("Zorquix Systems (ZQXS) agreed to buy a rival for $2 billion, the company said on "
      "Monday, sending its shares higher in early trading.")


@pytest.mark.parametrize("raw,want", [
    ("HTTPS://News.Example.COM/a/b/?utm_source=x&id=7&UTM_Medium=y#frag",
     "https://news.example.com/a/b?id=7"),
    ("https://news.example.com/", "https://news.example.com"),
    ("https://news.example.com/A/Path?b=2&a=1&fbclid=z&gclid=q", "https://news.example.com/A/Path?b=2&a=1"),
    ("  http://x.example:8080/p?utm_campaign=c  ", "http://x.example:8080/p"),
    ("https://x.example/p?ref=home&%75tm_id=3", "https://x.example/p?ref=home"),
    ("not a url", "not a url"),
])
def test_url_norm(raw, want):
    assert url_norm(raw) == want
    assert url_norm(want) == want


def test_url_forms_are_spellings_with_the_same_norm():
    forms = url_forms("https://www.news.example/a?id=1&utm_source=x")
    assert forms == ["https://www.news.example/a/?id=1", "https://www.news.example/a?id=1",
                     "https://www.news.example/a?id=1&utm_source=x"]
    assert {url_norm(u) for u in forms} == {"https://www.news.example/a?id=1"}
    assert url_forms("https://news.example") == ["https://news.example",
                                                 "https://news.example/"]


class Fake:
    """OpenRouter on a mock transport: a basic or market answer, as the request asks."""

    def __init__(self):
        self.sent = []
        self.cost = {"completions": 0.002, "embeddings": 0.0000001}
        self.answers = {}
        self.drop = ()
        self.fail = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        path = request.url.path.rsplit("/", 1)[-1]
        self.sent.append((path, body))
        if path in self.fail:
            return httpx.Response(self.fail[path][0], text=self.fail[path][1])
        usage = {"cost": self.cost[path]}
        if path == "embeddings":
            return httpx.Response(200, json={"data": [{"embedding": [0.01] * 384}],
                                             "usage": usage})
        out = {"summary": "Zorquix agreed a deal.", "sentiment": {"label": "positive",
                                                                  "score": 0.6},
               "country": "US", "region": None, "locality": "Austin", "site": None,
               "place_kind": "organization"}
        if body["response_format"]["type"] == "json_schema":
            schema = body["response_format"]["json_schema"]["schema"]
            out["answers"] = {**_answers(schema["properties"]["answers"]["properties"]),
                              **self.answers}
            for k in self.drop:
                if k == "*":
                    del out["answers"]
                else:
                    out["answers"].pop(k)
        return httpx.Response(200, json={"choices": [{"message": {
            "content": json.dumps(out)}, "finish_reason": "stop"}], "usage": usage})

    def router(self):
        return enrich.Router("k", "https://router.test/api", 5,
                             transport=httpx.MockTransport(self.handler))

    def calls(self, path):
        return [b for p, b in self.sent if p == path]


def _answers(props: dict) -> dict:
    """Every question answered: yes/no at 0.9, a choice all on its first option."""
    out = {}
    for name, spec in props.items():
        if spec["type"] == "number":
            out[name] = 0.9
        else:
            opts = list(spec["properties"])
            out[name] = {k: (1.0 if i == 0 else 0.0) for i, k in enumerate(opts)}
    return out


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(config, "ENRICH_KEY", "test-enrich-key")
    monkeypatch.setitem(config.MARKET, "DATA_DIR", FIXTURES)
    monkeypatch.setitem(config.ENRICH, "FEED_DAILY_USD", 0.5)
    market.reset()

    async def read(url, received_ms):
        return url, EN, T0 - 3_600_000
    monkeypatch.setattr(enrich, "_read", read)
    yield Fake()
    market.reset()


async def _event(store, category="finance", headline="Zorquix Systems buys a rival",
                 settle_ms=None):
    ev = await store.add_event(EventRecord(
        event_type="merger_acquisition", category=category, event_date=date(2026, 11, 1),
        fingerprint=uuid.uuid4().hex, headline=headline, confidence="reported",
        publish_ms=T0 - 60_000, first_seen_ms=T0 - 90_000))
    row = await store.create_claim(ClaimRow(
        hotkey="hk1", signature="s", nonce=uuid.uuid4().hex, signed_at=T0 // 1000,
        body_hash=uuid.uuid4().hex, body="{}", received_ms=T0 - 120_000, bucket=0,
        kind="event", category=category, event_type="merger_acquisition", payload={},
        source_url="https://news.example/a", event_id=ev.id, route="event",
        status="settled" if settle_ms else "verified", settle_ms=settle_ms))
    await store.update_event(ev.id, first_claim_id=row.id)
    return await store.get_event(ev.id)


async def _item(store, title="Zorquix Systems buys a rival", text=EN,
                url="https://wire.example/zq?utm_source=rss"):
    feed = await store.add_source_feed(SourceFeed(kind="rss", outlet="Wire Example",
                                                  url="https://wire.example/rss", trust=0.9))
    (it,) = await store.add_feed_items([FeedItem(
        kind="rss", url=url, url_norm=url_norm(url), feed_id=feed.id, title=title, text=text,
        published_ms=T0 - 7_200_000, first_seen_ms=T0 - 3_600_000)])
    return it


async def _run(store, fake, now=T0, spend=None):
    await enrich.discover(store, now)
    await enrich.discover_feed(store, now)
    return await enrich.run_once(store, fake.router(), spend or enrich.Spend(store), now)


async def test_a_feed_item_already_claimed_is_linked_and_skipped(on):
    store = MemoryStore()
    ev = await _event(store)
    await store.update_claim(ev.first_claim_id, "verified",
                             source_url="https://wire.example/zq/")
    it = await _item(store)
    await _run(store, on)
    row = await store.get_analysis(FEED_ITEM, it.id)
    assert (row.status, row.error) == ("skipped", "dup_claim")
    got = await store.get_feed_item(it.id)
    assert (got.claim_id, got.event_id) == (ev.first_claim_id, ev.id)
    assert all("Wire Example" not in json.dumps(b) for b in on.calls("completions"))


async def test_a_feed_item_not_in_english_is_skipped(on):
    store = MemoryStore()
    it = await _item(store, title="Zorquix Systems compra un rival",
                     text="La empresa Zorquix Systems anunció el lunes la compra de un rival "
                          "por dos mil millones de dólares, y sus acciones subieron.")
    await _run(store, on)
    row = await store.get_analysis(FEED_ITEM, it.id)
    lang = row.market["detected_language"]
    assert (row.status, row.error) == ("skipped", f"lang_{lang}") and lang != "en"
    assert on.sent == []


async def test_no_candidate_takes_the_basic_call(on):
    store = MemoryStore()
    it = await _item(store, title="City council approves a new park",
                     text="The city council voted on Tuesday to approve a new park downtown, "
                          "with work to start in the spring.")
    await _run(store, on)
    (chat,) = on.calls("completions")
    assert chat["response_format"] == {"type": "json_object"}
    assert chat["reasoning"] == {"effort": "minimal"}
    row = await store.get_analysis(FEED_ITEM, it.id)
    assert (row.status, row.summary, row.analysis_version, row.market) == (
        "done", "Zorquix agreed a deal.", "basic", {"detected_language": "en"})
    assert await store.analysis_spend(DAY, "feed") == pytest.approx(0.0020001)
    assert await store.analysis_spend(DAY, "event") == 0


async def test_market_path_stores_fields_raw_answers_and_candidates(on):
    store = MemoryStore()
    ev = await _event(store)
    await store.update_claim(ev.first_claim_id, "verified", trust=0.8)
    on.answers = {"sentiment": {"bullish": 0.7, "neutral": 0.2, "bearish": 0.1},
                  "promotional": 0.1, "junk": 0.05,
                  "a0_about": {"primary": 0.8, "material": 0.1, "passing": 0.1, "not_this": 0.0},
                  "a0_direction": {"bullish": 3.0, "bearish": 1.0, "neutral": 0.0}}
    await _run(store, on)
    (chat,) = on.calls("completions")
    s = config.ENRICH
    assert chat["model"] == s["MODEL"] and chat["reasoning"] == {"effort": "low",
                                                                 "exclude": True}
    assert chat["usage"] == {"include": True}
    assert chat["provider"] == {"allow_fallbacks": False, "max_price": {
        "prompt": s["MAX_PROMPT"], "completion": s["MAX_COMPLETION"]}}
    rf = chat["response_format"]["json_schema"]
    assert rf["strict"] and rf["name"] == "test_schema"
    assert set(rf["schema"]["required"]) == {"summary", "sentiment", "country", "region",
                                              "locality", "site", "place_kind", "parties",
                                              "answers"}
    assert rf["schema"]["properties"]["place_kind"] == market.PLACE["place_kind"]
    assert {"a0_about", "a0_direction", "a0_magnitude", "market_relevant"} <= set(
        rf["schema"]["properties"]["answers"]["required"])
    assert chat["messages"][0]["content"] == "TEST SYSTEM"
    assert "[a0_about] ch: Test: is it about Zorquix Systems (ZQXS)?" in (
        chat["messages"][1]["content"])

    row = await store.get_analysis(EVENT, ev.id)
    m = row.market
    assert (row.status, row.summary, row.sentiment, row.country) == (
        "done", "Zorquix agreed a deal.", "positive", "US")
    assert row.analysis_version == "market:test-1:p1" and row.transport == "chat"
    assert (m["market_sentiment"], m["overall_sentiment_score"], m["sector_symbol"],
            m["sector_id"], m["impact_level"], m["market_relevant"], m["is_sponsored"],
            m["credibility_flag"], m["staleness_flag"], m["detected_language"]) == (
        "bullish", pytest.approx(0.33), "ALPHA", 1, "high", 0.9, False, "verified_source",
        "fresh", "en")
    assert m["mentioned_assets"] == ["ZQXS"]
    (asset,) = m["assets"]
    assert (asset["ticker"], asset["direction"], asset["is_primary_subject"]) == (
        "ZQXS", "bullish", True)
    assert m["candidates"] == [{"symbol": "ZQXS", "name": "Zorquix Systems",
                                "asset_class": "equity", "yahoo_ticker": "ZQXS",
                                "sector": "Tech", "via": "ticker", "hits": 4,
                                "in_title": True}]
    assert m["decisions"]["a0_direction"] == {"bullish": 0.75, "bearish": 0.25, "neutral": 0.0}
    assert m["decisions"]["junk"] == 0.05 and "a0_magnitude" in m["decisions"]
    assert len(store.embeddings[ev.id]) == 384 and (EVENT, ev.id) in store.analysis_vectors


async def test_an_event_outside_the_market_categories_takes_the_basic_call(on):
    store = MemoryStore()
    ev = await _event(store, category="sports")
    await _run(store, on)
    (chat,) = on.calls("completions")
    assert chat["response_format"] == {"type": "json_object"}
    assert (await store.get_analysis(EVENT, ev.id)).market == {"detected_language": "en"}


@pytest.mark.parametrize("folder", ["", "/nonexistent/market", "broken"])
async def test_no_usable_market_data_keeps_the_basic_call(on, monkeypatch, tmp_path, folder):
    if folder == "broken":
        for name in os.listdir(FIXTURES):
            (tmp_path / name).write_text(open(os.path.join(FIXTURES, name)).read())
        (tmp_path / "questions.json").write_text('{"version": "x", "article": {}}')
        folder = str(tmp_path)
    monkeypatch.setitem(config.MARKET, "DATA_DIR", folder)
    warned = []
    monkeypatch.setattr(market.logger, "warning", warned.append)
    market.reset()
    store = MemoryStore()
    ev = await _event(store)
    await _event(store)
    await _run(store, on)
    assert [b["response_format"] for b in on.calls("completions")] == [
        {"type": "json_object"}] * 2
    assert (await store.get_analysis(EVENT, ev.id)).status == "done"
    assert len(warned) == 1 and "basic fields only" in warned[0]


def test_candidates_by_name_ticker_cashtag_and_exchange():
    data = market.load(FIXTURES)
    found = data.finder.find("Plumcoin jumps", "Wavelet Labs said $ZQXS and (XEX Alt: NEWCO) "
                             "rose; the labs were closed.", 12)
    assert [(c.asset.symbol, c.via, c.hits, c.in_title) for c in found] == [
        ("PLMC", "name", 1, True), ("NEWCO", "exchange", 1, False),
        ("ZQXS", "cashtag", 1, False), ("WVLB", "name", 1, False)]
    assert data.finder.find("x", "Zorquix", 1)[0].asset.symbol == "ZQXS"
    assert data.finder.find("x", "nothing here", 12) == []


def _profiles():
    with open(os.path.join(FIXTURES, "profiles.json")) as f:
        return [tuple(r) for r in json.load(f)]


def test_company_profiles_add_names_the_lists_lack():
    data = market.load(FIXTURES, _profiles())
    found = data.finder.find("Quazzle Robotics and MaxTron rise", "Plainly fell; Labs too.", 12)
    assert [(c.asset.symbol, c.via) for c in found] == [("MXTN", "ticker"), ("QQZZ", "name")]
    assert data.finder.by_symbol["ZQXS"].name == "Zorquix Systems"
    assert data.profiles == 5 and data.finder.by_symbol["PLNX"].asset_class == "equity"


async def test_the_profile_file_is_read_again_when_it_changes(on, monkeypatch, tmp_path):
    for f in os.listdir(FIXTURES):
        if f.endswith(".json"):
            shutil.copy(os.path.join(FIXTURES, f), tmp_path / f)
    monkeypatch.setitem(config.MARKET, "DATA_DIR", str(tmp_path))
    warned = []
    monkeypatch.setattr(market.logger, "warning", warned.append)
    profile = tmp_path / market.PROFILE_FILE
    assert await market.refresh_profiles() == 0
    rows = [{"ticker": t, "company_name": n, "sector": s} for t, n, s in _profiles()]
    profile.write_text(json.dumps(rows + [{"ticker": "NONAME", "company_name": None}]))
    assert await market.refresh_profiles() == 5
    assert market.get().finder.find("Quazzle Robotics", "", 5)[0].asset.symbol == "QQZZ"
    reads = []
    real = market.read_profiles
    monkeypatch.setattr(market, "read_profiles", lambda p: reads.append(p) or real(p))
    assert await market.refresh_profiles() == 5 and reads == []

    profile.write_text("[{")
    os.utime(profile, (1, 1))
    assert await market.refresh_profiles() == 5
    assert await market.refresh_profiles() == 5
    assert market.get().finder.find("Quazzle Robotics", "", 5)[0].asset.symbol == "QQZZ"
    assert len(warned) == 1 and "company_profile.json unusable (JSONDecodeError)" in warned[0]

    profile.write_text(json.dumps(rows[:1]))
    os.utime(profile, (2, 2))
    assert await market.refresh_profiles() == 1
    profile.unlink()
    assert await market.refresh_profiles() == 0
    assert not market.get().finder.find("Quazzle Robotics", "", 5)


async def test_market_answers_normalise():
    qs = {"p": market.Question("noul", "x"), "c": market.Question("choice", "x",
                                                                   options={"a": "", "b": ""})}
    assert market.normalise({"p": 3, "c": {"a": 2, "b": 6}}, qs) == {"p": 1.0,
                                                                   "c": {"a": 0.25, "b": 0.75}}
    assert market.normalise(None, qs) == {"p": 0.5, "c": {"a": 0.5, "b": 0.5}}
    assert market.normalise({"p": True, "c": {"a": -1, "b": "x"}}, qs) == {
        "p": 0.5, "c": {"a": 0.5, "b": 0.5}}


async def test_each_scope_has_its_own_cap(on, monkeypatch):
    errors = []
    monkeypatch.setattr(enrich.logger, "error", errors.append)
    store = MemoryStore()
    ev = await _event(store)
    it = await _item(store)
    spend = enrich.Spend(store)
    await store.add_analysis_spend(DAY, "feed", 0.5)
    await _run(store, on, spend=spend)
    assert (await store.get_analysis(EVENT, ev.id)).status == "done"
    assert (await store.get_analysis(FEED_ITEM, it.id)).status == "pending"
    assert len(errors) == 1 and errors[0].startswith("[ALARM] feed_spend")

    store2 = MemoryStore()
    ev2 = await _event(store2)
    it2 = await _item(store2)
    await store2.add_analysis_spend(DAY, "event", config.ENRICH["DAILY_USD"])
    await _run(store2, on, spend=enrich.Spend(store2))
    assert (await store2.get_analysis(EVENT, ev2.id)).status == "pending"
    assert (await store2.get_analysis(FEED_ITEM, it2.id)).status == "done"


async def test_feed_analysis_is_off_at_a_zero_cap(on, monkeypatch):
    monkeypatch.setitem(config.ENRICH, "FEED_DAILY_USD", 0)
    errors = []
    monkeypatch.setattr(enrich.logger, "error", errors.append)
    store = MemoryStore()
    it = await _item(store)
    assert await _run(store, on) == 0
    assert await store.get_analysis(FEED_ITEM, it.id) is None
    assert errors == [] and on.sent == []


async def test_a_cut_off_market_answer_still_counts_its_cost(on, monkeypatch):
    monkeypatch.setitem(config.ENRICH, "MAX_ATTEMPTS", 3)
    store = MemoryStore()
    ev = await _event(store)

    def cut(request):
        on.sent.append(("completions", {}))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{"},
                                                      "finish_reason": "length"}],
                                         "usage": {"cost": 0.003}})
    router = enrich.Router("k", "https://router.test/api", 5, transport=httpx.MockTransport(cut))
    await enrich.discover(store, T0)
    await enrich.run_once(store, router, enrich.Spend(store), T0)
    row = await store.get_analysis(EVENT, ev.id)
    assert row.status == "pending" and "cut off" in row.error
    assert await store.analysis_spend(DAY, "event") == pytest.approx(0.003)


# GET /analysis

KEY = "analysis-test-key"
PW_KEY = "priorwire-test-key"


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(config, "ANALYSIS_KEYS",
                        {hashlib.sha256(KEY.encode()).hexdigest(): "bridge"})
    monkeypatch.setattr(config, "PRIORWIRE_KEYS",
                        {hashlib.sha256(PW_KEY.encode()).hexdigest(): "pw"})
    monkeypatch.setattr(rate_limit, "_limits", {})
    store = MemoryStore()
    app = api_main.create_app()
    app.dependency_overrides[get_store] = lambda: store
    return TestClient(app), store


def auth(key=KEY):
    return {"Authorization": f"Bearer {key}"}


async def _analysed(on, store, now=T0):
    settled = await _event(store, settle_ms=T0 - 1000)
    unsettled = await _event(store)
    it = await _item(store)
    await _run(store, on, now)
    return settled, unsettled, it


async def test_analysis_needs_a_server_key(api):
    client, _ = api
    assert client.get("/analysis").status_code == 401
    assert client.get("/analysis", headers=auth("nope")).status_code == 401
    assert client.get("/analysis", headers=auth()).json() == {"items": [], "next": None}
    assert client.get("/analysis?kind=claim", headers=auth()).status_code == 400
    assert client.get("/analysis?since=12:event", headers=auth()).status_code == 400


async def test_analysis_pages_by_cursor_with_the_documented_shape(api, on):
    client, store = api
    settled, unsettled, it = await _analysed(on, store)
    body = client.get("/analysis?limit=2", headers=auth()).json()
    assert [(i["subject_kind"], i["subject_id"]) for i in body["items"]] == [
        (EVENT, settled.id), (EVENT, unsettled.id)]
    assert body["next"] == f"{T0}:event:{unsettled.id}"
    rest = client.get(f"/analysis?since={body['next']}", headers=auth()).json()
    assert [(i["subject_kind"], i["subject_id"]) for i in rest["items"]] == [(FEED_ITEM, it.id)]
    assert client.get(f"/analysis?since={rest['next']}", headers=auth()).json() == {
        "items": [], "next": rest["next"]}
    only = client.get("/analysis?kind=feed_item", headers=auth()).json()["items"]
    assert [i["subject_id"] for i in only] == [it.id]

    ev_item, un_item = body["items"]
    assert ev_item["url"] == "https://news.example/a" and un_item["url"] is None
    feed_item = rest["items"][0]
    assert feed_item["url"] == "https://wire.example/zq?utm_source=rss"
    assert feed_item["outlet"] == "Wire Example" and feed_item["event"] is None
    want = {"subject_kind", "subject_id", "url", "title", "outlet", "published_at",
            "first_seen_at", "done_at", "lang", "confidence", "summary", "sentiment",
            "sentiment_score", "country", "region", "locality", "site", "place_kind",
            "parties", "market_sentiment",
            "overall_sentiment_score", "sector_symbol", "sector_id", "impact_level",
            "content_type", "factual_confidence", "event_type", "primary_geo",
            "market_relevant", "is_sponsored", "credibility_flag", "staleness_flag",
            "detected_language", "mentioned_assets", "assets", "candidates", "decisions",
            "analysis_version", "model", "transport", "cost_usd", "embedding", "event"}
    assert set(ev_item) == want and set(feed_item) == want
    assert ev_item["event"] == {"id": settled.id, "event_type": "merger_acquisition",
                                "category": "finance", "confidence": "reported",
                                "event_date": "2026-11-01"}
    assert ev_item["title"] == "Zorquix Systems buys a rival" and ev_item["lang"] == "en"
    assert ev_item["published_at"] == "2026-11-18T11:05:40.000Z"
    assert ev_item["mentioned_assets"] == ["ZQXS"] and len(ev_item["embedding"]) == 384
    assert ev_item["decisions"]["a0_about"]["primary"] == 1.0
    assert ev_item["candidates"][0]["symbol"] == "ZQXS"
    assert ev_item["cost_usd"] == pytest.approx(0.0020001)


async def test_an_event_url_shows_at_once_under_the_now_rule(api, on, monkeypatch):
    client, store = api
    monkeypatch.setattr(config, "PRIORWIRE_SOURCES", "now")
    await _analysed(on, store)
    items = client.get("/analysis?kind=event", headers=auth()).json()["items"]
    assert [i["url"] for i in items] == ["https://news.example/a"] * 2


def test_analysis_is_a_reader_route():
    assert any(re.fullmatch(p, "/analysis") for p in config.READER_ROUTES)


# The snapshot

def test_the_snapshot_marks_tiers_and_carries_market_analysis_and_context():
    sql = priorwire.query()
    assert "{market}" not in sql and "{shown}" not in sql
    assert "'tier', 'verified'" in sql and "'tier', 'feed'" in sql
    assert "'context', (select coalesce(json_agg(" in sql
    assert "'analysis', case when x.market_relevant is not null then json_build_object(" in sql
    assert "'assets', x.assets" not in sql and "'decisions', x." not in sql
    assert sql.count("json_agg(a - 'decisions' - 'evidence')") == 2
    assert ("fi.first_seen_at > now() - interval '7 days' and fi.first_seen_at <= now() "
            "and fi.first_seen_at <= now() "
            "and fi.event_id is null") in sql
    free = priorwire.query(30)
    assert "fi.first_seen_at <= (now() - interval '30 days')" in free


# Pay never reads analysis

PAY = ("novelty", "verifier", "quality", "ledger", "resolve", "intake", "points", "trust",
       "judge", "scoops", "budget", "recheck", "line", "receipts", "page_flags", "registry")
PAY_ROUTERS = ("claims", "ledger", "mechanism", "scoops", "judge")
_READS = re.compile(
    r"\bfeed_item\b|\banalysis_spend\b|\b(from|join|into|update)\s+\"?(feed|analysis)\"?\b|"
    r"\b(add_analyses|take_analyses|finish_analysis|defer_analysis|get_analysis|"
    r"analysis_page|add_source_feed|add_feed_items|get_feed_item|feed_item_candidates|"
    r"link_feed_item)\b|app\.services\.(enrich|market|feeds|tickers)\b|"
    r"from app\.services import [^\n]*\b(enrich|market|feeds|tickers)\b", re.IGNORECASE)


def test_no_pay_or_scoring_module_reads_feeds_or_analysis():
    paths = [os.path.join(ROOT, "app", "services", f"{m}.py") for m in PAY]
    paths += [os.path.join(ROOT, "app", "routers", f"{m}.py") for m in PAY_ROUTERS]
    ak = os.path.join(ROOT, "app", "services", "answer_key")
    paths += [os.path.join(ak, f) for f in os.listdir(ak) if f.endswith(".py")]
    hits = []
    for p in paths:
        assert os.path.isfile(p), p
        with open(p) as f:
            hits += [(os.path.relpath(p, ROOT), m.group(0)) for m in _READS.finditer(f.read())]
    assert hits == []


# Review follow-ups

async def _done(store, kind, sid, done_ms):
    await store.add_analyses(kind, [sid], 0)
    (row,) = [r for r in await store.take_analyses(kind, 50, 1000, done_ms, False)
              if r.subject_id == sid]
    from app.services.store import AnalysisRow
    await store.finish_analysis(AnalysisRow(**{**row.__dict__, "status": "done",
                                               "summary": "s", "done_ms": done_ms}))


async def test_the_cursor_takes_rows_sharing_a_save_time_and_rows_saved_late():
    from app.routers.analysis import cursor_of
    from app.services.store.rows import DONE_LAG_MS
    store = MemoryStore()
    items = [await _item(store, url=f"https://wire.example/{i}") for i in range(4)]
    a, b, c, d = (it.id for it in items)
    await _done(store, FEED_ITEM, a, T0)
    await _done(store, FEED_ITEM, b, T0)
    step = DONE_LAG_MS // 5
    await _done(store, FEED_ITEM, c, T0 + 2 * step)
    seen, after = [], None
    now = T0 + 2 * step + 1000
    assert await store.analysis_page(None, after, 1, now) == []
    await _done(store, FEED_ITEM, d, T0 + step)
    now = T0 + 2 * step + DONE_LAG_MS + 1
    while True:
        page = await store.analysis_page(None, after, 1, now)
        if not page:
            break
        seen.append(page[0]["subject_id"])
        after = (page[0]["done_ms"], page[0]["subject_kind"], page[0]["subject_id"])
        assert cursor_of(page[0]).startswith(str(page[0]["done_ms"]))
    assert seen == [a, b, d, c]


async def test_an_unpublished_or_held_event_is_not_listed(on):
    store = MemoryStore()
    ev = await _event(store)
    await _run(store, on)
    now = T0 + 3_600_000
    assert [r["subject_id"] for r in await store.analysis_page(EVENT, None, 10, now)] == [ev.id]
    await store.update_event(ev.id, hold="person")
    assert await store.analysis_page(EVENT, None, 10, now) == []
    await store.update_event(ev.id, hold=None, publish_ms=now + 1)
    assert await store.analysis_page(EVENT, None, 10, now) == []


@pytest.mark.parametrize("drop,empty,market_path", [
    (("*",), {}, False), (("junk",), {}, False), ((), {"sector": {"ALPHA": 0, "BETA": 0}}, False),
    ((), {"impact": {}}, False), (("a0_about", "a0_direction", "a0_magnitude"), {}, False),
    (("a0_about", "a0_magnitude"), {}, True)])
async def test_missing_answers_keep_the_basic_fields(on, drop, empty, market_path):
    store = MemoryStore()
    ev = await _event(store)
    on.drop = drop
    on.answers = empty
    await _run(store, on)
    row = await store.get_analysis(EVENT, ev.id)
    assert row.status == "done" and row.summary == "Zorquix agreed a deal."
    # the basic path keeps only the page language (APP-681)
    assert (row.analysis_version, "decisions" in row.market) == (
        ("market:test-1:p1", True) if market_path else ("basic", False))
    if market_path:
        assert row.market["decisions"]["a0_about"] == {"primary": 0.25, "material": 0.25,
                                                       "passing": 0.25, "not_this": 0.25}


@pytest.mark.parametrize("bad", [{"question": "[{name}] {nope}"}, {"state": "{title"},
                                 {"kinds": "noul"}, {"system": 3}])
def test_a_prompt_that_does_not_render_is_malformed(tmp_path, bad):
    for name in os.listdir(FIXTURES):
        (tmp_path / name).write_text(open(os.path.join(FIXTURES, name)).read())
    prompt = json.load(open(os.path.join(FIXTURES, "market_prompt.json")))
    (tmp_path / "market_prompt.json").write_text(json.dumps({**prompt, **bad}))
    with pytest.raises(market.Malformed):
        market.load(str(tmp_path))


async def test_analysis_and_priorwire_keys_are_apart(api):
    client, _ = api
    assert client.get("/analysis", headers=auth(PW_KEY)).status_code == 401
    assert client.get("/priorwire/similar?event_id=1", headers=auth(KEY)).status_code == 401
    assert client.get("/analysis", headers=auth(KEY)).status_code == 200


async def test_a_claim_that_comes_later_relinks_its_feed_item(on):
    from app.services import feeds
    store = MemoryStore()
    it = await _item(store)
    await _run(store, on)
    assert (await store.get_analysis(FEED_ITEM, it.id)).status == "done"
    assert await feeds.relink(store, T0) == 0
    ev = await _event(store)
    await store.update_claim(ev.first_claim_id, "verified", source_url="https://wire.example/zq/")
    assert await feeds.relink(store, T0) == 1
    got = await store.get_feed_item(it.id)
    assert (got.claim_id, got.event_id) == (ev.first_claim_id, ev.id)
    assert await feeds.relink(store, T0) == 0
    assert await feeds.relink(store, T0 + 8 * 86_400_000) == 0


def test_snapshot_context_is_capped_relevant_and_not_a_claimed_page():
    sql = priorwire.query()
    ctx = sql[sql.index("ctx as ("):sql.index("tot as (")]
    assert "limit 5000" in ctx and "x.market_relevant >= 0.5" in ctx
    assert ("c.source_url = any(array[fi.url, fi.url_norm,\n          "
            "regexp_replace(fi.url_norm, '(\\?|$)', '/\\1')]) and c.event_id in "
            "(select id from ev)") in ctx
    assert "json_agg(a - 'decisions' - 'evidence')" in ctx


async def test_a_feed_item_waits_for_its_text_to_land(on):
    store = MemoryStore()
    it = await _item(store)
    assert config.ENRICH["FEED_SETTLE_S"] == 60
    fresh = T0 - 3_600_000 + 60_000 - 1
    assert await enrich.discover_feed(store, fresh) == 0
    assert await enrich.discover_feed(store, fresh + 1) == 1
    assert (await store.get_analysis(FEED_ITEM, it.id)).status == "pending"


@pytest.mark.parametrize("feed_lang,text,summary,want", [
    ("es", EN, None, "es"), ("en-GB", "Texto en español para la prueba del idioma.", None, "en"),
    (None, None, "The company said on Monday that it would buy a rival for two billion.", "en"),
    (None, "La empresa anunció el lunes la compra de un rival por dos mil millones de dólares.",
     "The company said on Monday that it would buy a rival.", "es")])
def test_language_takes_the_feed_then_the_text(feed_lang, text, summary, want):
    item = FeedItem(kind="rss", url="u", url_norm="u", title="Zorquix Systems buys a rival",
                    text=text, summary=summary, feed_lang=feed_lang)
    assert enrich.language(item) == want


async def test_relink_pages_by_first_seen_and_skips_old_items(on, monkeypatch):
    from app.services import feeds
    monkeypatch.setattr(feeds, "RELINK_BATCH", 2)
    store = MemoryStore()
    old = await _item(store, url="https://wire.example/old")
    store.feed_items[old.id] = replace(store.feed_items[old.id],
                                       first_seen_ms=T0 - 9 * 86_400_000)
    new = [await _item(store, url=f"https://wire.example/n{i}") for i in range(5)]
    seen = []
    orig = store.unlinked_feed_items

    async def spy(since_ms, after, limit):
        got = await orig(since_ms, after, limit)
        seen.extend(it.id for it in got)
        return got
    monkeypatch.setattr(store, "unlinked_feed_items", spy)
    ev = await _event(store)
    await store.update_claim(ev.first_claim_id, "verified", source_url="https://wire.example/n4")
    assert await feeds.relink(store, T0) == 1
    assert old.id not in seen and sorted(seen) == sorted(it.id for it in new)
    assert (await store.get_feed_item(new[4].id)).event_id == ev.id
