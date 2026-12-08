"""Verifier: fetch on arrival, the shared check after novelty, outcomes on the claim."""

import json
import threading
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from alpharidge_ai.schema import Claim, canonical_body
from alpharidge_ai.verify.fetch import BLOCKED, FetchConfig, FetchedPage, Fetcher
from app.config import EVENT_LANE
from alpharidge_ai.judge.client import ScriptedJudge
from app.services import trust, verifier
from app.services.store import ClaimRow, EventRecord, Job, MemoryStore, SourceRow

RECEIVED_MS = int(datetime(2026, 10, 13, 12, 40, tzinfo=timezone.utc).timestamp() * 1000)
DEAL = "Acme Inc. agreed on Tuesday to acquire Beta Systems in a deal valued at $1.2 billion."
REJECTED = "Beta Systems rejected a $1.2 billion offer from Acme Inc. to acquire it."
FILLER = ("The companies said the boards of both firms have approved the terms. The deal is "
          "expected to close next year, subject to the usual conditions for a deal this size.")


def html(body, published="2026-10-13T12:00:00Z", free=True, title=""):
    ld = {"@type": "NewsArticle", "isAccessibleForFree": free}
    if published:
        ld["datePublished"] = published
    return (f'<html><head><title>{title}</title>'
            f'<script type="application/ld+json">{json.dumps(ld)}</script></head>'
            f"<body><article><h1>Acme and Beta</h1><p>{body}</p><p>{FILLER}</p></article>"
            "</body></html>").encode()


PAGES = {
    "/robots.txt": b"User-agent: *\nAllow: /\n",
    "/supported": html(DEAL),
    "/titled": html(DEAL, title="Acme to buy Beta for $2bn \x00| Example News"),
    "/contradicted": html("Acme Inc. agreed on Tuesday to acquire Beta Systems for $900 million."),
    "/rejected": html(REJECTED),
    "/old": html(DEAL, published="2026-09-09T08:00:00Z"),
    "/paywall": html("Subscribe to keep reading.", free=False),
}


class _Handler(BaseHTTPRequestHandler):
    hits = []

    def do_GET(self):
        self.hits.append(self.path)
        body = PAGES.get(self.path.split("?")[0])
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body or b"not found")

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def make(judge=None, **kw):
    from tests.pipeline import Panel
    cfg = FetchConfig(public_only=False, domain_rps=1000, retry_delay_s=0)
    return verifier.Verifier(fetcher=Fetcher(cfg), panel=Panel(judge or ScriptedJudge(), **kw))


def payload(url, **kw):
    base = dict(
        kind="event", headline="Acme to acquire Beta Systems", event_type="merger_acquisition",
        category="finance", event_date="2026-10-13",
        actors=[{"id_scheme": "wikidata", "id": "Q1", "role": "acquirer", "name": "Acme Inc."},
                {"id_scheme": "other", "id": "beta", "role": "target", "name": "Beta Systems"}],
        facts=[{"field": "deal_value", "value": 1.2, "unit": "usd_billions"}], source_url=url,
        quote=DEAL)
    base.update(kw)
    return json.loads(canonical_body(Claim(**base)))


async def submit(store, url, route="event", trusted=True, **kw):
    """A claim on `url`; the local test site is a trusted source unless `trusted` is off."""
    domain = trust.domain_of(url)
    if trusted and not await store.sources(domain):
        await store.add_source(SourceRow(domain=domain, owner_id="test-site", status="active",
                                         base_trust=1.0))
    p = payload(url, **kw)
    n = len(store.claims)
    return await store.create_claim(ClaimRow(
        hotkey="5Fminer", signature="00", nonce=f"{url}{n}", signed_at=0, body_hash=f"{url}{n}",
        body="", received_ms=RECEIVED_MS, bucket=RECEIVED_MS // 250, kind=p["kind"],
        category="finance", event_type=p["event_type"], payload=p, source_url=url,
        status="novelty", novelty="new", route=route))


async def run(v, store, row, near=()):
    for _ in range(verifier.FETCH_TRIES):
        page, _ = await v.fetch(store, row)
        if page.ok or page.reason == BLOCKED:
            break
    return await v.verify(store, row, RECEIVED_MS + 1000, near=list(near))


async def test_supported_page_is_fetched_with_hashes_not_text(base):
    store, v = MemoryStore(), make()
    row = await submit(store, f"{base}/supported")
    await store.update_claim(row.id, "novelty", event_id=7)
    row = await run(v, store, await store.get_claim(row.id))
    assert (row.status, row.reason) == ("fetched", None)
    assert row.doc_hash and row.category == "finance"
    (seen,) = store.source_event_rows
    assert row.source_id == seen.source_id and (seen.role, seen.event_id) == ("first", 7)
    (fetch,) = store.fetches
    assert fetch.verdict == "supported" and fetch.spans and fetch.http_status == 200
    assert fetch.content_hash and fetch.published_ms and not hasattr(fetch, "text")
    assert fetch.title is None
    await v.fetcher.aclose()


async def test_a_fetch_keeps_the_pages_own_headline(base):
    store, v = MemoryStore(), make()
    row = await submit(store, f"{base}/titled")
    await v.fetch(store, row)
    (fetch,) = store.fetches
    assert fetch.title == "Acme to buy Beta for $2bn | Example News"
    await v.fetcher.aclose()


async def test_with_scoops_off_an_untrusted_page_is_turned_away_before_the_judge(base,
                                                                                 monkeypatch):
    monkeypatch.setitem(EVENT_LANE, "SCOOPS", False)
    store, v = MemoryStore(), make()
    row = await submit(store, f"{base}/supported", route="scoop", trusted=False)
    row = await run(v, store, row)
    assert (row.status, row.reason) == ("rejected", "scoop_limit")
    assert v.panel.judge.calls == 0 and not v.panel.items
    await v.fetcher.aclose()


@pytest.mark.parametrize("path,reason", [
    ("/contradicted", "unsupported"), ("/rejected", "judge_reject")])
async def test_wrong_figures_and_judge_noes_are_rejected_with_what_failed(base, path, reason):
    store = MemoryStore()
    v = make(ScriptedJudge(script={"/rejected": {"event": "no"}}))
    row = await run(v, store, await submit(store, base + path, quote=REJECTED))
    assert (row.status, row.reason) == ("rejected", reason)
    assert row.judged_ms
    # Each names what failed: the fixed check its missing parts, the judge its questions.
    detail = ({"missing": ["fact:deal_value"]} if reason == "unsupported"
              else {"judge": ["event"]})
    assert store.fetches[-1].check["detail"] == detail
    await v.fetcher.aclose()


async def test_a_third_failed_judging_of_a_page_is_turned_away(base):
    store = MemoryStore()
    v = make(ScriptedJudge(script={"/rejected": {"event": "no"}}))
    got = [(await run(v, store, await submit(store, base + "/rejected", quote=REJECTED,
                                              headline=f"Acme {i}"))).reason for i in range(3)]
    assert got == ["judge_reject", "judge_reject", "judge_repeat"]
    await v.fetcher.aclose()


@pytest.mark.parametrize("path,reason", [
    ("/old", "stale_date"), ("/missing", "fetch_failed"), ("/paywall", "blocked")])
async def test_stale_missing_and_blocked_pages_are_rejected(base, path, reason):
    store, v = MemoryStore(), make()
    row = await run(v, store, await submit(store, base + path, quote=REJECTED))
    assert (row.status, row.reason) == ("rejected", reason)
    await v.fetcher.aclose()


async def test_a_fetch_job_ending_after_the_claim_closed_adds_no_row(base, monkeypatch):
    store, v = MemoryStore(), make()
    row = await submit(store, f"{base}/old", quote=REJECTED)
    real = v.fetcher.fetch

    async def raced(url):
        page = await real(url)
        await store.update_claim(row.id, "novelty", status="rejected", reason="stale_date")
        return page

    monkeypatch.setattr(v.fetcher, "fetch", raced)
    monkeypatch.setattr(verifier, "_default", v)
    await verifier.fetch_job(store, Job(id=1, kind="fetch", claim_id=row.id))
    assert store.fetches == []
    await v.fetcher.aclose()


async def test_page_rules_exclude(base):
    class Contributor:
        def page_excluded(self, url, page):
            return "contributor"

    store, v = MemoryStore(), make()
    v.rules = Contributor()
    row = await run(v, store, await submit(store, f"{base}/supported"))
    assert row.reason == "page_type"
    await v.fetcher.aclose()


async def test_contrastive_known_event_is_rejected(base):
    store, v = MemoryStore(), make()
    ev = await store.add_event(EventRecord(
        event_type="merger_acquisition", category="finance", event_date=date(2026, 10, 12),
        fingerprint="fp", names=("Beta Systems",), subject_keys=("name:beta systems",)))
    target = [{"id_scheme": "other", "id": "beta", "role": "target", "name": "Beta"}]
    row = await run(v, store, await submit(store, f"{base}/supported", actors=target), near=[ev])
    assert (row.status, row.reason) == ("rejected", "contrastive_known")
    assert (row.novelty, row.event_id) == ("known", ev.id)
    await v.fetcher.aclose()


async def test_contrastive_keeps_a_different_subject_new(base):
    store, v = MemoryStore(), make()
    ev = await store.add_event(EventRecord(
        event_type="merger_acquisition", category="finance", event_date=date(2026, 10, 12),
        fingerprint="fp", names=("Acme Inc.",), subject_keys=("name:acme",)))
    target = [{"id_scheme": "other", "id": "beta", "role": "target", "name": "Beta Systems"}]
    row = await run(v, store, await submit(store, f"{base}/supported", actors=target), near=[ev])
    assert row.event_id != ev.id and row.reason != "contrastive_known"
    await v.fetcher.aclose()


def test_page_cache_keeps_good_pages_for_earlier_claims():
    cache = verifier.PageCache(ttl_s=60)
    cache.put("u", FetchedPage(url="u", html="<p>x</p>", text="x"), fetched_ms=100)
    assert cache.get("u", 50).html == "" and cache.get("u", 100).text == "x"
    assert cache.get("u", 150) is None
    cache.put("f", FetchedPage(url="f", reason="fetch_failed"), fetched_ms=100)
    assert cache.get("f", 50) is None


def test_page_cache_drops_expired_pages_and_keeps_to_its_size(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(verifier.time, "monotonic", lambda: clock[0])
    cache = verifier.PageCache(ttl_s=60, max_bytes=3200)
    cache.put("a", FetchedPage(url="a", text="x" * 1000), fetched_ms=1)
    clock[0] = 30.0
    cache.put("b", FetchedPage(url="b", text="x" * 1000), fetched_ms=1)
    clock[0] = 61.0
    cache.put("c", FetchedPage(url="c", text="x" * 1000), fetched_ms=1)
    assert list(cache._pages) == ["b", "c"]
    cache.put("d", FetchedPage(url="d", text="x" * 1000), fetched_ms=1)
    assert list(cache._pages) == ["c", "d"] and cache._bytes <= 3200
    cache.put("e", FetchedPage(url="e", text="x" * 5000), fetched_ms=1)
    assert cache.get("e", 0) is None and cache.get("d", 0) is not None
    cache.put("w", FetchedPage(url="w", text="\u20ac" * 1000), fetched_ms=1)
    assert cache.get("w", 0) is None and list(cache._pages) == ["c", "d"]


async def test_failed_fetch_is_retried_and_not_reused(base):
    store, v = MemoryStore(), make()
    url = f"{base}/late"
    early = await submit(store, url)
    assert not (await v.fetch(store, early))[0].ok
    retry_ms = store.fetches[-1].fetched_ms + verifier.FETCH_REQUEST_S * 1000
    assert (await v.verify(store, early, retry_ms)).status == "novelty"
    assert [j.claim_id for j in await store.take_jobs(["fetch"], 10, 60_000, retry_ms)] == \
        [early.id]
    PAGES["/late"] = html(DEAL)
    try:
        later = await run(v, store, await submit(store, url))
        assert (later.status, later.reason) == ("fetched", None)
        early = await v.verify(store, early, retry_ms + 1000)
        assert (early.status, early.reason) == ("fetched", None)
    finally:
        del PAGES["/late"]
    await v.fetcher.aclose()


async def test_verify_ready_asks_for_one_fetch_per_claim_and_checks_cached_pages(base, monkeypatch):
    store, v = MemoryStore(), make()
    monkeypatch.setattr(verifier, "_default", v)
    row = await submit(store, f"{base}/supported")
    now = RECEIVED_MS + 1000
    for t in (now, now + 1000, now + 61_000, now + 122_000):
        await verifier.verify_ready(store, t)
    assert [j.kind for j in store.jobs.values() if j.status == "pending"] == ["fetch"]
    await v.fetch(store, await store.get_claim(row.id))
    await verifier.verify_ready(store, now + 123_000)
    assert (await store.get_claim(row.id)).status == "fetched"
    await v.fetcher.aclose()


async def test_fetch_jobs_go_oldest_claim_first_up_to_the_hotkey_cap():
    from dataclasses import replace
    store = MemoryStore()
    order = []
    for hotkey, bucket in (("a", 3), ("a", 1), ("b", 5), ("a", 2), ("c", 4)):
        row = await submit(store, f"https://example.org/{hotkey}{bucket}")
        store.claims[row.id] = replace(store.claims[row.id], hotkey=hotkey, bucket=bucket)
        await store.add_job("fetch", row.id, 0)
        order.append((hotkey, bucket, row.id))
    ids = {(h, b): i for h, b, i in order}
    got = [j.claim_id for j in await store.take_jobs(["fetch"], 10, 60_000, 1, per_hotkey=2)]
    assert got == [ids[k] for k in (("a", 1), ("a", 2), ("c", 4), ("b", 5), ("a", 3))]


@pytest.mark.parametrize("filer, route", [("0000000001", "event"), (None, "scoop")])
async def test_a_scoop_on_a_filing_its_subject_made_takes_the_event_route(monkeypatch, filer, route):
    store, v = MemoryStore(), make()
    url = "https://www.sec.gov/Archives/edgar/data/1/000000000126000001/a8k.htm"
    row = await submit(store, url, route="scoop", trusted=False)

    async def filed(actors, u, event_type):
        return filer
    monkeypatch.setattr(v.registry.filings, "filer", filed)
    out = await v._filed_by_subject(store, row, Claim.model_validate(row.payload), RECEIVED_MS)
    assert out.route == route and (await store.get_claim(row.id)).route == route
    await v.fetcher.aclose()


async def test_pages_parsed_in_worker_processes_are_the_same(base, monkeypatch):
    from dataclasses import asdict

    from alpharidge_ai.verify import fetch
    from app.utils import parse_pool

    cfg = FetchConfig(public_only=False, domain_rps=1000, retry_delay_s=0)
    urls = [f"{base}{p}" for p in ("/supported", "/paywall", "/old")]
    on_thread = [asdict(await Fetcher(cfg).fetch(u)) for u in urls]
    monkeypatch.setattr(fetch, "_PARSE", fetch._PARSE)
    parse_pool.install(2)
    try:
        assert isinstance(fetch._PARSE, parse_pool.ParsePool)
        in_workers = [asdict(await Fetcher(cfg).fetch(u)) for u in urls]
    finally:
        parse_pool.uninstall()
    for a, b in zip(on_thread, in_workers):
        a.pop("fetched_at", None), b.pop("fetched_at", None)
    assert in_workers == on_thread and in_workers[0]["text"]


async def test_the_check_gives_the_same_result_in_the_parse_workers(base, monkeypatch):
    from alpharidge_ai.verify import fetch
    from app.utils import parse_pool

    store, v = MemoryStore(), make()
    page, _ = await v.fetch(store, await submit(store, f"{base}/supported"))
    claim = Claim.model_validate(payload(f"{base}/supported"))
    at = datetime(2026, 10, 13, 12, 40, tzinfo=timezone.utc)
    here = await v.check_aside(claim, page, at)
    monkeypatch.setattr(fetch, "_PARSE", fetch._PARSE)
    parse_pool.install_checks(1)
    try:
        aside = await v.check_aside(claim, page, at)
    finally:
        parse_pool.uninstall()
    assert aside == here and here.passed
    await v.fetcher.aclose()


async def test_the_contrastive_match_is_the_same_in_the_parse_workers(monkeypatch):
    from alpharidge_ai.verify import fetch
    from app.services import novelty
    from app.utils import parse_pool

    ev = EventRecord("merger_acquisition", "finance", date(2026, 10, 13), "fp", id=7,
                     subject_keys=("name:beta systems",))
    args = (DEAL, [ev], [])
    here = await verifier._aside(novelty.contrastive, *args)
    monkeypatch.setattr(fetch, "_PARSE", fetch._PARSE)
    parse_pool.install_checks(1)
    try:
        aside = await verifier._aside(novelty.contrastive, *args)
    finally:
        parse_pool.uninstall()
    assert aside == here == 7


async def test_a_claim_turned_away_by_a_fetch_fault_is_fetched_afresh(base):
    from app.services.store import SourceFetchRow
    store, v = MemoryStore(), make()
    row = await submit(store, f"{base}/supported")
    ev = await store.add_event(EventRecord("merger_acquisition", "finance", date(2026, 10, 13),
                                           "fp-refetch", confidence="line"))
    for _ in range(verifier.FETCH_TRIES):
        await store.add_source_fetch(SourceFetchRow(row.id, "rejected", reason="fetch_failed",
                                                    fetched_ms=RECEIVED_MS))
    await store.update_claim(row.id, "novelty", status="rejected", reason="fetch_failed",
                             event_id=ev.id)
    monkey = verifier._default
    verifier._default = v
    try:
        row = await store.get_claim(row.id)
        assert await verifier.refetch(store, row, RECEIVED_MS) == "reopened"
        assert await verifier.refetch(store, await store.get_claim(row.id),
                                      RECEIVED_MS) == "not_eligible"
        assert [j.kind for j in store.jobs.values() if j.status == "pending"] == ["fetch"]
        row = await run(v, store, await store.get_claim(row.id))
        assert row.status == "fetched" and row.reason is None
    finally:
        verifier._default = monkey
        await v.fetcher.aclose()


async def test_a_fetch_fault_is_not_refetched_once_the_event_is_taken(base):
    store, v = MemoryStore(), make()
    row = await submit(store, f"{base}/supported")
    ev = await store.add_event(EventRecord("merger_acquisition", "finance", date(2026, 10, 13),
                                           "fp-taken", confidence="reported", first_claim_id=99))
    await store.update_claim(row.id, "novelty", status="rejected", reason="fetch_failed",
                             event_id=ev.id)
    assert await verifier.refetch(store, await store.get_claim(row.id), RECEIVED_MS) == \
        "event_taken"
    assert (await store.get_claim(row.id)).status == "rejected"
    await v.fetcher.aclose()


async def test_verify_ready_checks_claims_at_once_one_per_hotkey(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    heads = [SimpleNamespace(id=i, event_id=i, event_date=None, received_ms=RECEIVED_MS,
                             source_url=f"https://example.org/{i}", hotkey=hk)
             for i, hk in enumerate("aabcdd", start=1)]
    running, most, order = [], [0], []

    async def verify(store, row, now_ms):
        assert row.hotkey not in running
        running.append(row.hotkey)
        most[0] = max(most[0], len(running))
        await asyncio.sleep(0.01)
        running.remove(row.hotkey)
        order.append(row.id)
        return row

    async def claim_heads(status, limit, skip):
        return heads

    async def claims_by_ids(ids):
        return [h for h in heads if h.id in ids]

    v = SimpleNamespace(_judge_wait={}, cache=SimpleNamespace(get=lambda *a: None),
                        looked=lambda *a: False, verify=verify)
    monkeypatch.setattr(verifier, "_default", v)
    store = SimpleNamespace(claim_heads=claim_heads, claims_by_ids=claims_by_ids)
    monkeypatch.setitem(verifier.EVENT_LANE, "VERIFY_CONCURRENCY", 3)
    await verifier.verify_ready(store, RECEIVED_MS)
    assert most[0] == 3 and sorted(order) == [1, 2, 3, 4, 5, 6]
    assert order.index(1) < order.index(2) and order.index(5) < order.index(6)
    running.clear(), order.clear()
    most[0] = 0
    monkeypatch.setitem(verifier.EVENT_LANE, "VERIFY_CONCURRENCY", 1)
    await verifier.verify_ready(store, RECEIVED_MS)
    assert most[0] == 1 and len(order) == 6
