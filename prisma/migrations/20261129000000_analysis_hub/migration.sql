-- Feeds the scraper polls, one row per feed.
CREATE TABLE "feed" (
    "id" SERIAL NOT NULL,
    "kind" TEXT NOT NULL,
    "url" TEXT,
    "handle" TEXT,
    "outlet" TEXT NOT NULL,
    "category" TEXT,
    "trust" DOUBLE PRECISION,
    "lang" TEXT,
    "enabled" BOOLEAN NOT NULL DEFAULT true,
    "last_polled_at" TIMESTAMPTZ(3),
    "error" TEXT,
    "created_at" TIMESTAMPTZ(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "feed_pkey" PRIMARY KEY ("id")
);
-- Prisma can't express this one.
CREATE UNIQUE INDEX "feed_kind_target_key" ON "feed"("kind", (COALESCE("url", "handle")));

-- Items read from feeds, one per page (url_norm, app/services/feeds.py). event_id and claim_id
-- are set when the page is already a claim's.
CREATE TABLE "feed_item" (
    "id" BIGSERIAL NOT NULL,
    "feed_id" INTEGER,
    "kind" TEXT NOT NULL,
    "url" TEXT NOT NULL,
    "url_norm" TEXT NOT NULL,
    "title" TEXT,
    "summary" TEXT,
    "text" TEXT,
    "published_at" TIMESTAMPTZ(3),
    "first_seen_at" TIMESTAMPTZ(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "lang" TEXT,
    "event_id" INTEGER,
    "claim_id" BIGINT,
    "extras" JSONB,
    "created_at" TIMESTAMPTZ(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "feed_item_pkey" PRIMARY KEY ("id"),
    CONSTRAINT "feed_item_feed_id_fkey" FOREIGN KEY ("feed_id") REFERENCES "feed"("id")
        ON DELETE SET NULL ON UPDATE CASCADE
);
CREATE UNIQUE INDEX "feed_item_url_norm_key" ON "feed_item"("url_norm");
CREATE INDEX "idx_feed_item_first_seen" ON "feed_item"("first_seen_at");
CREATE INDEX "idx_feed_item_published" ON "feed_item"("published_at");
CREATE INDEX "idx_feed_item_event" ON "feed_item"("event_id");

-- One analysis per published event or feed item: the work row, the basic fields (summary,
-- sentiment, place, embedding) and, when the market questions were asked, the market fields.
CREATE TABLE "analysis" (
    "subject_kind" TEXT NOT NULL,
    "subject_id" BIGINT NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'pending',
    "backfill" BOOLEAN NOT NULL DEFAULT false,
    "attempts" INTEGER NOT NULL DEFAULT 0,
    "run_at" TIMESTAMPTZ(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "locked_at" TIMESTAMPTZ(3),
    "cost_usd" DOUBLE PRECISION NOT NULL DEFAULT 0,
    "error" TEXT,
    "created_at" TIMESTAMPTZ(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "done_at" TIMESTAMPTZ(3),
    "confidence" TEXT,
    "summary" TEXT,
    "sentiment" TEXT,
    "sentiment_score" DOUBLE PRECISION,
    "country" TEXT,
    "region" TEXT,
    "embedding" vector(384),
    "market_sentiment" TEXT,
    "overall_sentiment_score" DOUBLE PRECISION,
    "sector_symbol" TEXT,
    "sector_id" INTEGER,
    "impact_level" TEXT,
    "content_type" TEXT,
    "factual_confidence" TEXT,
    "event_type" TEXT,
    "primary_geo" TEXT,
    "market_relevant" DOUBLE PRECISION,
    "is_sponsored" BOOLEAN,
    "credibility_flag" TEXT,
    "staleness_flag" TEXT,
    "detected_language" TEXT,
    "mentioned_assets" TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    "assets" JSONB,
    "candidates" JSONB,
    "decisions" JSONB,
    "analysis_version" TEXT,
    "model" TEXT,
    "transport" TEXT,
    CONSTRAINT "analysis_pkey" PRIMARY KEY ("subject_kind", "subject_id")
);
CREATE INDEX "idx_analysis_due" ON "analysis"("subject_kind", "status", "backfill", "run_at");
CREATE INDEX "idx_analysis_done" ON "analysis"("done_at", "subject_kind", "subject_id")
    WHERE "status" = 'done';

-- Analysis spend per UTC day and scope (event, feed).
CREATE TABLE "analysis_spend" (
    "day" DATE NOT NULL,
    "scope" TEXT NOT NULL,
    "usd" DOUBLE PRECISION NOT NULL DEFAULT 0,
    "calls" INTEGER NOT NULL DEFAULT 0,
    CONSTRAINT "analysis_spend_pkey" PRIMARY KEY ("day", "scope")
);

-- Event enrichment so far, with the summary, sentiment label and embedding it wrote to the
-- event. event_enrichment and enrichment_spend stay as they are and are no longer written.
INSERT INTO "analysis" ("subject_kind", "subject_id", "status", "backfill", "attempts", "run_at",
    "cost_usd", "error", "created_at", "done_at", "confidence", "summary", "sentiment",
    "sentiment_score", "country", "region", "embedding", "analysis_version")
SELECT 'event', x."event_id",
    CASE WHEN x."status" = 'running' THEN 'pending' ELSE x."status" END,
    x."backfill", x."attempts", x."run_at", x."cost_usd", x."error", x."created_at", x."done_at",
    x."confidence",
    CASE WHEN x."status" = 'done' THEN e."summary" END,
    CASE WHEN x."status" = 'done' THEN e."sentiment" END,
    x."sentiment_score", x."country", x."region",
    CASE WHEN x."status" = 'done' THEN e."embedding" END,
    CASE WHEN x."status" = 'done' THEN 'basic' END
FROM "event_enrichment" x JOIN "events" e ON e."id" = x."event_id";

INSERT INTO "analysis_spend" ("day", "scope", "usd", "calls")
SELECT "day", 'event', "usd", "calls" FROM "enrichment_spend";

CREATE INDEX "idx_analysis_embedding" ON "analysis" USING hnsw ("embedding" vector_cosine_ops);
