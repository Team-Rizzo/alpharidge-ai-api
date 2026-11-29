"""GET /priorwire/snapshot: server keys only, the source rule in its SQL, cached."""

import hashlib

import pytest
from fastapi.testclient import TestClient

from app import config
from app import main as api_main
from app.routers.claims import get_store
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
            {"src": 2, "url": None, "_page": "https://www.example-news.com/acme"}]}]}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(config, "PRIORWIRE_KEYS",
                        {hashlib.sha256(KEY.encode()).hexdigest(): "dev"})
    monkeypatch.setattr(priorwire, "_cache", {})
    monkeypatch.setattr(rate_limit, "_limits", {})
    store = Fake()
    app = api_main.create_app()
    app.dependency_overrides[get_store] = lambda: store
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


def test_the_snapshot_reads_only_published_events_and_carries_enrichment():
    sql = priorwire.query()
    assert ("e.confidence in ('confirmed', 'reported') and e.hold is null "
            "and e.publish_at <= now()") in sql
    assert "'enrichment'" in sql and "xe.status = 'done'" in sql


def test_the_body_is_gzipped_json(api):
    client, _ = api
    r = client.get("/priorwire/snapshot", headers=auth())
    assert r.headers["content-encoding"] == "gzip"
    assert r.json()["at"] == "2026-11-29T00:00:00Z"


def test_a_report_carries_its_source_kind_but_never_its_hidden_page(api):
    client, _ = api
    reports = client.get("/priorwire/snapshot", headers=auth()).json()["events"][0]["reports"]
    assert [r["kind"] for r in reports] == ["press_release", "news"]
    assert all("_page" not in r and r["url"] is None for r in reports)


def test_reports_are_one_per_source_page_and_none_from_a_blocked_source():
    sql = priorwire.query()
    assert "distinct on (se.event_id, se.source_id, coalesce(c.source_url, ''))" in sql
    assert "s.status not in ('suspended', 'banned')" in sql
