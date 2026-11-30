"""PriorWire's snapshot and similar-event search, for its server keys only (PRIORWIRE_KEYS)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from app import config
from app.routers.claims import get_store
from app.routers.product import get_entities
from app.services import enrich, priorwire
from app.services.store import Store
from app.utils.rate_limit import buckets

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/priorwire", tags=["priorwire"])


def keyed(bucket: str, keys: str = "PRIORWIRE_KEYS"):
    """A dependency giving the consumer a server key in config.<keys> belongs to: 401 for any
    other caller, 429 once that key is past the bucket's rate."""
    def consumer(request: Request) -> str:
        auth = request.headers.get("Authorization", "")
        key = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        digest = hashlib.sha256(key.encode()).hexdigest() if key else ""
        name = next((n for h, n in getattr(config, keys).items()
                     if digest and hmac.compare_digest(h, digest)), None)
        if name is None:
            raise HTTPException(status_code=401, detail="invalid_key")
        wait = buckets(bucket).take(name)
        if wait > 0:
            raise HTTPException(status_code=429, detail="rate_limited",
                                headers={"Retry-After": str(max(1, round(wait)))})
        return name
    return consumer


@router.get("/snapshot")
async def snapshot(view: str = "live", since: Optional[str] = None,
                   until: Optional[str] = None, who: str = Depends(keyed("priorwire")),
                   store: Store = Depends(get_store), entities=Depends(get_entities)):
    """The last 7 days' snapshot, or with `since` and `until` (ISO, at most a day apart) the
    same object for the events first seen in that window; a window before the first event
    also carries the older pipeline's events of it (app/services/priorwire_legacy.sql)."""
    if view not in priorwire.VIEWS:
        raise HTTPException(status_code=400, detail="bad_view")
    try:
        span = priorwire.window(since, until)
    except ValueError as e:
        detail = str(e) if str(e) in ("since_and_until", "bad_window") else "bad_time"
        raise HTTPException(status_code=400, detail=detail)
    if span and view != "live":
        raise HTTPException(status_code=400, detail="window_is_live_only")
    t0 = time.monotonic()
    body = await priorwire.snapshot(store, view, entities, span)
    logger.info(f"[PRIORWIRE] {who} view={view} since={since} until={until} bytes={len(body)} "
                f"ms={round((time.monotonic() - t0) * 1000)}")
    return Response(content=body, media_type="application/json",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})


@router.get("/similar")
async def similar(event_id: Optional[int] = None, q: Optional[str] = None, limit: int = 20,
                  who: str = Depends(keyed("priorwire_search")),
                  store: Store = Depends(get_store)):
    """Published events like an event (`event_id`) or a text (`q`), closest first."""
    if (event_id is None) == (q is None or not q.strip()):
        raise HTTPException(status_code=400, detail="event_id_or_q")
    try:
        items = await priorwire.similar(store, event_id, q.strip() if q else None, limit,
                                        time.time_ns() // 1_000_000)
    except LookupError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except enrich.CallFailed:
        raise HTTPException(status_code=502, detail="embed_failed")
    logger.info(f"[PRIORWIRE] {who} similar {'q' if q else f'event={event_id}'} "
                f"n={len(items)}")
    return {"items": items}
