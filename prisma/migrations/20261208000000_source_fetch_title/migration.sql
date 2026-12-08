-- The headline a fetched page declares; stored for the product, not shown.
ALTER TABLE "source_fetch" ADD COLUMN IF NOT EXISTS "title" TEXT;
