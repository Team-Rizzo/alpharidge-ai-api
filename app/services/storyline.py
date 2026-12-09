"""Storylines (APP-683): file each analysed event under the running narratives it belongs to.

Ported from the sn45-sentiment worker. A narrative (table `narratives`: slug, keywords) matches
an event when one of its keywords appears, as a whole phrase, in the event's headline or
summary. Matches go in `event_narratives` (idempotent) and the best one is the event's
`storyline_id`; the narrative's event_count and last_article_at follow. At most MAX_PER_EVENT
narratives per event (most keyword hits first); no match means no storyline, never a default
one. No model call: this is keyword matching only.

The narratives are curated in the older pipeline's database; `sync_narratives` copies them
(by id, keywords only ever replaced from there) into this one, hourly.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence

from app import config

logger = logging.getLogger(__name__)

MAX_PER_EVENT = 2
REFRESH_S = 600
SYNC_S = 3600


@dataclass
class Narrative:
    id: int
    slug: str
    patterns: list


def compile_keywords(keywords) -> list:
    out = []
    for k in keywords or []:
        k = str(k).strip()
        if len(k) >= 3:
            out.append(re.compile(rf"(?<![\w]){re.escape(k)}(?![\w])", re.I))
    return out


def match(narratives: Sequence[Narrative], text: str) -> List[int]:
    scored = []
    for n in narratives:
        hits = sum(1 for p in n.patterns if p.search(text))
        if hits:
            scored.append((hits, n.id))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [i for _, i in scored[:MAX_PER_EVENT]]


class Storylines:
    def __init__(self, store):
        self.store = store
        self._n: List[Narrative] = []
        self._at = float("-inf")
        self._synced = float("-inf")

    async def _load(self) -> List[Narrative]:
        if time.monotonic() - self._at > REFRESH_S:
            rows = await self.store.narratives()
            self._n = [Narrative(r["id"], r["slug"], compile_keywords(r["keywords"])) for r in rows]
            self._at = time.monotonic()
        return self._n

    async def ids_for(self, title: Optional[str], summary: Optional[str]) -> List[int]:
        return match(await self._load(), f"{title or ''} {summary or ''}")

    async def file(self, event_id: int, title: Optional[str], summary: Optional[str]) -> List[int]:
        ids = await self.ids_for(title, summary)
        if ids:
            await self.store.link_storylines(event_id, ids)
        return ids

    async def sync(self) -> int:
        """Copy the older pipeline's live narratives here, hourly; 0 when not configured."""
        if time.monotonic() - self._synced < SYNC_S:
            return 0
        self._synced = time.monotonic()
        if not config.PRIORWIRE_LEGACY_DATABASE_URL:
            return 0
        from app.services.priorwire import _legacy_json

        try:
            rows = await _legacy_json(
                "SELECT coalesce(json_agg(json_build_object('id', id, 'slug', slug, 'name', name, "
                "'keywords', keywords, 'phase', phase)), '[]') FROM narratives WHERE phase <> 'dead'",
                20_000) or []
            n = await self.store.sync_narratives(rows)
            self._at = float("-inf")
            return n
        except Exception as e:
            logger.warning(f"[STORYLINE] narrative sync failed: {e!r}")
            return 0
