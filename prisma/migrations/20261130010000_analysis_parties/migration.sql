-- The named parties of an analysed event, each with its role, side and where it is based.
ALTER TABLE "analysis" ADD COLUMN IF NOT EXISTS "parties" JSONB;
