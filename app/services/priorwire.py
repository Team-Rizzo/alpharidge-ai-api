"""PriorWire's snapshot: the published events of the last 7 days with their reports, sources,
details and enrichment, plus coverage stats (priorwire.sql). Read only; PriorWire shapes it into
its own files."""

from __future__ import annotations

import asyncio
import gzip
import json
import time
from pathlib import Path
from typing import Dict, Optional, Tuple

from app import config
from app.services import enrich, product

SQL = (Path(__file__).with_name("priorwire.sql")).read_text()
# The Free view: the same snapshot as it stood this many days ago.
VIEWS = {"live": 0, "free": 30}
TIMEOUT_MS = 90_000
SHOWN = {"settle": "c.settle_at <= now()", "now": "true"}

_cache: Dict[str, Tuple[float, bytes]] = {}
_locks: Dict[str, asyncio.Lock] = {}


def query(shift_days: int = 0, sources: Optional[str] = None) -> str:
    """The snapshot SQL, `shift_days` in the past, with the source rule applied."""
    shown = SHOWN.get(sources or config.PRIORWIRE_SOURCES)
    if shown is None:
        raise ValueError(f"PRIORWIRE_SOURCES must be one of {sorted(SHOWN)}")
    sql = SQL.replace("{shown}", shown)
    if shift_days:
        sql = sql.replace("now()", f"(now() - interval '{int(shift_days)} days')")
    return sql


def with_kinds(data: dict) -> dict:
    """Each report's source kind (press_release, aggregator or news), read from its page, which
    the snapshot carries only for this and never serves."""
    for e in (data or {}).get("events") or ():
        for r in e.get("reports") or ():
            page = r.pop("_page", None)
            r["kind"] = product.source_kind(page) if page else None
    return data


async def snapshot(store, view: str) -> bytes:
    """The view's snapshot as gzipped JSON, cached for PRIORWIRE_CACHE_S."""
    hit = _cache.get(view)
    if hit and time.monotonic() - hit[0] < config.PRIORWIRE_CACHE_S:
        return hit[1]
    async with _locks.setdefault(view, asyncio.Lock()):
        hit = _cache.get(view)
        if hit and time.monotonic() - hit[0] < config.PRIORWIRE_CACHE_S:
            return hit[1]
        data = with_kinds(await store.read_only_json(query(VIEWS[view]), TIMEOUT_MS))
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
