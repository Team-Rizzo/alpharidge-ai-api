-- Where an analysed subject is, past its country and region, as the model names it.
ALTER TABLE "analysis" ADD COLUMN IF NOT EXISTS "locality" TEXT,
    ADD COLUMN IF NOT EXISTS "site" TEXT,
    ADD COLUMN IF NOT EXISTS "place_kind" TEXT;
