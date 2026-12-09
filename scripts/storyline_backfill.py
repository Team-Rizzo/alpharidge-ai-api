"""File analysed events under storylines (keyword matching, no model call).

Takes done events with no storyline_id, newest first, in small batches with a pause between them
(the API's database is shared with the live path). A dry run (the default) only counts matches.
Safe to run again: events already filed are skipped, and links are idempotent.

    python scripts/storyline_backfill.py            # count
    python scripts/storyline_backfill.py --apply    # file them

DATABASE_URL and PRIORWIRE_LEGACY_DATABASE_URL come from the environment or the repo's .env.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402,F401  (loads .env)
from app.services import storyline  # noqa: E402
from app.services.store import PrismaStore  # noqa: E402

BATCH = 500
PAUSE_S = 0.5
SELECT = (
    "SELECT e.id, e.canonical_title AS title, a.summary FROM events e JOIN analysis a "
    "ON a.subject_kind = 'event' AND a.subject_id = e.id AND a.status = 'done' "
    "WHERE e.storyline_id IS NULL AND e.id < $1 ORDER BY e.id DESC LIMIT $2")


async def run(db, store, apply: bool, batch: int = BATCH, pause_s: float = PAUSE_S) -> dict:
    sl = storyline.Storylines(store)
    if apply:
        await sl.sync()
    seen = matched = 0
    last = 2 ** 31 - 1
    while True:
        rows = await db.query_raw(SELECT, last, batch)
        if not rows:
            break
        for r in rows:
            last = min(last, int(r["id"]))
            seen += 1
            ids = await (sl.file(int(r["id"]), r["title"], r["summary"]) if apply
                         else sl.ids_for(r["title"], r["summary"]))
            matched += bool(ids)
        print(f"seen {seen}, matched {matched}", flush=True)
        await asyncio.sleep(pause_s if apply else 0)
    return {"seen": seen, "matched": matched, "applied": apply}


async def main_async(args) -> None:
    from prisma import Prisma

    db = Prisma()
    await db.connect()
    try:
        print(await run(db, PrismaStore(db), args.apply, args.batch))
    finally:
        await db.disconnect()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--apply", action="store_true", help="file the events (default: dry run)")
    p.add_argument("--batch", type=int, default=BATCH)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
