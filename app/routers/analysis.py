"""GET /analysis: done analyses of published events and feed items, oldest first, for its own
server keys only (ANALYSIS_KEYS; PriorWire's keys are not taken here), with its own rate bucket.

Query: since (a cursor from a previous page's "next"; absent from the start), kind (event or
feed_item; absent for both), limit (default 200, at most 500). A cursor is
"<done_at_ms>:<subject_kind>:<subject_id>"; items come in (done_at, subject_kind, subject_id)
order after it. "next" is the last item's cursor, or `since` again when the page is empty, so
a client polls with it. A row is listed once it was saved five minutes ago (store.DONE_LAG_MS),
and an event's only while it is published and not held; an event shown again after a hold is
saved again, so it comes once more after the cursor.

    {"items": [{
        "subject_kind": "event" | "feed_item",
        "subject_id": int,
        "url": str | null,            # an event's first claim page once that claim settles
                                      # (PRIORWIRE_SOURCES), else null; a feed item's url
        "title": str | null,          # an event's headline, a feed item's title
        "outlet": str | null,         # a feed item's feed outlet
        "published_at": iso | null,   # when an event was published here, when an item was
        "first_seen_at": iso | null,
        "done_at": iso,
        "lang": str | null,
        "confidence": str | null,     # an event's confidence when analysed
        "summary": str | null,
        "sentiment": "positive" | "negative" | "neutral" | "mixed" | null,
        "sentiment_score": float | null,
        "country": str | null,        # ISO 3166-1 alpha-2
        "region": str | null,
        "locality": str | null,       # city, town or district
        "site": str | null,
        "place_kind": "event" | "organization" | null,
        "parties": [{"name", "role", "side": "from" | "to" | "peer" | "subject",
                     "country", "region", "locality"}] | null,
        "market_sentiment": str | null,
        "overall_sentiment_score": float | null,
        "sector_symbol": str | null,
        "sector_id": int | null,
        "impact_level": str | null,
        "content_type": str | null,
        "factual_confidence": str | null,
        "event_type": str | null,     # the market answer, not the event's own type
        "primary_geo": str | null,
        "market_relevant": float | null,
        "is_sponsored": bool | null,
        "credibility_flag": str | null,
        "staleness_flag": str | null,
        "detected_language": str | null,
        "mentioned_assets": [str],
        "assets": [{"ticker", "yahoo_ticker", "asset_name", "asset_class", "direction",
                    "magnitude", "confidence", "relevance_score", "is_primary_subject",
                    "sentiment_score", "resolved_via", "evidence": {"hits", "in_title"},
                    "decisions": {"about", "direction", "magnitude"}}] | null,
        "candidates": [{"symbol", "name", "asset_class", "yahoo_ticker", "sector", "via",
                        "hits", "in_title"}] | null,
        "decisions": {<question name>: float | {<option>: float}} | null,
        "analysis_version": str | null,
        "model": str | null,
        "transport": str | null,
        "cost_usd": float,            # what the row's calls cost, USD
        "embedding": [float] | null,  # 384 dimensions
        "event": {"id": int, "event_type": str, "category": str, "confidence": str,
                  "event_date": "YYYY-MM-DD"} | null
     }],
     "next": str | null}

The market fields are null where the market questions were not asked (market_relevant null);
a feed item analysed without them still carries detected_language.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from app import config
from app.routers.claims import get_store
from app.routers.priorwire import keyed
from app.services.store import EVENT, FEED_ITEM, MARKET_FIELDS, Store
from app.utils.clock import iso

logger = logging.getLogger(__name__)

router = APIRouter(tags=["analysis"])

LIMIT, LIMIT_MAX = 200, 500
_CURSOR = re.compile(r"(\d{1,15}):(event|feed_item):(\d{1,19})")


def cursor_of(d: dict) -> str:
    return f"{d['done_ms']}:{d['subject_kind']}:{d['subject_id']}"


def item(d: dict) -> dict:
    out = {"subject_kind": d["subject_kind"], "subject_id": d["subject_id"], "url": d["url"],
           "title": d["title"], "outlet": d.get("outlet"),
           "published_at": iso(d["published_ms"]), "first_seen_at": iso(d["first_seen_ms"]),
           "done_at": iso(d["done_ms"]), "lang": d["lang"]}
    for k in ("confidence", "summary", "sentiment", "sentiment_score", "country", "region",
              "locality", "site", "place_kind", "parties"):
        out[k] = d[k]
    for k in MARKET_FIELDS:
        out[k] = d.get(k)
    out["mentioned_assets"] = list(d.get("mentioned_assets") or ())
    for k in ("analysis_version", "model", "transport", "cost_usd", "embedding"):
        out[k] = d.get(k)
    out["event"] = d.get("event") if d["subject_kind"] == EVENT else None
    return out


@router.get("/analysis")
async def analysis(since: Optional[str] = None, kind: Optional[str] = None, limit: int = LIMIT,
                   who: str = Depends(keyed("analysis", "ANALYSIS_KEYS")), store: Store = Depends(get_store)):
    if kind not in (None, EVENT, FEED_ITEM):
        raise HTTPException(status_code=400, detail="bad_kind")
    after = None
    if since:
        m = _CURSOR.fullmatch(since.strip())
        if m is None:
            raise HTTPException(status_code=400, detail="bad_cursor")
        after = (int(m.group(1)), m.group(2), int(m.group(3)))
    rows = await store.analysis_page(kind, after, max(1, min(limit, LIMIT_MAX)),
                                     time.time_ns() // 1_000_000,
                                     settled_only=config.PRIORWIRE_SOURCES != "now")
    logger.info(f"[ANALYSIS] {who} kind={kind or 'all'} n={len(rows)}")
    return {"items": [item(d) for d in rows],
            "next": cursor_of(rows[-1]) if rows else (since or None)}
