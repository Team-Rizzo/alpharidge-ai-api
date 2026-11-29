"""Feed items: the URL rule that makes one item per page, and the match to claims."""

from __future__ import annotations

from typing import List, Optional, Sequence
from urllib.parse import unquote_plus, urlsplit

from app.services.store import ClaimRow, FeedItem, Store

# Query parameters dropped besides every utm_* one, compared lower case.
TRACKING = frozenset({
    "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "yclid", "igshid", "mc_cid",
    "mc_eid", "_hsenc", "_hsmi", "mkt_tok", "ref_src", "cmpid", "ocid", "smid", "sr_share",
    "guccounter", "guce_referrer", "guce_referrer_sig"})


def url_norm(url: str) -> str:
    """One form per page, the key feed_item.url_norm is unique on. In order:

    1. strip surrounding whitespace and split as scheme://netloc/path?query#fragment;
    2. lower-case the scheme and the netloc (host and any port);
    3. drop the fragment;
    4. split the query on "&" and drop each part whose key (the text before the first "=",
       percent- and plus-decoded, lower case) starts with "utm_" or is in TRACKING; the parts
       kept stay as written and in their order;
    5. drop one trailing "/" from the path (so a bare host has an empty path);
    6. join as scheme://netloc + path, then "?" + query when any part is left.

    Nothing else changes: no www stripping, no percent re-encoding, no sorting. A string with no
    scheme or host is returned stripped and otherwise unchanged.
    """
    raw = (url or "").strip()
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return raw
    kept = [q for q in parts.query.split("&") if q and not _tracking(q)]
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    out = f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"
    return out + ("?" + "&".join(kept) if kept else "")


def _tracking(part: str) -> bool:
    key = unquote_plus(part.split("=", 1)[0]).lower()
    return key.startswith("utm_") or key in TRACKING


def url_forms(url: str) -> List[str]:
    """Spellings a claim may have stored for the page that normalise as it does: as given,
    normalised, and normalised with a trailing slash on the path."""
    raw, norm = (url or "").strip(), url_norm(url)
    out = {raw, norm}
    if "://" in norm:
        base, q = (norm.split("?", 1) + [""])[:2]
        out.add(base + "/" + (f"?{q}" if q else ""))
    return sorted(u for u in out if u)


def _first(item: FeedItem, claims: Sequence[ClaimRow]) -> Optional[ClaimRow]:
    found = [c for c in claims if url_norm(c.source_url) == item.url_norm]
    return min(found, key=lambda c: (c.event_id is None, c.id), default=None)


async def claim_of(store: Store, item: FeedItem) -> Optional[ClaimRow]:
    """The first claim on the item's page, if any: an exact source_url lookup over its
    spellings, kept only where the claim's URL normalises to the item's."""
    return _first(item, await store.claims_at_urls(url_forms(item.url)))


RELINK_DAYS = 7
RELINK_BATCH = 1000


async def relink(store: Store, now_ms: int) -> int:
    """Link the feed items of the last RELINK_DAYS that have no event to a claim on their
    page that came since; returns how many changed."""
    since, after, n = now_ms - RELINK_DAYS * 86_400_000, None, 0
    while True:
        items = await store.unlinked_feed_items(since, after, RELINK_BATCH)
        if not items:
            return n
        after = (items[-1].first_seen_ms or 0, items[-1].id)
        claims = await store.claims_at_urls(sorted({u for it in items for u in url_forms(it.url)}))
        for it in items:
            c = _first(it, claims)
            if c is not None and (c.id, c.event_id) != (it.claim_id, it.event_id):
                await store.link_feed_item(it.id, c.id, c.event_id)
                n += 1
