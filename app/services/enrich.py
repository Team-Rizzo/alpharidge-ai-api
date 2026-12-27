"""Analysis of published events and feed items: a summary, sentiment and place read from the
page by one model call, plus a search embedding; with the private market data loaded
(app/services/market.py), the market questions in the same call where the text names a
candidate asset.

Off unless EL_ENRICH_OPENROUTER_KEY is set (app.config.ENRICH has the rest). Every request pins
its model, refuses fallbacks and carries a max price; each call's reported cost counts toward
its scope's daily cap (events, feed items) past which that scope pauses. A feed item is queued
once first seen EL_FEED_SETTLE_S ago; one whose page is already a claim's, or that is not in
English, is skipped without a call, and items of the last week are linked to claims that come
later on their page. Analysis never touches claims, pay or the product feed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Optional, Tuple

import httpx

from alpharidge_ai.verify.fetch import BLOCKED
from app import config
from app.services import feeds, market, quality, storyline
from app.services.store import (
    EVENT, FEED_ITEM, WON, AnalysisRow, EventRecord, FeedItem, Store,
)

logger = logging.getLogger(__name__)

CONFIRMED, REPORTED, UNVERIFIED = "confirmed", "reported", "unverified"
SENTIMENTS = ("positive", "negative", "neutral", "mixed")
DONE, FAILED, SKIPPED = "done", "failed", "skipped"
# Spend scope of each subject kind.
SCOPE = {EVENT: "event", FEED_ITEM: "feed"}
EMBED_DIM = 384
LEASE_MS = 180_000
DISCOVER_S = 60
DISCOVER_LIMIT = 500
RELINK_S = 600
SUMMARY_MAX = 800
RETRY_MAX_S = 6 * 3600
# Pages tried after the event's own cannot be read.
OTHER_PAGES_MAX = 2
# A call the router refused (no credit, max price, no model) waits this long and keeps its
# attempt.
REFUSED_WAIT_S = 1800
# Refusals with no answered call in between for this long raise one alarm.
REFUSED_ALARM_S = 3600

# The place fields beyond country and region, and the kinds of place.
PLACE = ("locality", "site", "place_kind")
PLACE_KINDS = ("event", "organization")
# A party's role, and its end of the relation: from (acquirer) and to (target), peers, or a
# subject that is neither end (a transferred player).
PARTY_ROLES = {
    "acquirer": "from", "target": "to", "investor": "from", "investee": "to",
    "imposer": "from", "regulator": "from", "regulated": "to", "plaintiff": "from",
    "defendant": "to", "supplier": "from", "customer": "to", "from_club": "from",
    "to_club": "to", "attacker": "from", "victim": "to", "partner": "peer", "team": "peer",
    "party": "peer", "player": "subject"}
PARTIES_MAX = 6

SYSTEM = (
    "You enrich one news event from the page text. Reply with JSON only: "
    '{"summary": str, "sentiment": {"label": "positive"|"negative"|"neutral"|"mixed", '
    '"score": float}, "country": str|null, "region": str|null, "locality": str|null, "site": str|null, '
    '"place_kind": "event"|"organization"|null, "parties": [{"name": str, "role": str, '
    '"country": str|null, "region": str|null, "locality": str|null}]}. '
    "summary: 1-2 factual sentences on what happened, who, and when, from the page only. "
    "sentiment: tone of the event for its main subject, score -1 to 1. "
    "country: ISO 3166-1 alpha-2 of the country where the event happens: where the company, "
    "body or people it is about act, not where the publisher is. Most events have one. null "
    "only when the event genuinely involves two or more countries as parties (one country "
    "sanctioning a company in another, a company buying one in another country) or is global. "
    "Place: country, region, locality and site are one place: where the event physically takes "
    "place when the page says so (a plant, store, office or site opening, a project, mine or "
    "field site, a signing, a court or regulator ruling, a launch at a venue, a match, a strike, "
    "an outage, a fire, an election), even when the subject is based elsewhere; only when the "
    "page gives no place for the event itself, where the main subject is based. "
    "A press-release dateline (a place followed by a date and a release wire: \"TORONTO, Dec. 8, "
    "2026 (GLOBE NEWSWIRE) --\", \"VANCOUVER, BC /PRNewswire/ --\", \"(Newsfile Corp.)\", \"/CNW/\") "
    "is where the issuing company is based: use it only with place_kind \"organization\", "
    "never as the place of the event. A news report's dateline (\"PATNA:\", "
    "\"CINCINNATI (AP) --\") is where the reporter was: use it when the event happens there: a "
    "match, a fire, or a vote, decision or announcement of a parliament, government, ministry, "
    "court or head of state that sits in that city (a national government acts in its capital). "
    "Not for an event elsewhere or with no place, such as a company's results. "
    "region: first-level subdivision (state, province) in English when country is set and the "
    "page names it or the locality makes it certain (Houston: Texas), else null. "
    "locality: the most specific named populated place (city, town, district) in English, when "
    "country is set and the body text names it as above, else null; null when two places share "
    "the name and nothing on the page settles which. site: a named site there (port, plant, "
    "mine, stadium, airport, data centre, court, headquarters building), else null. "
    "place_kind: \"event\" when the place is where the event physically happens, "
    "\"organization\" when the page gives no place for the event and it is where the main "
    "subject is based, null when no locality or region is given. "
    "parties: when the event is between two or more named parties (companies, governments, "
    "bodies, clubs, people), each one, at most 6, else []. name as the page writes it; role "
    "one of " + ", ".join(sorted(PARTY_ROLES)) + "; country, region and locality where that "
    "party is based, with the same rules as above, only when the page says so or the name "
    "itself says so (\"the German finance ministry\"), never from what you know of it.")


class CallFailed(Exception):
    """A call that returned nothing usable; `refused` when the router turned it away (max
    price, no endpoint, no credit); `cost` what an answered call cost all the same."""

    def __init__(self, what: str, refused: bool = False, cost: float = 0.0):
        super().__init__(what)
        self.refused = refused
        self.cost = cost


class PageFailed(CallFailed):
    """A page that could not be read, and the fetcher's reason."""

    def __init__(self, what: str, reason: Optional[str] = None):
        super().__init__(what)
        self.reason = reason


def enabled() -> bool:
    return bool(config.ENRICH_KEY)


def check_settings() -> None:
    """Models must be pinned slugs, never a router alias."""
    for k in ("MODEL", "EMBED_MODEL"):
        slug = config.ENRICH[k]
        if not slug or slug.startswith("~") or slug.endswith("latest") or "/" not in slug:
            raise RuntimeError(f"EL_ENRICH_{k} must be a pinned model slug, not {slug!r}")


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def utc_day(ms: int) -> date:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date()


def _provider(**prices) -> dict:
    return {"allow_fallbacks": False, "max_price": prices}


def _cost(usage: dict, prompt_max: float, completion_max: float = 0.0) -> float:
    """The call's reported cost, else its tokens at the max prices."""
    c = usage.get("cost")
    if isinstance(c, (int, float)) and not isinstance(c, bool) and c >= 0:
        return float(c)
    p = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
    o = usage.get("completion_tokens") or usage.get("output_tokens") or 0
    return (p * prompt_max + o * completion_max) / 1e6


class Router:
    """OpenRouter calls: chat and embeddings. Each returns (result, cost)."""

    def __init__(self, key: str, url: str, timeout_s: float,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.url = url
        self.client = httpx.AsyncClient(
            timeout=timeout_s, transport=transport,
            headers={"authorization": f"Bearer {key}", "content-type": "application/json"})

    async def _post(self, path: str, body: dict) -> dict:
        try:
            r = await self.client.post(self.url + path, json=body)
        except httpx.HTTPError as e:
            raise CallFailed(f"{body['model']}: {type(e).__name__}") from None
        if r.status_code >= 400:
            refused = r.status_code in (402, 404) or "max price" in r.text.lower()
            raise CallFailed(f"{body['model']}: HTTP {r.status_code}", refused=refused)
        try:
            return r.json()
        except ValueError:
            raise CallFailed(f"{body['model']}: not JSON") from None

    async def chat(self, body: dict, prompt_max: float, completion_max: float
                   ) -> Tuple[dict, float]:
        got = await self._post("/v1/chat/completions", body)
        cost = _cost(got.get("usage") or {}, prompt_max, completion_max)
        if ((got.get("choices") or [{}])[0] or {}).get("finish_reason") == "length":
            raise CallFailed(f"{body['model']}: answer cut off", cost=cost)
        try:
            text = got["choices"][0]["message"]["content"].strip().strip("`")
            out = json.loads(text[text.find("{"):text.rfind("}") + 1])
        except (KeyError, IndexError, TypeError, AttributeError, ValueError):
            raise CallFailed(f"{body['model']}: no JSON answer", cost=cost) from None
        if not isinstance(out, dict):
            raise CallFailed(f"{body['model']}: no JSON answer", cost=cost)
        return out, cost

    async def embed(self, body: dict, prompt_max: float) -> Tuple[list, float]:
        got = await self._post("/v1/embeddings", body)
        try:
            vec = [float(v) for v in got["data"][0]["embedding"]]
        except (KeyError, IndexError, TypeError, ValueError):
            raise CallFailed(f"{body['model']}: no embedding") from None
        if len(vec) != EMBED_DIM:
            raise CallFailed(f"{body['model']}: {len(vec)} dimensions")
        return vec, _cost(got.get("usage") or {}, prompt_max)


# What is analysed

@dataclass
class Subject:
    """An event or feed item as the requests see it."""
    kind: str
    id: int
    title: str
    url: str
    text: str
    published_ms: Optional[int] = None
    first_seen_ms: Optional[int] = None
    category: Optional[str] = None
    trust: Optional[float] = None
    event: Optional[EventRecord] = None
    outlet: Optional[str] = None
    # The text is only the claim's quote: no page of the event could be read.
    quoted: bool = False


# Requests

def page_state(s: Subject) -> list:
    if s.event is not None:
        ev = s.event
        head = [f"Event: {ev.headline}", f"Type: {ev.event_type}",
                f"Date: {ev.event_date.isoformat()}"]
    else:
        when = (datetime.fromtimestamp(s.published_ms / 1000, tz=timezone.utc).date().isoformat()
                if s.published_ms else "unknown")
        head = [f"Title: {s.title}", f"Outlet: {s.outlet or 'unknown'}", f"Date: {when}"]
    label = ("Passage quoted from the page (the rest could not be read; add nothing to it):"
             if s.quoted else "Page text:")
    return head + [f"URL: {s.url}", label, s.text[:config.ENRICH["PAGE_CHARS"]]]


def _price() -> dict:
    s = config.ENRICH
    return _provider(prompt=s["MAX_PROMPT"], completion=s["MAX_COMPLETION"])


def chat_body(s: Subject) -> dict:
    return {"model": config.ENRICH["MODEL"], "temperature": 0, "max_tokens": 600,
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": "\n".join(page_state(s))}],
            "reasoning": {"effort": "minimal"}, "response_format": {"type": "json_object"},
            "usage": {"include": True}, "provider": _price()}


def market_body(data: market.MarketData, s: Subject, qs: dict) -> dict:
    text = market.state(data, s.title, s.published_ms, s.text)
    return {"model": config.ENRICH["MODEL"], "max_tokens": config.MARKET["MAX_TOKENS"],
            "messages": [{"role": "system", "content": data.prompt["system"]},
                         {"role": "user", "content": market.message(data, text, qs)}],
            "reasoning": {"effort": "low", "exclude": True},
            "response_format": market.response_format(data, qs),
            "usage": {"include": True}, "provider": _price()}


def embed_body(title: str, summary: Optional[str]) -> dict:
    s = config.ENRICH
    text = title + (f". {summary}" if summary else "")
    return {"model": s["EMBED_MODEL"], "input": text,
            "provider": _provider(prompt=s["EMBED_MAX_PROMPT"])}


def market_on(s: Subject) -> bool:
    return s.kind == FEED_ITEM or s.category in config.MARKET["CATEGORIES"]


# The answers

def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse(out: dict) -> dict:
    """The model's JSON as clean fields; anything malformed is None."""
    summary = out.get("summary")
    summary = " ".join(summary.split())[:SUMMARY_MAX] if isinstance(summary, str) else None
    sent = out.get("sentiment") if isinstance(out.get("sentiment"), dict) else {}
    label = sent.get("label") if sent.get("label") in SENTIMENTS else None
    score = _num(sent.get("score"))
    score = max(-1.0, min(1.0, score)) if score is not None and label else None
    country = out.get("country")
    country = country.strip().upper() if isinstance(country, str) else None
    country = country if country and re.fullmatch(r"[A-Z]{2}", country) else None
    region = out.get("region")
    region = " ".join(region.split())[:100] if isinstance(region, str) and country else None
    place = {f: " ".join(out[f].split())[:100] or None
             if isinstance(out.get(f), str) and country else None for f in PLACE[:2]}
    kind = out.get("place_kind")
    place["place_kind"] = kind if kind in PLACE_KINDS and country else None
    return {"summary": summary or None, "sentiment": label, "score": score,
            "country": country, "region": region or None, **place,
            "parties": parties(out.get("parties"))}


def _iso2(v) -> Optional[str]:
    v = v.strip().upper() if isinstance(v, str) else None
    return v if v and re.fullmatch(r"[A-Z]{2}", v) else None


def _words(v) -> Optional[str]:
    return " ".join(v.split())[:100] or None if isinstance(v, str) else None


def parties(raw) -> Optional[list]:
    """At most PARTIES_MAX named parties with a known role, each once, and its side; a place
    part only under a country; None for fewer than two."""
    out, seen = [], set()
    for p in raw if isinstance(raw, list) else ():
        name = _words(p.get("name")) if isinstance(p, dict) else None
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        role = p.get("role") if p.get("role") in PARTY_ROLES else "party"
        country = _iso2(p.get("country"))
        out.append({"name": name, "role": role, "side": PARTY_ROLES[role], "country": country,
                    "region": _words(p.get("region")) if country else None,
                    "locality": _words(p.get("locality")) if country else None})
        if len(out) == PARTIES_MAX:
            break
    return out if len(out) >= 2 else None


# Which events and feed items

async def qualifies(store: Store, ev: EventRecord, owner: Optional[str]) -> bool:
    """Confirmed and reported events; a scoop (unverified with no first claim) when its
    coldkey's pay multiplier is at least SCOOP_QUALITY_MIN over at least SCOOP_MIN_JUDGED
    decided claims. Never a line or a labelled event."""
    if ev.hold is not None or ev.publish_ms is None:
        return False
    if ev.confidence in (CONFIRMED, REPORTED):
        return True
    if ev.confidence != UNVERIFIED or ev.first_claim_id is not None or not owner:
        return False
    mult, judged = await quality.pay_standing_of(store, owner)
    return (judged >= config.ENRICH["SCOOP_MIN_JUDGED"]
            and mult >= config.ENRICH["SCOOP_QUALITY_MIN"])


async def scoop_owner(store: Store, ev: EventRecord) -> Optional[str]:
    scoops = [c for c in await store.claims_for_event(ev.id, WON) if c.route == "scoop"]
    first = min(scoops, key=lambda c: c.id, default=None)
    return (first.coldkey or first.hotkey) if first else None


def feed_on() -> bool:
    return config.ENRICH["FEED_DAILY_USD"] > 0


async def discover(store: Store, now_ms: int, since_ms: Optional[int] = None,
                   limit: int = DISCOVER_LIMIT, backfill: bool = False,
                   dry_run: bool = False) -> Tuple[int, int]:
    """Queue the published events that have no row yet: pending when they qualify, else
    skipped (reopened once they are confirmed or reported). Returns (queued, skipped)."""
    if since_ms is None:
        since_ms = now_ms - int(config.ENRICH["LOOKBACK_H"] * 3_600_000)
    found = await store.enrich_candidates((CONFIRMED, REPORTED), since_ms, now_ms, limit)
    yes, no = [], []
    for ev, owner in found:
        (yes if await qualifies(store, ev, owner) else no).append(ev.id)
    if dry_run:
        return len(yes), len(no)
    if not backfill:
        await store.reopen_analyses((CONFIRMED, REPORTED), now_ms)
    return (await store.add_analyses(EVENT, yes, now_ms, backfill=backfill),
            await store.add_analyses(EVENT, no, now_ms, backfill=backfill, status=SKIPPED))


async def discover_feed(store: Store, now_ms: int, limit: int = DISCOVER_LIMIT) -> int:
    """Queue the feed items first seen in the lookback, at least FEED_SETTLE_S ago so their
    text has landed, that have no row yet, while feed analysis is on."""
    settle_s = config.ENRICH["FEED_SETTLE_S"]
    if not feed_on():
        return 0
    since_ms = now_ms - int(config.ENRICH["LOOKBACK_H"] * 3_600_000)
    ids = await store.feed_item_candidates(since_ms, now_ms - int(settle_s * 1000), limit)
    return await store.add_analyses(FEED_ITEM, ids, now_ms)


# The work

async def _source_claim(ev: EventRecord, store: Store):
    row = await store.get_claim(ev.first_claim_id) if ev.first_claim_id is not None else None
    if row is None:
        scoops = [c for c in await store.claims_for_event(ev.id, WON) if c.route == "scoop"]
        row = min(scoops, key=lambda c: c.id, default=None)
    return row


async def _read(url: str, received_ms: int) -> Tuple[str, str, Optional[int]]:
    """A page's final URL, text and publish time."""
    from app.services import verifier

    v = verifier.get_verifier()
    page = v.cache.get(url, received_ms) or await v.fetcher.fetch(url)
    if not page.ok or not page.text.strip():
        raise PageFailed(f"page: {page.reason or 'no text'}", page.reason)
    published = int(page.published_at.timestamp() * 1000) if page.published_at else None
    return page.final_url or url, page.text, published


async def _other_page(store: Store, ev: EventRecord, row
                      ) -> Optional[Tuple[str, str, Optional[int]]]:
    """The first readable page among the event's other trusted ones."""
    from app.services import product

    pages = (await product.sources_of(store, [ev])).get(ev.id, ())
    for url in [p["url"] for p in pages if p["url"] != row.source_url][:OTHER_PAGES_MAX]:
        try:
            return await _read(url, row.received_ms)
        except PageFailed:
            continue
    return None


async def _event_subject(store: Store, ev: EventRecord, attempt: int = 1) -> Subject:
    """The event with the page it rests on (its first claim's, else its scoop's). When that
    page is blocked, or failed before, another trusted page of the event stands in, else the
    claim's quote."""
    row = await _source_claim(ev, store)
    if row is None:
        raise CallFailed("no source claim")
    quoted = False
    try:
        url, text, published = await _read(row.source_url, row.received_ms)
    except PageFailed as e:
        if e.reason != BLOCKED and attempt < 2:
            raise
        other = await _other_page(store, ev, row)
        quote = str((row.payload or {}).get("quote") or "").strip()
        if other is None and not quote:
            raise
        quoted = other is None
        url, text, published = other or (row.source_url, quote, None)
    return Subject(EVENT, ev.id, ev.headline, url, text, published_ms=published,
                   first_seen_ms=ev.first_seen_ms, category=ev.category, trust=row.trust,
                   event=ev, quoted=quoted)


def language(item: FeedItem) -> str:
    """The feed's language when it has one, else detected from the text, or from the title and
    summary when there is no text."""
    if item.feed_lang:
        return item.feed_lang.strip().lower().replace("_", "-").split("-")[0]
    if item.text and item.text.strip():
        return market.detect_language(None, item.text)
    return market.detect_language(item.title, item.summary)


def _item_subject(item: FeedItem) -> Subject:
    text = item.text or item.summary or ""
    return Subject(FEED_ITEM, item.id, item.title or "", item.url, text,
                   published_ms=item.published_ms, first_seen_ms=item.first_seen_ms,
                   trust=item.trust, outlet=item.outlet)


class Spend:
    """Each scope's spend for the day, read from the store and added to after each call."""

    def __init__(self, store: Store):
        self.store = store
        self._alarmed: dict = {}
        self._refused_since: Optional[int] = None
        self._refusal_alarmed = False

    def refused(self, now_ms: int, why: str) -> None:
        if self._refused_since is None:
            self._refused_since = now_ms
        if not self._refusal_alarmed and now_ms - self._refused_since >= REFUSED_ALARM_S * 1000:
            self._refusal_alarmed = True
            logger.error(f"[ALARM] enrich_refused: every call refused for "
                         f"{(now_ms - self._refused_since) // 60_000} min ({why}); check the "
                         f"key's credit and the pinned models")

    def answered(self) -> None:
        self._refused_since, self._refusal_alarmed = None, False

    async def today(self, now_ms: int, scope: str = "event") -> float:
        return await self.store.analysis_spend(utc_day(now_ms), scope)

    async def add(self, now_ms: int, usd: float, scope: str = "event") -> None:
        if usd > 0:
            await self.store.add_analysis_spend(utc_day(now_ms), scope, usd)

    async def over(self, now_ms: int, scope: str = "event") -> bool:
        spent, cap = await self.today(now_ms, scope), cap_of(scope)
        if spent < cap:
            return False
        day = utc_day(now_ms)
        if self._alarmed.get(scope) != day:
            self._alarmed[scope] = day
            kind = "enrich_spend" if scope == "event" else f"{scope}_spend"
            logger.error(f"[ALARM] {kind}: ${spent:.4f} spent on {day}, cap "
                         f"${cap:.2f}; {scope} analysis paused until the next UTC day")
        return True


def cap_of(scope: str) -> float:
    return config.ENRICH["DAILY_USD" if scope == "event" else "FEED_DAILY_USD"]


def _logged(s: Subject, model: str, cost: float) -> float:
    logger.info(f"[ENRICH] {s.kind} {s.id} {model} cost ${cost:.7f}")
    return cost


def _retry_ms(now_ms: int, attempts: int) -> int:
    wait = min(RETRY_MAX_S, config.ENRICH["RETRY_S"] * 2 ** max(0, attempts - 1))
    return now_ms + int(wait * 1000)


async def _skip(store: Store, row: AnalysisRow, now_ms: int, why: Optional[str] = None,
                **fields) -> str:
    await store.finish_analysis(replace(row, status=SKIPPED, error=why, done_ms=now_ms,
                                        **fields))
    return SKIPPED


async def _ask(router: Router, s: Subject) -> Tuple[dict, dict, str, float]:
    """One chat call: the market questions when the data is loaded, the subject may be asked
    them and its text names a candidate, else the basic fields. Returns the parsed fields, the
    market fields, the analysis version and the cost."""
    c = config.ENRICH
    data = market.get() if market_on(s) else None
    cands = (data.finder.find(s.title, s.text[:config.MARKET["BODY_CHARS"]],
                              config.MARKET["MAX_ASSETS"]) if data else [])
    if not cands:
        got, cost = await router.chat(chat_body(s), c["MAX_PROMPT"], c["MAX_COMPLETION"])
        return parse(got), {}, "basic", _logged(s, c["MODEL"], cost)
    qs = market.questions_for(data, cands)
    got, cost = await router.chat(market_body(data, s, qs), c["MAX_PROMPT"], c["MAX_COMPLETION"])
    _logged(s, c["MODEL"], cost)
    raw = got.get(data.prompt["questions_key"])
    article, asset = market.missing(data, raw, qs)
    if article or asset > market.ASSET_MISSING_MAX:
        logger.warning(f"[ENRICH] {s.kind} {s.id}: {article} article and {asset} asset "
                       f"answers missing; basic fields only")
        return parse(got), {}, "basic", cost
    ans = market.normalise(raw, qs)
    fields = market.build(data, cands, ans, trust=s.trust, published_ms=s.published_ms,
                          found_ms=s.first_seen_ms,
                          lang=market.detect_language(s.title, s.text))
    return parse(got), fields, data.version, cost


async def enrich_one(store: Store, router: Router, spend: Spend, row: AnalysisRow,
                     now_ms: Optional[int] = None) -> str:
    """Analyse one taken row; returns its outcome (done, skipped, failed or retry)."""
    from alpharidge_ai.verify.fetch import Paced

    now_ms = now_ms or _now_ms()
    c = config.ENRICH
    scope, kind, sid = SCOPE[row.subject_kind], row.subject_kind, row.subject_id
    ev = item = None
    lang = None
    if kind == EVENT:
        ev = await store.get_event(sid)
        owner = (await scoop_owner(store, ev)
                 if ev is not None and ev.first_claim_id is None else None)
        if ev is None or not await qualifies(store, ev, owner):
            return await _skip(store, row, now_ms)
    else:
        item = await store.get_feed_item(sid)
        if item is None:
            return await _skip(store, row, now_ms, "gone")
        claim = await feeds.claim_of(store, item)
        if claim is not None:
            await store.link_feed_item(item.id, claim.id, claim.event_id)
            return await _skip(store, row, now_ms, "dup_claim")
        if not (item.title or item.text or item.summary):
            return await _skip(store, row, now_ms, "no_text")
        lang = language(item)
        if lang != "en":
            return await _skip(store, row, now_ms, f"lang_{lang}",
                               market={"detected_language": lang})
    last = row.attempts >= c["MAX_ATTEMPTS"]
    cost, out, fields, version, vec, error = 0.0, None, {}, None, None, None
    try:
        s = await _event_subject(store, ev, row.attempts) if ev is not None else _item_subject(item)
        out, fields, version, c1 = await _ask(router, s)
        cost += c1
        if ev is not None:
            # The page's own language, kept on every analysed event (APP-681).
            lang = fields.get("detected_language") or market.detect_language(s.title, s.text)
        if not out["summary"]:
            raise CallFailed(f"{c['MODEL']}: no summary")
        vec, c2 = await router.embed(embed_body(s.title, out["summary"]), c["EMBED_MAX_PROMPT"])
        cost += _logged(s, c["EMBED_MODEL"], c2)
    except Paced as e:
        await spend.add(now_ms, cost, scope)
        await store.defer_analysis(kind, sid, row.attempts, now_ms + int(e.wait_s * 1000) + 1,
                                   "paced", count=False)
        return "retry"
    except CallFailed as e:
        cost += e.cost
        if e.refused:
            await spend.add(now_ms, cost, scope)
            spend.refused(now_ms, str(e))
            logger.warning(f"[ENRICH] {kind} {sid} refused: {e}; retrying in {REFUSED_WAIT_S}s")
            await store.defer_analysis(kind, sid, row.attempts, now_ms + REFUSED_WAIT_S * 1000,
                                       str(e)[:300], count=False)
            return "retry"
        error = str(e)[:300]
    except Exception as e:
        error = repr(e)[:300]
    await spend.add(now_ms, cost, scope)
    if error is not None and not (last and out is not None and out["summary"]):
        if not last:
            logger.warning(f"[ENRICH] {kind} {sid} attempt {row.attempts}: {error}")
            await store.defer_analysis(kind, sid, row.attempts, _retry_ms(now_ms, row.attempts),
                                       error)
            return "retry"
        logger.warning(f"[ENRICH] {kind} {sid} failed after {row.attempts} attempts: {error}")
        await store.finish_analysis(replace(row, status=FAILED, error=error,
                                            cost_usd=row.cost_usd + cost, done_ms=now_ms))
        return FAILED
    spend.answered()
    if lang is not None and not fields:
        fields = {"detected_language": lang}
    done = replace(row, status=DONE, confidence=ev.confidence if ev is not None else None,
                   summary=out["summary"], sentiment=out["sentiment"],
                   sentiment_score=out["score"], country=out["country"], region=out["region"],
                   **{f: out[f] for f in PLACE}, parties=out["parties"],
                   cost_usd=row.cost_usd + cost, error=error, done_ms=now_ms, market=fields,
                   analysis_version=version, model=c["MODEL"], transport="chat")
    if not await store.finish_analysis(done, vec):
        logger.warning(f"[ENRICH] {kind} {sid}: row moved on, result dropped")
    elif ev is not None:
        try:   # keyword matching only, never a reason to fail the analysis
            await storylines_of(store).file(ev.id, ev.headline, out["summary"])
        except Exception as e:
            logger.warning(f"[STORYLINE] event {ev.id}: {e!r}")
    return DONE


async def run_once(store: Store, router: Router, spend: Spend, now_ms: int) -> int:
    """One pass: per scope under its day's cap, take due rows and analyse them."""
    rows = []
    for kind in (EVENT, FEED_ITEM):
        scope = SCOPE[kind]
        if kind == FEED_ITEM and not feed_on():
            continue
        if await spend.over(now_ms, scope):
            continue
        backfill = (kind == EVENT and await spend.today(now_ms, scope)
                    < config.ENRICH["BACKFILL_DAILY_USD"])
        rows += await store.take_analyses(kind, config.ENRICH["CONCURRENCY"], LEASE_MS, now_ms,
                                          backfill)
    got = await asyncio.gather(*(enrich_one(store, router, spend, r, now_ms) for r in rows),
                               return_exceptions=True)
    for r, g in zip(rows, got):
        if isinstance(g, BaseException):
            logger.warning(f"[ENRICH] {r.subject_kind} {r.subject_id}: {g!r}")
    return len(rows)


_storylines: dict = {}


def storylines_of(store: Store) -> storyline.Storylines:
    """The storyline matcher of a store (one per store, so the narratives load once)."""
    if id(store) not in _storylines:
        _storylines.clear()
        _storylines[id(store)] = storyline.Storylines(store)
    return _storylines[id(store)]


def make_router() -> Router:
    return Router(config.ENRICH_KEY, config.ENRICH["URL"], config.ENRICH["TIMEOUT_S"])


async def run_forever(store: Store) -> None:
    check_settings()
    router, spend, last_discover = make_router(), Spend(store), 0.0
    data = market.get()
    await market.refresh_profiles()
    last_relink = time.monotonic()
    logger.info(f"[ENRICH] on: {config.ENRICH['MODEL']}, cap "
                f"${config.ENRICH['DAILY_USD']:.2f}/day events, "
                f"${config.ENRICH['FEED_DAILY_USD']:.2f}/day feed items, market "
                f"{data.version if data else 'off'}")
    while True:
        try:
            now_ms = _now_ms()
            await market.refresh_profiles()
            await storylines_of(store).sync()
            if feed_on() and time.monotonic() - last_relink >= RELINK_S:
                last_relink = time.monotonic()
                await feeds.relink(store, now_ms)
            if time.monotonic() - last_discover >= DISCOVER_S:
                last_discover = time.monotonic()
                await discover(store, now_ms)
                await discover_feed(store, now_ms)
            await run_once(store, router, spend, now_ms)
        except Exception as e:
            logger.error(f"[ENRICH] pass failed: {e!r}")
        await asyncio.sleep(config.ENRICH["INTERVAL_S"])
