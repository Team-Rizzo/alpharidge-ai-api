"""GET /priorwire/snapshot: server keys only, the source rule in its SQL, cached."""

import hashlib

import pytest
from fastapi.testclient import TestClient

from app import config
from app import main as api_main
from app.routers.claims import get_store
from app.routers.product import get_entities
from app.services import priorwire
from app.utils import rate_limit

KEY = "pw-test-key"


class Fake:
    def __init__(self):
        self.calls = []

    async def read_only_json(self, sql, timeout_ms):
        self.calls.append(sql)
        return {"at": "2026-11-29T00:00:00Z", "sources": [], "gaps": {}, "events": [{"id": 1, "reports": [
            {"src": 1, "url": None, "_page": "https://www.prnewswire.com/news-releases/acme-301.html"},
            {"src": 2, "url": None, "_page": "https://www.example-news.com/acme", "_wire": False},
            {"src": 3, "url": None, "_page": "https://finance.yahoo.com/news/acme-1.html",
             "_wire": True},
            {"src": 3, "url": None, "_page": "https://finance.yahoo.com/news/acme-2.html",
             "_wire": False}],
            "detail": {"actors": [{"name": "Acme Inc.", "role": "acquirer", "id": "Acme Inc.",
                                   "scheme": "other"},
                                  {"name": "Nobody", "role": "target", "id": "Nobody",
                                   "scheme": "other"}]}}]}


class Index:
    def link(self, actor):
        if actor.name != "Acme Inc.":
            return None
        return type("L", (), {"entity": type("R", (), {"key": "wikidata:Q1", "name": "Acme",
                                                        "kind": "company"})()})()


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(config, "PRIORWIRE_KEYS",
                        {hashlib.sha256(KEY.encode()).hexdigest(): "dev"})
    monkeypatch.setattr(priorwire, "_cache", {})
    monkeypatch.setattr(rate_limit, "_limits", {})
    store = Fake()
    app = api_main.create_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_entities] = Index
    return TestClient(app), store


def auth(key=KEY):
    return {"Authorization": f"Bearer {key}"}


def test_only_a_listed_server_key_gets_the_snapshot(api):
    client, store = api
    assert client.get("/priorwire/snapshot").status_code == 401
    assert client.get("/priorwire/snapshot", headers=auth("wrong")).status_code == 401
    assert client.get("/priorwire/snapshot", headers={"X-API-Key": KEY}).status_code == 401
    r = client.get("/priorwire/snapshot", headers=auth())
    assert r.status_code == 200 and r.json()["events"][0]["id"] == 1
    assert not store.calls[0].count("interval '30 days'")


def test_the_free_view_is_the_snapshot_thirty_days_back(api):
    client, store = api
    assert client.get("/priorwire/snapshot?view=free", headers=auth()).status_code == 200
    assert "now()" not in store.calls[0].replace("(now() - interval '30 days')", "")
    assert client.get("/priorwire/snapshot?view=week", headers=auth()).status_code == 400


def test_a_snapshot_is_cached_and_a_key_is_rate_limited(api):
    client, store = api
    codes = [client.get("/priorwire/snapshot", headers=auth()).status_code for _ in range(12)]
    assert len(store.calls) == 1
    assert codes[:10] == [200] * 10 and 429 in codes[10:]


def test_a_report_shows_its_link_and_quote_once_its_claim_settles():
    sql = priorwire.query(sources="settle")
    assert "case when c.settle_at <= now() then c.source_url end url" in sql
    assert "case when c.settle_at <= now() then left(c.payload->>'quote', 300) end quote" in sql
    assert "{shown}" not in sql
    assert "case when true then c.source_url end" in priorwire.query(sources="now")
    with pytest.raises(ValueError):
        priorwire.query(sources="soon")


def test_a_report_carries_its_pages_headline_whether_or_not_its_claim_settled():
    sql = priorwire.query(sources="settle")
    assert ("'headline', (select f.title from source_fetch f where f.claim_id = rep.claim_id "
            "and f.title is not null order by f.id desc limit 1)") in sql


def test_the_snapshot_reads_only_published_events_and_carries_enrichment():
    sql = priorwire.query()
    assert ("e.confidence in ('confirmed', 'reported') and e.hold is null "
            "and e.publish_at <= now()") in sql
    assert "'enrichment'" in sql and ("x.subject_kind = 'event' and x.subject_id = ev.id "
                                      "and x.status = 'done'") in sql


def test_the_body_is_gzipped_json(api):
    client, _ = api
    r = client.get("/priorwire/snapshot", headers=auth())
    assert r.headers["content-encoding"] == "gzip"
    assert r.json()["at"] == "2026-11-29T00:00:00Z"


def test_a_report_carries_its_source_kind_but_never_its_hidden_page(api):
    client, _ = api
    reports = client.get("/priorwire/snapshot", headers=auth()).json()["events"][0]["reports"]
    assert [r["kind"] for r in reports] == ["press_release", "news", "press_release",
                                             "aggregator"]
    assert all("_page" not in r and "_wire" not in r and r["url"] is None for r in reports)


def test_reports_are_one_per_source_page_and_none_from_a_blocked_source():
    sql = priorwire.query()
    assert "distinct on (se.event_id, se.source_id, coalesce(c.source_url, ''))" in sql
    assert "s.status not in ('suspended', 'banned')" in sql


class Searcher(Fake):
    async def similar_events(self, event_id, vector, limit, now_ms):
        self.calls.append((event_id, vector, limit))
        return [{"id": 7, "title": "Acme buys Beta", "distance": 0.12}]


@pytest.fixture
def search(monkeypatch, api):
    client, _ = api
    store = Searcher()
    client.app.dependency_overrides[get_store] = lambda: store
    return client, store


def test_similar_takes_an_event_or_a_text_and_a_server_key(search):
    client, store = search
    assert client.get("/priorwire/similar?event_id=5").status_code == 401
    for bad in ("", "?event_id=5&q=acme", "?q=%20"):
        assert client.get("/priorwire/similar" + bad, headers=auth()).status_code == 400
    r = client.get("/priorwire/similar?event_id=5&limit=500", headers=auth())
    assert r.status_code == 200 and r.json()["items"][0]["id"] == 7
    assert store.calls == [(5, None, 50)]


def test_a_text_search_is_refused_while_enrichment_is_off(search, monkeypatch):
    client, store = search
    monkeypatch.setattr(config, "ENRICH_KEY", "")
    r = client.get("/priorwire/similar?q=acme%20deal", headers=auth())
    assert r.status_code == 503 and r.json()["detail"] == "search_off" and not store.calls


def test_a_text_search_embeds_the_query_and_counts_its_cost(search, monkeypatch):
    client, store = search
    spent = []

    class Router:
        async def embed(self, body, prompt_max):
            assert body["input"] == "acme deal"
            return [0.1] * 384, 0.00001

    async def no(self, now_ms):
        return False

    async def add(self, now_ms, usd):
        spent.append(usd)

    from app.services import enrich
    monkeypatch.setattr(config, "ENRICH_KEY", "k")
    monkeypatch.setattr(priorwire, "_router", Router())
    monkeypatch.setattr(enrich.Spend, "over", no)
    monkeypatch.setattr(enrich.Spend, "add", add)
    r = client.get("/priorwire/similar?q=acme%20deal", headers=auth())
    assert r.status_code == 200 and store.calls[0][1] == [0.1] * 384 and spent == [0.00001]


def test_an_actor_carries_the_entity_its_name_links_to(api):
    client, _ = api
    actors = client.get("/priorwire/snapshot", headers=auth()).json()["events"][0]["detail"]["actors"]
    assert actors[0]["entity"] == {"id": "wikidata:Q1", "name": "Acme", "kind": "company"}
    assert actors[1]["entity"] is None


def test_a_window_reads_the_events_first_seen_in_it_uncached(api):
    client, store = api
    url = "/priorwire/snapshot?since=2026-11-11T00:00:00Z&until=2026-11-12T00:00:00Z"
    assert client.get(url, headers=auth()).status_code == 200
    assert client.get(url, headers=auth()).status_code == 200
    assert len(store.calls) == 2
    sql = store.calls[0]
    assert ("e.first_seen_at > '2026-11-11T00:00:00+00:00'::timestamptz and e.first_seen_at <= "
            "'2026-11-12T00:00:00+00:00'::timestamptz and e.first_seen_at <= now()") in sql
    assert "fi.first_seen_at > '2026-11-11T00:00:00+00:00'::timestamptz" in sql
    assert "e.publish_at <= now()" in sql and "{since}" not in sql


def test_a_window_needs_both_ends_at_most_a_day_apart(api):
    client, _ = api
    for bad, why in (("since=2026-11-11T00:00:00Z", "since_and_until"),
                     ("since=2026-11-12T00:00:00Z&until=2026-11-11T00:00:00Z", "bad_window"),
                     ("since=2026-11-11T00:00:00Z&until=2026-11-12T00:00:01Z", "bad_window"),
                     ("since=yesterday&until=2026-11-12T00:00:00Z", "bad_time"),
                     ("since=2026-11-11T00:00:00Z&until=2026-11-12T00:00:00Z&view=free",
                      "window_is_live_only")):
        r = client.get("/priorwire/snapshot?" + bad, headers=auth())
        assert r.status_code == 400 and r.json()["detail"] == why


def test_the_default_window_is_the_last_seven_days():
    sql = priorwire.query()
    assert "e.first_seen_at > now() - interval '7 days' and e.first_seen_at <= now()" in sql


def test_a_party_carries_the_id_of_the_actor_it_names():
    data = {"events": [{"detail": {"actors": [{"name": "Acme Inc.", "id": "cik:1"},
                                              {"name": "Beta", "id": "Beta"}]},
                        "enrichment": {"parties": [{"name": "Acme Inc"}, {"name": "Gamma"}]}}]}
    parties = priorwire.annotate(data)["events"][0]["enrichment"]["parties"]
    assert [p["actor_id"] for p in parties] == ["cik:1", None]


def _span(a, b):
    return priorwire.window(a, b)


def test_a_window_before_the_first_event_carries_the_older_pipelines_events(monkeypatch):
    import asyncio
    monkeypatch.setattr(config, "PRIORWIRE_LEGACY_DATABASE_URL", "postgresql://old")
    sqls = []

    async def fetch(sql, timeout_ms):
        sqls.append(sql)
        return {"events": [{"id": 1000000007, "pipeline": "legacy"}], "sources": [{"id": 1000000001}]}

    data = {"events": [{"id": 3}], "sources": [{"id": 1}], "gaps": {"first_event": "2026-11-11T17:31:14Z"}}
    out = asyncio.run(priorwire.with_legacy(data, _span("2026-11-11T12:00:00Z", "2026-11-11T18:00:00Z"), fetch))
    assert [e["id"] for e in out["events"]] == [3, 1000000007]
    assert [s["id"] for s in out["sources"]] == [1, 1000000001]
    assert out["legacy"] == {"events": 1, "before": "2026-11-11T17:31:14Z"}
    assert "n.published >= '2026-11-11T12:00:00+00:00'::timestamptz" in sqls[0]
    assert "e.first_seen_at < '2026-11-11T17:31:14+00:00'::timestamptz" in sqls[0]
    assert "{since}" not in sqls[0] and "{v4_start}" not in sqls[0]


def test_no_older_events_after_the_first_event_or_without_the_database(monkeypatch):
    import asyncio

    async def fetch(sql, timeout_ms):
        raise AssertionError("not read")

    data = {"events": [], "sources": [], "gaps": {"first_event": "2026-11-11T17:31:14Z"}}
    late = _span("2026-11-12T00:00:00Z", "2026-11-12T06:00:00Z")
    early = _span("2026-08-01T00:00:00Z", "2026-08-01T06:00:00Z")
    monkeypatch.setattr(config, "PRIORWIRE_LEGACY_DATABASE_URL", "postgresql://old")
    assert "legacy" not in asyncio.run(priorwire.with_legacy(dict(data), late, fetch))
    monkeypatch.setattr(config, "PRIORWIRE_LEGACY_DATABASE_URL", "")
    assert "legacy" not in asyncio.run(priorwire.with_legacy(dict(data), early, fetch))
