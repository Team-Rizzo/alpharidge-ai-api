"""Storylines (APP-683): keyword matching, filing and the enrichment hook."""

import pytest

from app.services import storyline
from app.services.store import MemoryStore
from tests.test_enrich import T0, _event, _run, on  # noqa: F401  (fixture)
from app.services import enrich
from app.services.store import EVENT

NARR = [{"id": 1, "slug": "etf", "keywords": ["bitcoin etf", "etf inflow"]},
        {"id": 2, "slug": "rates", "keywords": ["rate cut"]},
        {"id": 3, "slug": "ai", "keywords": ["acme"]}]


def test_match_is_whole_phrase_best_first_and_capped():
    ns = [storyline.Narrative(r["id"], r["slug"], storyline.compile_keywords(r["keywords"])) for r in NARR]
    assert storyline.match(ns, "Bitcoin ETF inflow hits record") == [1]
    assert storyline.match(ns, "A rate cut and a bitcoin etf, says Acme") == [1, 2]
    assert storyline.match(ns, "nothing relevant, acmeCorp") == []
    assert storyline.match(ns, "bitcoin etfs") == []


async def test_a_new_event_is_filed_under_its_storyline(on):
    store = MemoryStore()
    store.narrative_rows = [dict(r) for r in NARR]
    ev = await _event(store, "confirmed")   # headline: "Acme Inc. and Beta Systems: acquisition"
    await enrich.discover(store, T0)
    assert await _run(store, on) == 1
    assert (await store.get_event(ev.id)).storyline_id == 3
    assert store.storyline_links[ev.id] == [3]
    assert (await store.get_analysis(EVENT, ev.id)).status == "done"


async def test_no_match_means_no_storyline(on):
    store = MemoryStore()
    store.narrative_rows = [NARR[1]]
    ev = await _event(store, "confirmed")
    await enrich.discover(store, T0)
    await _run(store, on)
    assert (await store.get_event(ev.id)).storyline_id is None
