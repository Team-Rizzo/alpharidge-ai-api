-- PriorWire's older events, read only, from the earlier article pipeline's database
-- (PRIORWIRE_LEGACY_DATABASE_URL, app/services/priorwire.py). That pipeline grouped crawled news
-- articles into events; nothing confirmed them. Only a group of articles from two or more outlets,
-- of a named type, whose articles fall within 21 days of each other is served, and only one the
-- pipeline logged before this API's first event ({v4_start}). An event's time is its first
-- article's publish date (most carry the date only), not when the pipeline logged it, which was
-- often months later; last_article_at is its last article's. The window is [since, until) on the
-- first. Ids are offset by 1,000,000,000 so they never meet this API's; a source's id is its
-- host's hash in the same range. Its summary is the analysed one-liner (else the publisher's
-- description) of the article whose headline shares the most words with the event's title,
-- the latest on a tie; with none shared, the first article's.
with art as (
  select ea.event_id from news_articles n join event_articles ea on ea.article_id = n.id
  where n.published >= {since} and n.published < {until} and n.published < {v4_start}
),
ev as (
  select e.*, g.p, g.pmax from events e
  join lateral (select min(n.published) p, max(n.published) pmax, count(distinct n.source) hosts from event_articles ea
                join news_articles n on n.id = ea.article_id where ea.event_id = e.id) g on true
  where e.id in (select event_id from art) and e.article_count >= 2 and e.event_type <> 'other'
    and e.first_seen_at < {v4_start}
    and g.p >= {since} and g.p < {until} and g.p < {v4_start} and g.hosts >= 2 and g.pmax - g.p <= interval '21 days'
  order by g.p desc
  limit 60000
),
rep as (
  select distinct on (ea.event_id, n.url) ea.event_id, n.id article_id, n.url, n.published, n.source host, n.extra->>'language' lang,
    1000000000 + (hashtext(coalesce(n.source, '')) & 1073741823) src,
    (select nullif(btrim(regexp_replace(coalesce(nullif(a.analysis_data->'chart_summary'->>'one_liner', ''), n.summary, ''),
                                        '\s+', ' ', 'g')), '')
     from news_article_analysis a where a.article_id = n.id) blurb,
    (select count(distinct w) from regexp_split_to_table(lower(coalesce(n.title, '')), '[^a-z0-9]+') w
     where length(w) >= 3 and w not in ('the', 'and', 'for', 'with', 'from', 'that', 'this', 'into', 'over', 'after',
                                        'its', 'are', 'was', 'has', 'have', 'will', 'says', 'new')
       and w = any(regexp_split_to_array(lower(coalesce(ev.canonical_title, '')), '[^a-z0-9]+'))) score,
    (select left(q->>'text', 300) from news_article_analysis a,
       jsonb_array_elements(case when jsonb_typeof(a.analysis_data->'quotes') = 'array'
                                 then a.analysis_data->'quotes' else '[]'::jsonb end) q
     where a.article_id = n.id and q->>'text' <> '' limit 1) quote
  from event_articles ea join ev on ev.id = ea.event_id join news_articles n on n.id = ea.article_id
  order by ea.event_id, n.url, n.published, n.id
)
select json_build_object(
  'events', (select coalesce(json_agg(json_build_object(
      'id', 1000000000 + ev.id, 'legacy_id', ev.id, 'pipeline', 'legacy', 'tier', 'legacy',
      'title', ev.canonical_title,
      'category', case
        when ev.sector_symbol in ('TECH', 'SCIENCE') or ev.event_type in ('product_launch', 'security_incident') then 'tech'
        when ev.sector_symbol = 'GEOPOLITICS' or ev.event_type in ('geopolitical', 'legal', 'regulatory', 'natural_disaster') then 'politics'
        else 'finance' end,
      'type', ev.event_type, 'confidence', null, 'stage', null, 'iso2', null,
      'language', (select r.lang from rep r where r.event_id = ev.id and r.lang is not null order by r.published, r.article_id limit 1),
      'event_at', ev.p, 'last_article_at', ev.pmax, 'first_seen', ev.first_seen_at,
      'sentiment', ev.sentiment, 'impact', ev.impact_potential,
      'summary', (select left(r.blurb, 400) from rep r where r.event_id = ev.id and r.blurb is not null
                  order by r.score desc, case when r.score > 0 then r.published end desc nulls last, r.published, r.article_id
                  limit 1),
      'reports', (select json_agg(json_build_object('src', r.src, 'role', case when r.published = ev.p then 'first' else 'report' end,
                    'at', r.published, 'url', r.url, 'quote', r.quote, '_page', r.url) order by r.published, r.article_id)
                  from rep r where r.event_id = ev.id),
      'detail', json_build_object('date', null, 'facts', '[]'::json,
        'actors', (select json_agg(distinct jsonb_build_object('name', a, 'role', 'subject', 'id', a, 'scheme', 'other'))
                   from jsonb_array_elements_text(case when jsonb_typeof(ev.entities) = 'array' then ev.entities else '[]'::jsonb end) a
                   where a <> '')),
      'official_match', false, 'stages', null, 'enrichment', null, 'analysis', null
    ) order by ev.p desc), '[]') from ev),
  'sources', (select coalesce(json_agg(json_build_object('id', src, 'host', host, 'trust', null, 'judged', 0,
      'confirmed', 0, 'pipeline', 'legacy')), '[]')
    from (select distinct on (src) src, host from rep order by src, host) s)
);
