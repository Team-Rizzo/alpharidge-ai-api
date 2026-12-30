"""PriorWire's snapshot: the published events of the last 7 days with their reports, sources,
details, enrichment and market analysis, the analysed feed items of the window as context, plus
coverage stats (priorwire.sql). Read only; PriorWire shapes it into its own files."""

from __future__ import annotations

import asyncio
import gzip
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

from alpharidge_ai.schema import Actor

from app import config
from app.services import enrich, novelty, product
from app.services.entities import normalize_name

SQL = (Path(__file__).with_name("priorwire.sql")).read_text()
LEGACY_SQL = (Path(__file__).with_name("priorwire_legacy.sql")).read_text()
# The Free view: the same snapshot as it stood this many days ago.
VIEWS = {"live": 0, "free": 30}
TIMEOUT_MS = 90_000
SHOWN = {"settle": "c.settle_at <= now()", "now": "true"}
# A window (since, until) is at most this long; the default window is the last 7 days.
WINDOW_MAX = timedelta(days=1)
# The market fields a snapshot event or context item carries (of store.MARKET_FIELDS).
MARKET = ("market_sentiment", "overall_sentiment_score", "sector_symbol", "sector_id",
          "impact_level", "content_type", "factual_confidence", "event_type", "primary_geo",
          "market_relevant", "is_sponsored", "credibility_flag", "staleness_flag",
          "mentioned_assets", "assets")
# Assets go without their per-asset answers and evidence (both stay on /analysis).
_MARKET_SQL = "json_build_object(" + ", ".join(
    f"'{f}', x.{f}" if f != "assets" else
    "'assets', (select json_agg(a - 'decisions' - 'evidence') "
    "from jsonb_array_elements(x.assets) a)"
    for f in MARKET) + ")"

_cache: Dict[str, Tuple[float, bytes]] = {}
_locks: Dict[str, asyncio.Lock] = {}


def window(since: Optional[str], until: Optional[str]) -> Optional[Tuple[datetime, datetime]]:
    """The (since, until] window of two ISO timestamps, or None for neither; ValueError unless
    both are given, since is before until and the window is at most WINDOW_MAX."""
    if since is None and until is None:
        return None
    if since is None or until is None:
        raise ValueError("since_and_until")
    a, b = (datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (since, until))
    a, b = (t if t.tzinfo else t.replace(tzinfo=timezone.utc) for t in (a, b))
    if not a < b <= a + WINDOW_MAX:
        raise ValueError("bad_window")
    return a, b


def query(shift_days: int = 0, sources: Optional[str] = None,
          span: Optional[Tuple[datetime, datetime]] = None) -> str:
    """The snapshot SQL, `shift_days` in the past or for events first seen in `span`, with the
    source rule applied."""
    shown = SHOWN.get(sources or config.PRIORWIRE_SOURCES)
    if shown is None:
        raise ValueError(f"PRIORWIRE_SOURCES must be one of {sorted(SHOWN)}")
    since, until = ((f"'{t.astimezone(timezone.utc).isoformat()}'::timestamptz" for t in span)
                    if span else ("now() - interval '7 days'", "now()"))
    sql = (SQL.replace("{shown}", shown).replace("{market}", _MARKET_SQL)
           .replace("{since}", since).replace("{until}", until))
    if shift_days:
        sql = sql.replace("now()", f"(now() - interval '{int(shift_days)} days')")
    return sql


def _ts(t: datetime) -> str:
    return f"'{t.astimezone(timezone.utc).isoformat()}'::timestamptz"


def legacy_query(span: Tuple[datetime, datetime], v4_start: datetime) -> str:
    """The older pipeline's events in `span`, before this API's first event."""
    since, until = span
    return (LEGACY_SQL.replace("{since}", _ts(since)).replace("{until}", _ts(until))
            .replace("{v4_start}", _ts(v4_start)))


_legacy_db = None
_legacy_lock = asyncio.Lock()


async def _legacy_json(sql: str, timeout_ms: int):
    global _legacy_db
    from prisma import Prisma

    async with _legacy_lock:
        if _legacy_db is None:
            db = Prisma(datasource={"url": config.PRIORWIRE_LEGACY_DATABASE_URL})
            await db.connect()
            _legacy_db = db
    async with _legacy_db.tx(timeout=timedelta(milliseconds=timeout_ms + 5_000)) as tx:
        await tx.execute_raw("SET TRANSACTION READ ONLY")
        await tx.execute_raw(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        rows = await tx.query_raw(sql)
    value = next(iter(rows[0].values())) if rows else None
    return json.loads(value) if isinstance(value, str) else value


async def with_legacy(data: dict, span: Tuple[datetime, datetime], fetch=None) -> dict:
    """A window's snapshot plus the older pipeline's events in it, when it starts before this
    API's first event: marked "pipeline": "legacy", with their sources."""
    first = (data.get("gaps") or {}).get("first_event")
    if not first or not config.PRIORWIRE_LEGACY_DATABASE_URL:
        return data
    v4_start = datetime.fromisoformat(str(first).replace("Z", "+00:00"))
    if span[0] >= v4_start:
        return data
    old = await (fetch or _legacy_json)(legacy_query(span, v4_start), TIMEOUT_MS) or {}
    data["events"] = (data.get("events") or []) + (old.get("events") or [])
    data["sources"] = (data.get("sources") or []) + (old.get("sources") or [])
    data["legacy"] = {"events": len(old.get("events") or []), "before": first}
    return data


def _entity(entities, a: dict) -> Optional[dict]:
    try:
        actor = Actor(id=a.get("id") or a.get("name"), id_scheme=a.get("scheme") or "other",
                      name=a.get("name"), role=a.get("role") or "subject")
    except ValueError:
        return None
    link = entities.link(actor) if entities is not None else None
    rec = link.entity if link is not None else None
    return {"id": rec.key, "name": rec.name, "kind": rec.kind} if rec is not None else None


def annotate(data: dict, entities=None) -> dict:
    """Each report's source kind (press_release, aggregator or news), read from its page and
    the release wire that page credits, which the snapshot carries only for this and never
    serves; each actor's linked entity, if any;
    each enrichment party's actor (its id), when it names one."""
    for e in (data or {}).get("events") or ():
        for r in e.get("reports") or ():
            page, wire = r.pop("_page", None), r.pop("_wire", False)
            r["kind"] = (product.PRESS_RELEASE if wire else product.source_kind(page)) if page \
                else None
        actors = (e.get("detail") or {}).get("actors") or ()
        for a in actors:
            a["entity"] = _entity(entities, a)
        for p in (e.get("enrichment") or {}).get("parties") or ():
            p["actor_id"] = _actor(actors, p.get("name"))
    return data


def _actor(actors, name) -> Optional[str]:
    """The id of the actor a party's name names, as written or folded."""
    if not name:
        return None
    key = normalize_name(name)
    for a in actors:
        n = a.get("name") or a.get("id")
        if n and (normalize_name(n) == key or novelty._folds_meet([f"name:{key}"],
                                                                  [f"name:{normalize_name(n)}"])):
            return a.get("id") or n
    return None


async def snapshot(store, view: str, entities=None,
                   span: Optional[Tuple[datetime, datetime]] = None) -> bytes:
    """The view's snapshot as gzipped JSON, cached for PRIORWIRE_CACHE_S; a window's is not
    cached."""
    if span:
        data = await with_legacy(await store.read_only_json(query(span=span), TIMEOUT_MS), span)
        data = annotate(data, entities)
        return gzip.compress(json.dumps(data, separators=(",", ":")).encode(), 6)
    hit = _cache.get(view)
    if hit and time.monotonic() - hit[0] < config.PRIORWIRE_CACHE_S:
        return hit[1]
    async with _locks.setdefault(view, asyncio.Lock()):
        hit = _cache.get(view)
        if hit and time.monotonic() - hit[0] < config.PRIORWIRE_CACHE_S:
            return hit[1]
        data = annotate(await store.read_only_json(query(VIEWS[view]), TIMEOUT_MS), entities)
        body = gzip.compress(json.dumps(data, separators=(",", ":")).encode(), 6)
        _cache[view] = (time.monotonic(), body)
        return body


QUERY_MAX = 300
SIMILAR_MAX = 50
_router = None


async def similar(store, event_id: Optional[int], q: Optional[str], limit: int,
                  now_ms: int) -> list:
    """Published events nearest an event, or a text query embedded as enrichment embeds an
    event; a query's cost counts toward the enrichment spend."""
    global _router
    vector = None
    if q is not None:
        if not enrich.enabled():
            raise LookupError("search_off")
        if await enrich.Spend(store).over(now_ms):
            raise LookupError("search_paused")
        _router = _router or enrich.make_router()
        s = config.ENRICH
        vector, cost = await _router.embed(
            {"model": s["EMBED_MODEL"], "input": q[:QUERY_MAX],
             "provider": {"allow_fallbacks": False,
                          "max_price": {"prompt": s["EMBED_MAX_PROMPT"]}}},
            s["EMBED_MAX_PROMPT"])
        await enrich.Spend(store).add(now_ms, cost)
    return await store.similar_events(event_id, vector, max(1, min(limit, SIMILAR_MAX)), now_ms)
