"""Novelty: identity keys, subjects, lines, known events, contrastive check, duplicates."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from alpharidge_ai.schema import Claim
from app.services import novelty
from app.services.entities import EntityIndex, PlaceIndex
from app.services.store import MemoryStore
from tests.pipeline import HOUR_MS, T0, Lane
from tests.test_replays import ENTITIES, FIXTURES, NOW_MS, claim_row, index

H = 3600 * 1000
BASE = json.loads((FIXTURES / "case_05.json").read_text())["index"][0]


def other(name, id_=None, role="target"):
    return {"id_scheme": "other", "id": id_ or name.lower().replace(" ", "-"), "name": name,
            "role": role}


@pytest.fixture(scope="module")
def entities():
    return EntityIndex.from_seed(overrides=ENTITIES)


async def _decide(store, claim, entities, trust=0.9):
    return await novelty.decide(store, Claim(**claim), entities, PlaceIndex(), NOW_MS,
                                trust=trust)


def test_fingerprint_ignores_actor_scheme_and_order(entities):
    by_qid = Claim(**BASE)
    by_cik = Claim(**dict(BASE, actors=[BASE["actors"][1],
                                        {"id_scheme": "cik", "id": "0000999904", "name": "UMBR"}]))
    places = PlaceIndex()
    assert (novelty.identity(by_qid, entities, places).fingerprint
            == novelty.identity(by_cik, entities, places).fingerprint)


async def test_the_subject_decides_identity(entities):
    store = MemoryStore()
    await index(store, Claim(**BASE), entities)
    paraphrase = dict(BASE, headline="Nimbus Games sold", actors=[other("Nimbus Games")])
    assert (await _decide(store, paraphrase, entities)).state == "known"

    other_target = dict(BASE, headline="Umbrella agrees to acquire Orbit Studios",
                        actors=[BASE["actors"][0], other("Orbit Studios")],
                        facts=[{"field": "deal_value", "value": 3.0, "unit": "usd_billions"}])
    assert (await _decide(store, other_target, entities)).state == "new"

    by_fact = [dict(BASE, actors=[BASE["actors"][0]], facts=[{"field": "target", "value": t}])
               for t in ("Nimbus Games", "Orbit Studios")]
    assert (novelty.identity(Claim(**by_fact[0]), entities, PlaceIndex()).fingerprint
            != novelty.identity(Claim(**by_fact[1]), entities, PlaceIndex()).fingerprint)


async def test_single_actor_events_of_one_type_are_distinct(entities):
    store = MemoryStore()
    suit = dict(BASE, event_type="legal", headline="Kestrel Labs sued over patents", stage=None,
                facts=[], actors=[other("Kestrel Labs", role="party")])
    await index(store, Claim(**suit), entities)
    rival = dict(suit, headline="Redwood Labs sued over patents",
                 actors=[other("Redwood Labs", role="party")])
    n = await _decide(store, rival, entities)
    assert (n.state, n.route) == ("new", "event")


async def test_a_shifted_date_still_finds_the_event(entities):
    store = MemoryStore()
    await index(store, Claim(**BASE), entities)
    day = Claim(**BASE).event_date
    shifted = dict(BASE, event_date=(day - timedelta(days=5)).isoformat())
    assert (await _decide(store, shifted, entities)).state == "known"


async def test_claims_of_a_three_week_old_event_collide(entities):
    store = MemoryStore()
    old = (Claim(**BASE).event_date - timedelta(days=21)).isoformat()
    first = dict(BASE, event_date=old)
    assert (await _decide(store, first, entities)).state == "new"
    await index(store, Claim(**first), entities)
    again = dict(first, headline="Nimbus Games sold", actors=[other("Nimbus Games")])
    assert (await _decide(store, again, entities)).reason == "known_event"


async def test_missing_required_fields_is_invalid(entities):
    claim = dict(BASE, event_type="earnings", headline="Globex posts quarterly results",
                 actors=[other("Globex")], facts=[], stage=None)
    n = await _decide(MemoryStore(), claim, entities)
    assert (n.state, n.route, n.reason) == ("known", None, "invalid_schema")


async def test_ids_and_types_attach_only_to_their_own_event(entities):
    store = MemoryStore()
    ev = await index(store, Claim(**BASE), entities)
    held = dict(BASE, hard_id="sec:0001")
    store.events[ev.id].identity_key = "sec:0001"
    halt = dict(held, event_type="trading_halt", stage=None, facts=[])
    assert (await _decide(store, halt, entities)).reason == "unsupported"

    partner = dict(BASE, event_type="partnership", stage=None, facts=[])
    assert (await _decide(store, partner, entities)).state == "known"


async def test_first_claim_opens_a_line_that_rivals_join(entities):
    store = MemoryStore()
    first = await store.create_claim(claim_row(BASE, 1))
    await store.update_claim(first.id, "received", status="queued")
    row = await novelty.apply(store, await store.get_claim(first.id), entities, PlaceIndex(),
                              NOW_MS, trust=0.9)
    assert (row.status, row.novelty, row.route) == ("novelty", "new", "event")
    assert store.events[row.event_id].confidence == "line"

    rival = dict(BASE, headline="Umbrella buys Nimbus Games")
    n = await _decide(store, rival, entities)
    assert (n.state, n.event_id, n.line) == ("new", row.event_id, True)


async def test_a_known_event_pays_nothing_more(entities):
    store = MemoryStore()
    await index(store, Claim(**BASE), entities)
    n = await _decide(store, dict(BASE, stage="approved",
                                  facts=[{"field": "expected_close", "value": "Q1 2027"}]),
                      entities)
    assert (n.state, n.route, n.reason) == ("known", None, "known_event")


async def test_same_figures_a_day_off_are_one_event_but_rate_decisions_stay_apart(entities):
    store = MemoryStore()
    first = dict(BASE, actors=[other("Kestrel Labs", role="acquirer"), other("Nimbus Games")])
    await index(store, Claim(**first), entities)
    day = Claim(**BASE).event_date
    copy = dict(first, event_date=(day + timedelta(days=1)).isoformat(),
                actors=[other("Kestrel Laboratories", role="acquirer"), other("Nimbus Studio")])
    assert (await _decide(store, copy, entities)).state == "known"

    hold = dict(BASE, event_type="monetary_policy", stage=None, place={"iso2": "US"},
                actors=[other("Federal Reserve", role="central_bank")],
                facts=[{"field": "change_bps", "value": 0, "unit": "bps"}])
    await index(store, Claim(**hold), entities)
    other_bank = dict(hold, event_date=(day + timedelta(days=1)).isoformat(), place=None,
                      actors=[other("Reserve Bank of Fiji", role="central_bank")])
    assert (await _decide(store, other_bank, entities)).state == "new"


async def test_one_shared_figure_never_joins_two_named_companies(entities):
    def results(actor, revenue):
        return dict(BASE, event_type="earnings", headline="x", stage=None, actors=[actor],
                    facts=[{"field": "period", "value": "third quarter"},
                           {"field": "revenue", "value": revenue, "unit": "usd_millions"}])
    store = MemoryStore()
    await index(store, Claim(**results(other("Frontera Energy Corporation", role="company"),
                                       33.0)), entities)
    filer = {"id_scheme": "cik", "id": "0000722313", "name": "Nortech Systems",
             "role": "company"}
    assert (await _decide(store, results(filer, 33.0), entities)).state == "new"
    assert (await _decide(store, results(other("Allot Ltd", role="company"), 33.1),
                          entities)).state == "new"
    copy = results(other("Frontera Energy", role="company"), 33.0)
    assert (await _decide(store, copy, entities)).state == "known"


def _release(indicator, actual, measure):
    return {"kind": "event", "headline": "x", "event_type": "economic_data",
            "event_date": "2026-10-15", "place": {"iso2": "US"},
            "source_url": "https://a.example/x",
            "actors": [other("Bureau of Labor Statistics", role="publisher")],
            "facts": [{"field": "indicator", "value": indicator},
                      {"field": "actual", "value": actual, "unit": "percent"},
                      {"field": "measure", "value": measure}]}


async def test_an_indicator_keys_by_its_code(entities):
    store = MemoryStore()
    await index(store, Claim(**_release("Consumer Price Index", 3.0, "yoy")), entities)
    assert (await _decide(store, _release("CPI", 0.3, "mom"), entities)).state == "known"
    assert (await _decide(store, _release("core CPI", 0.2, "mom"), entities)).state == "new"


async def test_only_a_verified_cik_keys_an_event(entities):
    def er(name, eps):
        return dict(BASE, event_type="earnings", headline="x", stage=None,
                    actors=[{"id_scheme": "cik", "id": "0001023128", "name": name,
                             "role": "company"}],
                    facts=[{"field": "period", "value": "Q3 2026"},
                           {"field": "eps", "value": eps, "unit": "usd_per_unit"}])
    store = MemoryStore()
    await index(store, Claim(**er("Kestrel Motors Inc", 9.5)), entities)
    assert (await _decide(store, er("Kestrel & Drive", 9.6), entities)).state == "new"

    store = MemoryStore()
    rec = await novelty.open_line(store, Claim(**er("Kestrel Motors Inc", 9.5)), entities,
                                  PlaceIndex(), filer="0001023128")
    store.events[rec.id] = replace(rec, confidence="reported", first_claim_id=rec.id)
    n = await _decide(store, er("Kestrel & Drive", 9.6), entities)
    assert (n.state, n.event_id) == ("known", rec.id)


async def test_contrastive_names_the_known_event(entities):
    store = MemoryStore()
    ev = await index(store, Claim(**BASE), entities)
    cands = [store.events[ev.id]]
    assert novelty.contrastive("The Nimbus Games acquisition closes next year.", cands) == ev.id
    assert novelty.contrastive("Umbrella agreed to acquire Orbit Studios.", cands) is None
    page = "Umbrella agreed to acquire Orbit Studios, a year after the Nimbus Games acquisition."
    assert novelty.contrastive(page, cands, ["Orbit Studios"]) is None
    assert novelty.contrastive(page, cands, ["Nimbus"]) == ev.id
    ticker = replace(cands[0], subject_keys=("name:a",))
    page = "A. O. Smith agreed to acquire a rival in a deal, the company said."
    assert novelty.contrastive(page, [ticker], ["A. O. Smith"]) is None


async def test_reworded_copy_of_the_winning_page_pays_once():
    lane = Lane(check=True)
    await lane.sources()
    ev = await lane.submit("m1", T0, source_url="https://newsone.com/e1")
    await lane.step(T0 + 1000)
    assert lane.store.events[lane.event_of(ev)].stage == "announced"
    reworded = dict(headline="Acme Inc. to buy Beta Labs",
                    actors=[{"id_scheme": "other", "id": "acme", "role": "acquirer",
                             "name": "Acme Inc."},
                            {"id_scheme": "other", "id": "beta-labs", "role": "target",
                             "name": "Beta Labs"}])
    # The same page joins the event its first claim opened; a copy of it elsewhere has no
    # event prize left.
    same = await lane.submit("m3", T0 + 10_000, source_url="https://newsone.com/e1", **reworded)
    lane.page("https://wiretwo.org/e1", lane.fetcher.pages["https://newsone.com/e1"].text)
    copy = await lane.submit("m4", T0 + 10_000, source_url="https://wiretwo.org/e1", **reworded)
    await lane.step(T0 + 20_000)
    await lane.settle(T0 + 80 * HOUR_MS)
    assert lane.store.claims[same.id].reason == "known_event"
    assert lane.event_of(same) == lane.event_of(ev)
    assert lane.store.claims[copy.id].reason == "doc_prize_used"
    assert "m3" not in lane.paid() and "m4" not in lane.paid()


async def test_unestablished_registry_id_counts_as_known():
    from app.services.entities import EntityRecord

    idx = EntityIndex([EntityRecord("wikidata", "Q900", "Kestrel Partners", "company",
                                    status="unclear", origin="registry")])
    claim = dict(BASE, actors=[BASE["actors"][0], {"id_scheme": "wikidata", "id": "Q900",
                                                   "role": "target", "name": "Kestrel Partners"}])
    n = await _decide(MemoryStore(), claim, idx, trust=0.3)
    assert (n.state, n.route, n.reason) == ("known", None, "unclear_entity")
    assert (await _decide(MemoryStore(), claim, idx, trust=0.9)).state == "new"


async def test_a_name_only_one_day_event_dated_a_day_off_is_one_event(entities):
    store = MemoryStore()
    halt = dict(BASE, event_type="trading_halt", headline="Kestrel Labs halted", stage=None,
                actors=[other("Kestrel Labs", role="company")],
                facts=[{"field": "exchange", "value": "Nasdaq"}])
    await index(store, Claim(**halt), entities)
    day = Claim(**BASE).event_date
    late = dict(halt, event_date=(day + timedelta(days=1)).isoformat())
    assert (await _decide(store, late, entities)).state == "known"


async def test_a_ticker_written_as_the_company_is_the_same_event(entities, monkeypatch):
    from app.services import entities as entities_mod
    sec = entities_mod.SecNames()
    sec.update([("1494904", "GBLI", "Global Indemnity Group, LLC")])
    monkeypatch.setattr(entities_mod, "SEC_NAMES", sec)
    store = MemoryStore()
    ceo = [{"field": "person", "value": "Jessica Buss"}, {"field": "role", "value": "ceo"},
           {"field": "direction", "value": "appointed"}]
    first = dict(BASE, event_type="personnel", stage=None, headline="GBLI names CEO",
                 actors=[other("GBLI", role="company")], facts=ceo)
    await index(store, Claim(**first), entities)
    later = dict(first, headline="Global Indemnity Group names CEO",
                 actors=[other("Global Indemnity Group", role="company")])
    n = await _decide(store, later, entities)
    assert (n.state, n.reason) == ("known", "known_event")


@pytest.fixture
def rules(monkeypatch):
    for rule in (novelty.TYPE_CHECK, novelty.NAME_FORMS):
        monkeypatch.setitem(novelty.EVENT_LANE, rule, 1)


def _event(event_type, names, role, facts=(), day=0, category="sports"):
    d = Claim(**BASE).event_date + timedelta(days=day)
    return dict(BASE, event_type=event_type, category=category, stage=None, headline=" ".join(names),
                facts=list(facts), event_date=d.isoformat(),
                actors=[other(n, role=role) for n in names])


async def test_another_form_of_the_subjects_name_is_the_same_event(entities, rules):
    store = MemoryStore()
    await index(store, Claim(**_event("outage", ["FAA"], "provider", category="technology")),
                entities)
    long = _event("outage", ["Federal Aviation Administration (FAA)"], "provider",
                  category="technology")
    assert (await _decide(store, long, entities)).state == "known"
    # Initials alone never join: many names share them.
    spelled = _event("outage", ["Federal Aviation Administration"], "provider",
                     category="technology")
    assert (await _decide(store, spelled, entities)).state == "new"
    store = MemoryStore()
    await index(store, Claim(**_event("outage", ["Fedora Healthcare Solutions"], "provider",
                                      category="technology")), entities)
    assert (await _decide(store, _event("outage", ["Fairview Health Services"], "provider",
                                        category="technology"), entities)).state == "new"


async def test_a_person_named_by_surname_is_the_same_event(entities, rules):
    store = MemoryStore()
    office = [{"field": "office", "value": "head coach of RC Lens"}]
    await index(store, Claim(**_event("appointment", ["RC Lens and Didier Digard"], "appointee",
                                      office, category="politics")), entities)
    short = _event("appointment", ["Digard and Lens"], "appointee",
                   [{"field": "office", "value": "Lens manager"}], category="politics")
    assert (await _decide(store, short, entities)).state == "known"
    # Two full names that share a surname stay apart, and no surname rule for companies.
    store = MemoryStore()
    await index(store, Claim(**_event("appointment", ["John Smith"], "appointee", office,
                                      category="politics")), entities)
    jane = _event("appointment", ["Jane Smith"], "appointee",
                  [{"field": "office", "value": "mayor of Leeds"}], category="politics")
    assert (await _decide(store, jane, entities)).state == "new"


async def test_a_surname_is_only_the_persons_and_drops_a_generational_tail(entities, rules):
    store = MemoryStore()
    await index(store, Claim(**_event("injury", ["Derwin James Jr."], "player")), entities)
    assert (await _decide(store, _event("injury", ["Derwin James"], "player"),
                          entities)).state == "known"
    # Names that share a part around "and" are not one name.
    store = MemoryStore()
    await index(store, Claim(**_event("outage", ["Aya Gold & Silver"], "provider",
                                      category="technology")), entities)
    assert (await _decide(store, _event("outage", ["Americas Gold and Silver"], "provider",
                                        category="technology"), entities)).state == "new"
    # A one-word club never meets another club's name through the surname rule.
    store = MemoryStore()
    moved = _event("transfer", ["Harry Maguire"], "player",
                   [{"field": "to_team", "value": "Red Devils"}])
    moved["actors"].append(other("Red Devils", role="club"))
    await index(store, Claim(**moved), entities)
    other_move = _event("transfer", ["Anthony Mantha"], "player",
                        [{"field": "to_team", "value": "Devils"}])
    other_move["actors"].append(other("Devils", role="club"))
    assert (await _decide(store, other_move, entities)).state == "new"


async def test_without_the_start_names_meet_only_as_before(entities):
    store = MemoryStore()
    await index(store, Claim(**_event("outage", ["FAA"], "provider", category="technology")),
                entities)
    long = _event("outage", ["Federal Aviation Administration (FAA)"], "provider",
                  category="technology")
    assert (await _decide(store, long, entities)).state == "new"


async def test_a_match_result_is_both_sides_on_the_day(entities, rules):
    score = [{"field": "score", "value": "2-1"}]
    store = MemoryStore()
    await index(store, Claim(**_event("match_result", ["Ajax", "Twente"], "team", score)),
                entities)
    again = _event("match_result", ["Twente", "Ajax"], "team", score)
    assert (await _decide(store, again, entities)).state == "known"
    later = _event("match_result", ["Ajax", "Malmo"], "team", score, day=4)
    assert (await _decide(store, later, entities)).state == "new"
    rematch = _event("match_result", ["Ajax", "Twente"], "team", score, day=3)
    assert (await _decide(store, rematch, entities)).state == "new"
    n = await _decide(store, _event("match_result", ["Ajax"], "team", score), entities)
    assert (n.state, n.reason) == ("known", "invalid_schema")
    # A side written with or without a club word, or by one word of its name, is that side.
    store = MemoryStore()
    await index(store, Claim(**_event("match_result", ["Angel City FC", "Zebre Parma"], "team",
                                      score)), entities)
    short = _event("match_result", ["Angel City", "Zebre"], "team", score)
    assert (await _decide(store, short, entities)).state == "known"
    city = _event("match_result", ["Angel City", "Parma City"], "team", score)
    assert (await _decide(store, city, entities)).state == "new"


async def test_without_the_start_one_side_still_finds_a_match(entities):
    score = [{"field": "score", "value": "2-1"}]
    store = MemoryStore()
    await index(store, Claim(**_event("match_result", ["Ajax", "Twente"], "team", score)),
                entities)
    later = _event("match_result", ["Ajax", "Malmo"], "team", score, day=4)
    assert (await _decide(store, later, entities)).state == "known"


@pytest.fixture
def sides(monkeypatch):
    monkeypatch.setitem(novelty.EVENT_LANE, novelty.BOTH_SIDES, 1)


async def test_a_match_result_with_both_sides_meets_only_that_game(entities, sides):
    score = [{"field": "score", "value": "2-1"}]
    store = MemoryStore()
    first = await index(store, Claim(**_event("match_result", ["Bruins", "Flames"], "team",
                                              score)), entities)
    again = _event("match_result", ["Calgary Flames", "Boston Bruins"], "team", score)
    n = await _decide(store, again, entities)
    assert (n.state, n.event_id) == ("known", first.id)
    late = _event("match_result", ["Bruins", "Flames"], "team", score, day=1)
    assert (await _decide(store, late, entities)).state == "known"
    later = _event("match_result", ["Canucks", "Bruins"], "team", score, day=4)
    assert (await _decide(store, later, entities)).state == "new"
    rematch = _event("match_result", ["Bruins", "Flames"], "team", score, day=3)
    assert (await _decide(store, rematch, entities)).state == "new"
    # One side alone matches as before.
    n = await _decide(store, _event("match_result", ["Bruins"], "team", score, day=4),
                      entities)
    assert (n.state, n.event_id) == ("known", first.id)
    claim = Claim(**later)
    assert await novelty.find_known(store, claim, entities, PlaceIndex(), NOW_MS) is None
    assert await novelty.near_events(store, claim, entities, PlaceIndex(), (), NOW_MS) == []
    near = await novelty.near_events(store, Claim(**again), entities, PlaceIndex(), (), NOW_MS)
    assert [e.id for e in near] == [first.id]


async def test_a_one_team_event_within_a_day_still_takes_both_sides(entities, sides):
    score = [{"field": "score", "value": "2-1"}]
    store = MemoryStore()
    first = await index(store, Claim(**_event("match_result", ["Bruins"], "team", score)),
                        entities)
    both = _event("match_result", ["Flames", "Boston Bruins"], "team", score, day=1)
    n = await _decide(store, both, entities)
    assert (n.state, n.event_id) == ("known", first.id)
    later = _event("match_result", ["Canucks", "Bruins"], "team", score, day=4)
    assert (await _decide(store, later, entities)).state == "new"


async def test_without_the_start_both_sides_find_any_game_of_one(entities):
    score = [{"field": "score", "value": "2-1"}]
    store = MemoryStore()
    first = await index(store, Claim(**_event("match_result", ["Bruins", "Flames"], "team",
                                              score)), entities)
    later = _event("match_result", ["Canucks", "Bruins"], "team", score, day=4)
    n = await _decide(store, later, entities)
    assert (n.state, n.event_id) == ("known", first.id)
    near = await novelty.near_events(store, Claim(**later), entities, PlaceIndex(), (), NOW_MS)
    assert [e.id for e in near] == [first.id]


@pytest.fixture
def fold(monkeypatch):
    for rule in (novelty.NAME_FOLD, novelty.SIBLING_TYPES):
        monkeypatch.setitem(novelty.EVENT_LANE, rule, 1)


def _tech(event_type, name, role, day=0):
    return _event(event_type, [name], role, day=day, category="technology")


async def test_a_country_government_or_plain_word_never_splits_a_name(entities, fold):
    store = MemoryStore()
    first = await index(store, Claim(**_tech("security_incident", "Ministry for Rail and Roads",
                                             "company")), entities)
    for name in ("Britain's Ministry for Rail and Roads",
                 "UK government Ministry for Rail and Roads",
                 "The British government's Ministry for Rail and Roads",
                 "Ministry of Rail and Roads"):
        n = await _decide(store, _tech("security_incident", name, "company"), entities)
        assert (n.state, n.event_id) == ("known", first.id), name
    # A country is kept when one word is left.
    store = MemoryStore()
    await index(store, Claim(**_tech("outage", "Japan Airlines", "provider")), entities)
    assert (await _decide(store, _tech("outage", "Airlines", "provider"),
                          entities)).state == "new"
    store = MemoryStore()
    await index(store, Claim(**_event("transfer", ["Jalen Brooks"], "player")), entities)
    assert (await _decide(store, _event("transfer", ["Jalen Brooks Jr."], "player"),
                          entities)).state == "known"


async def test_initials_meet_only_where_a_name_writes_them(entities, fold):
    store = MemoryStore()
    short = await index(store, Claim(**_tech("security_incident", "MRR", "company")), entities)
    assert (await _decide(store, _tech("security_incident", "Ministry for Rail and Roads",
                                       "company"), entities)).state == "new"
    n = await _decide(store, _tech("security_incident",
                                   "The UK's Ministry for Rail and Roads (MRR)", "company"),
                      entities)
    assert (n.state, n.event_id) == ("known", short.id)
    # Two names written in full that share only their initials stay apart.
    store = MemoryStore()
    await index(store, Claim(**_tech("outage", "Marble Rock Restaurants (MRR)", "provider")),
                entities)
    assert (await _decide(store, _tech("outage", "Ministry for Rail and Roads (MRR)",
                                       "provider"), entities)).state == "new"


async def test_a_country_that_leaves_two_words_or_keys_the_type_is_kept(entities, fold):
    store = MemoryStore()
    await index(store, Claim(**_tech("outage", "Rail Signals", "provider")), entities)
    assert (await _decide(store, _tech("outage", "Hungary's Rail Signals", "provider"),
                          entities)).state == "new"
    ours, theirs = ["name:hungarys foreign exchange reserves"], ["name:foreign exchange reserves"]
    assert novelty._folds_meet(ours, theirs)
    assert not novelty._folds_meet(ours, theirs, countries=False)


async def test_a_related_type_a_day_off_is_the_same_event(entities, fold, monkeypatch):
    store = MemoryStore()
    first = await index(store, Claim(**_tech("security_incident", "Ministry for Rail and Roads",
                                             "company")), entities)
    later = _tech("outage", "Britain's Ministry of Rail and Roads", "provider", day=1)
    n = await _decide(store, later, entities)
    assert (n.state, n.event_id) == ("known", first.id)
    assert (await _decide(store, _tech("outage", "Ministry of Rail and Roads", "provider",
                                       day=3), entities)).state == "new"
    monkeypatch.setitem(novelty.EVENT_LANE, novelty.SIBLING_TYPES, 0)
    assert (await _decide(store, later, entities)).state == "new"


async def test_without_the_starts_folded_names_stay_apart(entities):
    store = MemoryStore()
    await index(store, Claim(**_tech("security_incident", "Ministry for Rail and Roads",
                                     "company")), entities)
    assert (await _decide(store, _tech("security_incident", "Ministry of Rail and Roads",
                                       "company"), entities)).state == "new"


async def test_contrastive_reads_initials_the_page_writes(entities):
    store = MemoryStore()
    ev = await index(store, Claim(**_tech("security_incident", "MRR", "company")), entities)
    cands = [store.events[ev.id]]
    page = ("The Ministry for Rail and Roads (MRR) said a cyber attack took its booking "
            "systems offline.")
    own = ["The Ministry for Rail and Roads"]
    assert novelty.contrastive(page, cands, own) is None
    assert novelty.contrastive(page, cands, own, forms=True) == ev.id
    page = "The Ministry for Rail and Roads said MRR staff saw a cyber attack."
    assert novelty.contrastive(page, cands, own, forms=True) is None


def test_a_partnership_does_not_meet_by_a_folded_shared_party():
    assert "partnership" in novelty.FOLD_SKIP
