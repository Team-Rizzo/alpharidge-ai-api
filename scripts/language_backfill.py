"""Record the page language (analysis.detected_language) on events analysed before it was kept.

The language is detected from the event's headline and its first claim's quote (the page's own
words, in the page's language), locally and with no model call. Events that already have a
language are left alone, so it is safe to run again. A dry run (the default) only counts.

    python scripts/language_backfill.py            # count by language
    python scripts/language_backfill.py --apply    # write them

DATABASE_URL comes from the environment or the repo's .env, as for the API.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402,F401  (loads .env)
from app.services import market  # noqa: E402

BATCH = 500
SELECT = (
    "SELECT a.subject_id, e.canonical_title AS title, c.payload->>'headline' AS headline, "
    "c.payload->>'quote' AS quote FROM analysis a JOIN events e ON e.id = a.subject_id "
    "LEFT JOIN claim c ON c.id = e.first_claim_id "
    "WHERE a.subject_kind = 'event' AND a.status = 'done' AND a.detected_language IS NULL "
    "ORDER BY a.subject_id LIMIT $1")


def language_of(row: dict) -> str:
    return market.detect_language(row.get("headline") or row.get("title"), row.get("quote"))


async def run(db, apply: bool, batch: int = BATCH) -> dict:
    counts: Counter = Counter()
    while True:
        rows = await db.query_raw(SELECT, batch)
        if not rows:
            break
        by_lang: dict = {}
        for r in rows:
            lang = language_of(r)
            counts[lang] += 1
            by_lang.setdefault(lang, []).append(int(r["subject_id"]))
        if not apply:
            # a dry run would see the same rows again: count one batch's worth only
            return {"sampled": sum(counts.values()), "by_language": dict(counts.most_common(15)),
                    "applied": False}
        for lang, ids in by_lang.items():
            await db.execute_raw(
                "UPDATE analysis SET detected_language = $1 WHERE subject_kind = 'event' "
                "AND detected_language IS NULL AND subject_id = ANY($2::bigint[])", lang, ids)
        print(f"written {sum(counts.values())}", flush=True)
    return {"written": sum(counts.values()), "by_language": dict(counts.most_common(15)),
            "applied": True}


async def main_async(args) -> None:
    from prisma import Prisma

    db = Prisma()
    await db.connect()
    try:
        print(await run(db, args.apply, args.batch))
    finally:
        await db.disconnect()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--apply", action="store_true", help="write the languages (default: dry run)")
    p.add_argument("--batch", type=int, default=BATCH)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
