"""PriorWire's snapshot, for its server keys only (PRIORWIRE_KEYS)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from app import config
from app.routers.claims import get_store
from app.services import priorwire
from app.services.store import Store
from app.utils.rate_limit import buckets

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/priorwire", tags=["priorwire"])


def consumer(request: Request) -> str:
    """The consumer a server key belongs to; 401 for any other caller, 429 past its rate."""
    auth = request.headers.get("Authorization", "")
    key = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    digest = hashlib.sha256(key.encode()).hexdigest() if key else ""
    name = next((n for h, n in config.PRIORWIRE_KEYS.items()
                 if digest and hmac.compare_digest(h, digest)), None)
    if name is None:
        raise HTTPException(status_code=401, detail="invalid_key")
    wait = buckets("priorwire").take(name)
    if wait > 0:
        raise HTTPException(status_code=429, detail="rate_limited",
                            headers={"Retry-After": str(max(1, round(wait)))})
    return name


@router.get("/snapshot")
async def snapshot(view: str = "live", who: str = Depends(consumer),
                   store: Store = Depends(get_store)):
    if view not in priorwire.VIEWS:
        raise HTTPException(status_code=400, detail="bad_view")
    t0 = time.monotonic()
    body = await priorwire.snapshot(store, view)
    logger.info(f"[PRIORWIRE] {who} view={view} bytes={len(body)} "
                f"ms={round((time.monotonic() - t0) * 1000)}")
    return Response(content=body, media_type="application/json",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})
