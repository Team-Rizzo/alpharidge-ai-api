-- PriorWire snapshot, read only, one JSON object. Events: every published event of the last 7 days
-- (or of a window given as since and until, app/services/priorwire.py)
-- with at least one attributed source (at most 60,000), tier "verified", with its market analysis
-- if any. Context: market-relevant analysed feed items first seen in the window whose page is no
-- claim's on an event here (at most 5,000, newest first), tier "feed". Assets come without their
-- per-asset answers and evidence. A report's link and quote are left out until its claim settles
-- (app/services/priorwire.py). What the window leaves out is counted in gaps.filtered7.
with ev as (
  select e.* from events e
  where e.first_seen_at > {since} and e.first_seen_at <= {until} and e.first_seen_at <= now()
    and e.confidence in ('confirmed', 'reported') and e.hold is null and e.publish_at <= now()
    and exists (select 1 from source_event se where se.event_id = e.id)
  order by e.first_seen_at desc
  limit 60000
),
rep as (
  -- one report per source page of an event, its earliest; none from a blocked source
  select distinct on (se.event_id, se.source_id, coalesce(c.source_url, ''))
    se.event_id, se.source_id, se.role, se.published_at, se.at, se.claim_id, c.source_url page,
    case when {shown} then c.source_url end url,
    case when {shown} then left(c.payload->>'quote', 300) end quote, c.payload cp
  from source_event se join ev on ev.id = se.event_id
  join source s on s.id = se.source_id and s.status not in ('suspended', 'banned')
  left join claim c on c.id = se.claim_id
  where se.at <= now()
  order by se.event_id, se.source_id, coalesce(c.source_url, ''), coalesce(se.published_at, se.at), se.claim_id
),
rep_agg as (
  -- headline: the page's own title as last fetched (null when none); stored by PriorWire, not shown
  select event_id, json_agg(json_build_object('src', source_id, 'role', role, 'at', coalesce(published_at, at), 'url', url, 'quote', quote, '_page', page,
      '_wire', exists (select 1 from source_fetch f where f.claim_id = rep.claim_id and f.check_result -> 'page' ->> 'wire' <> ''),
      'headline', (select f.title from source_fetch f where f.claim_id = rep.claim_id and f.title is not null order by f.id desc limit 1)) order by coalesce(published_at, at), claim_id) reports
  from rep group by event_id
),
det as (
  select distinct on (event_id) event_id, json_build_object('date', cp->>'event_date', 'facts', cp->'facts',
      'actors', (select json_agg(json_build_object('name', a->>'name', 'role', a->>'role', 'id', a->>'id', 'scheme', a->>'id_scheme')) from jsonb_array_elements(case when jsonb_typeof(cp->'actors') = 'array' then cp->'actors' else '[]'::jsonb end) a)) detail
  from rep where cp is not null order by event_id, coalesce(published_at, at), claim_id
),
srcs as (
  select s.id, s.host, s.domain,
    coalesce(max(t.trust), s.base_trust, 0.5) trust,
    (select count(distinct f.event_id) from source_event f where f.source_id = s.id and f.role = 'first') judged,
    (select count(distinct f.event_id) from source_event f join events fe on fe.id = f.event_id
      where f.source_id = s.id and f.role = 'first' and fe.confidence = 'confirmed') confirmed
  from source s left join source_trust t on t.source_id = s.id
  where s.id in (select distinct source_id from rep)
  group by s.id
),
ctx as (
  select fi.url, fi.title, f.outlet, fi.published_at, fi.first_seen_at, x.sentiment, x.sentiment_score,
    case when x.market_relevant is not null then {market} end analysis
  from feed_item fi join analysis x on x.subject_kind = 'feed_item' and x.subject_id = fi.id and x.status = 'done'
  left join feed f on f.id = fi.feed_id
  where fi.first_seen_at > {since} and fi.first_seen_at <= {until} and fi.first_seen_at <= now() and fi.event_id is null
    and x.market_relevant >= 0.5
    -- the page as a claim may have spelled it (app/services/feeds.py url_forms)
    and not exists (select 1 from claim c where c.source_url = any(array[fi.url, fi.url_norm,
          regexp_replace(fi.url_norm, '(\?|$)', '/\1')]) and c.event_id in (select id from ev))
  order by fi.first_seen_at desc
  limit 5000
),
tot as (select count(*) n from events),
lead as (
  select f.event_id, extract(epoch from (c.p - f.p)) / 60 m
  from (select event_id, min(published_at) p from source_event where role = 'first' group by 1) f
  join (select event_id, min(published_at) p from source_event where role = 'confirm' group by 1) c using (event_id)
)
select json_build_object(
  'at', now(),
  'events', (select coalesce(json_agg(json_build_object(
      'id', ev.id, 'title', ev.canonical_title, 'category', ev.category, 'type', ev.event_type,
      'confidence', ev.confidence, 'stage', ev.stage, 'iso2', ev.place_iso2, 'language', x.detected_language, 'first_seen', ev.first_seen_at,
      'sentiment', ev.sentiment, 'impact', ev.impact_potential, 'summary', left(ev.summary, 400),
      'reports', ra.reports, 'detail', dt.detail, 'official_match', ev.official_match,
      'stages', (select json_agg(json_build_object('stage', st.stage, 'at', st.at) order by st.at)
                 from event_stage st where st.event_id = ev.id and st.at <= now()),
      'enrichment', case when x.subject_id is not null then json_build_object('summary', x.summary, 'sentiment', x.sentiment,
        'sentiment_score', x.sentiment_score, 'country', x.country, 'region', x.region,
        'locality', x.locality, 'site', x.site, 'place_kind', x.place_kind, 'parties', x.parties) end,
      'analysis', case when x.market_relevant is not null then {market} end, 'tier', 'verified'
    ) order by ev.first_seen_at desc), '[]') from ev left join rep_agg ra on ra.event_id = ev.id left join det dt on dt.event_id = ev.id
      left join analysis x on x.subject_kind = 'event' and x.subject_id = ev.id and x.status = 'done'),
  'context', (select coalesce(json_agg(json_build_object('url', url, 'title', title, 'outlet', outlet,
      'published_at', published_at, 'first_seen', first_seen_at, 'sentiment', sentiment, 'sentiment_score', sentiment_score,
      'analysis', analysis, 'tier', 'feed') order by first_seen_at desc), '[]') from ctx),
  'sources', (select coalesce(json_agg(json_build_object('id', id, 'host', coalesce(host, domain), 'trust', trust, 'judged', judged, 'confirmed', confirmed)), '[]') from srcs),
  'gaps', json_build_object(
    'events_total', (select n from tot),
    'first_event', (select min(first_seen_at) from events),
    'with_country', (select count(*) from events where place_iso2 is not null),
    'with_region', (select count(*) from events where place_admin1 is not null),
    'with_source', (select count(distinct event_id) from source_event),
    'with_two_sources', (select count(*) from (select event_id from source_event group by 1 having count(distinct source_id) >= 2) x),
    'by_confidence', (select json_object_agg(coalesce(confidence, 'none'), n) from (select confidence, count(*) n from events group by 1) x),
    'by_category', (select json_object_agg(coalesce(category, 'none'), n) from (select category, count(*) n from events group by 1) x),
    'by_type', (select json_agg(json_build_object('type', event_type, 'n', n, 'confirmed', c, 'placed', p) order by n desc) from (
        select event_type, count(*) n, count(*) filter (where confidence = 'confirmed') c, count(place_iso2) p from events group by 1) x),
    'lead', (select json_build_object('pairs', count(*), 'median', percentile_cont(.5) within group (order by m),
        'p25', percentile_cont(.25) within group (order by m), 'p75', percentile_cont(.75) within group (order by m),
        'ahead_15m', count(*) filter (where m >= 15), 'ahead_60m', count(*) filter (where m >= 60), 'behind', count(*) filter (where m < 0)) from lead),
    'first_hosts', (select json_agg(json_build_object('host', host, 'n', n) order by n desc) from (
        select coalesce(s.host, s.domain) host, count(*) n from source_event se join source s on s.id = se.source_id where se.role = 'first' group by 1 order by 2 desc limit 15) x),
    'social_links', (select count(*) from source_event se join source s on s.id = se.source_id where coalesce(s.host, s.domain) ~ '(^|\.)(t\.me|telegram\.org|x\.com|twitter\.com|reddit\.com|discord\.(com|gg)|threads\.net|bsky\.app|mastodon)'),
    'source_links', (select count(*) from source_event),
    'fresh', (with f as (select event_id, min(published_at) p from source_event group by 1),
                  x as (select f.p, extract(epoch from e.first_seen_at - f.p) / 60 m from events e join f on f.event_id = e.id),
                  t as (select min(first_seen_at) t0 from events)
              select json_build_object(
                'live', count(*) filter (where p >= t.t0), 'backfill', count(*) filter (where p < t.t0),
                'median_min', percentile_cont(.5) within group (order by m) filter (where p >= t.t0),
                'p90_min', percentile_cont(.9) within group (order by m) filter (where p >= t.t0),
                'within_15m', count(*) filter (where p >= t.t0 and m <= 15),
                'within_60m', count(*) filter (where p >= t.t0 and m <= 60),
                'oldest_backfill', min(p) filter (where p < t.t0)) from x, t group by t.t0),
    'claims', (select json_build_object('total', count(*), 'miners', count(distinct hotkey),
        'last_hour', count(*) filter (where received_at > now() - interval '1 hour'),
        'by_status', (select json_object_agg(status, n) from (select status, count(*) n from claim group by 1) x),
        'by_route', (select json_object_agg(coalesce(route, 'none'), n) from (select route, count(*) n from claim group by 1) x)) from claim),
    'reject_reasons', (select json_agg(json_build_object('reason', reason, 'n', n) order by n desc) from (
        select reason, count(*) n from claim where status = 'rejected' group by 1 order by 2 desc limit 12) x),
    'reject_by_category', (select json_agg(json_build_object('category', category, 'n', n, 'rejected', r) order by n desc) from (
        select category, count(*) n, count(*) filter (where status = 'rejected') r from claim group by 1) x),
    'scoops', (select json_build_object('claims', count(*), 'by_status', (select json_object_agg(status, n) from (select status, count(*) n from claim where route = 'scoop' group by 1) x)) from claim where route = 'scoop'),
    -- the last 24 hours unless noted
    'q24', (select json_build_object('claims', count(*), 'kept', count(*) filter (where status <> 'rejected'),
        'keys', count(distinct hotkey), 'owners', count(distinct coldkey)) from claim where received_at > now() - interval '24 hours'),
    'top_hosts24', (select json_agg(json_build_object('host', host, 'n', n) order by n desc) from (
        select coalesce(s.host, s.domain) host, count(*) n from claim c join source s on s.id = c.source_id
        where c.status <> 'rejected' and c.received_at > now() - interval '24 hours' group by 1 order by 2 desc limit 8) x),
    'top_owners24', (select json_agg(json_build_object('owner', o, 'keys', k, 'n', n) order by n desc) from (
        select left(coldkey, 6) o, count(distinct hotkey) k, count(*) n from claim
        where received_at > now() - interval '24 hours' group by 1 order by 3 desc limit 6) x),
    'filtered7', (select json_build_object('events', count(*),
        'published', count(*) filter (where pub and src),
        'unverified', count(*) filter (where not pub and confidence = 'unverified' and hold is null),
        'line_sourced', count(*) filter (where confidence = 'line' and src),
        'line_bare', count(*) filter (where confidence = 'line' and not src),
        'held', count(*) filter (where hold is not null),
        'other', count(*) filter (where not (pub and src) and confidence not in ('unverified', 'line') and hold is null))
        from (select e.confidence, e.hold,
                (e.confidence in ('confirmed', 'reported') and e.hold is null and e.publish_at <= now()) pub,
                exists (select 1 from source_event se where se.event_id = e.id) src
              from events e where e.first_seen_at > now() - interval '7 days' and e.first_seen_at <= now()) x),
    'ev24', (select json_build_object('events', count(*), 'country', count(place_iso2),
        'no_source', count(*) filter (where not exists (select 1 from source_event se where se.event_id = e.id)),
        'no_source_line', count(*) filter (where e.confidence = 'line' and not exists (select 1 from source_event se where se.event_id = e.id)))
        from events e where e.first_seen_at > now() - interval '24 hours'),
    'split24', (with ev as (select distinct se.event_id, c.source_url from source_event se join claim c on c.id = se.claim_id
                    join events e on e.id = se.event_id where e.first_seen_at > now() - interval '24 hours'),
                  per as (select source_url, count(distinct event_id) n from ev group by 1)
              select json_build_object('urls', count(*), 'split', count(*) filter (where n > 1), 'events', coalesce(sum(n) filter (where n > 1), 0)) from per),
    'age24', (with x as (select se.event_id, min(se.published_at) p from source_event se join events e on e.id = se.event_id
                  where e.first_seen_at > now() - interval '24 hours' group by 1)
              select json_build_object('n', count(*), 'median_h', percentile_cont(.5) within group (order by extract(epoch from e.first_seen_at - x.p) / 3600),
                'over_7d', count(*) filter (where e.first_seen_at - x.p > interval '7 days')) from events e join x on x.event_id = e.id),
    'enrich', (with a as (select count(*) filter (where subject_kind = 'event') done,
                    count(country) filter (where subject_kind = 'event') country,
                    count(region) filter (where subject_kind = 'event') region,
                    count(locality) filter (where subject_kind = 'event') locality,
                    -- events with at least two placed parties
                    count(*) filter (where subject_kind = 'event' and (select count(*) from jsonb_array_elements(coalesce(parties, '[]')) p
                      where p->>'country' is not null) >= 2) parties,
                    count(market_relevant) filter (where subject_kind = 'event') market,
                    count(*) filter (where subject_kind = 'feed_item') feed from analysis where status = 'done')
      select json_build_object('summary', count(summary), 'sentiment', count(sentiment), 'embedding', count(embedding),
        'done', min(a.done), 'country', min(a.country), 'region', min(a.region), 'locality', min(a.locality), 'parties', min(a.parties), 'market', min(a.market), 'feed', min(a.feed))
      from events, a),
    'penalties', (select json_build_object('wrong', count(wrong), 'strikes', count(*) filter (where strike is true)) from claim),
    'sports7', (select json_build_object('n', count(*), 'sporty', count(*) filter (where lower(c.source_url) ~
          '(sport|espn|nfl|nba|mlb|nhl|soccer|football|cricket|tennis|golf|rugby|f1|formula|olympic|athletic|goal\.com|boxing|ufc|mma|racing|basketball|baseball|hockey|cycling|tsn\.ca)'))
        from events e join claim c on c.id = e.first_claim_id where e.category = 'sports' and e.first_seen_at > now() - interval '7 days'),
    'daily', (with k as (select c.received_at::date d, coalesce(s.host, s.domain) host, count(*) n from claim c join source s on s.id = c.source_id
                  where c.status <> 'rejected' and c.received_at > now() - interval '7 days' group by 1, 2),
                t as (select distinct on (d) d, host, n from k order by d, n desc),
                a as (select received_at::date d, count(*) claims, count(*) filter (where status <> 'rejected') kept,
                        count(distinct hotkey) keys, count(distinct coldkey) owners from claim where received_at > now() - interval '7 days' group by 1),
                x as (select se.event_id, count(distinct se.source_id) n, min(se.published_at) p from source_event se join events e on e.id = se.event_id
                        where e.first_seen_at > now() - interval '7 days' group by 1),
                ed as (select e.first_seen_at::date d, count(*) sourced, count(*) filter (where x.n >= 2) two,
                        percentile_cont(.5) within group (order by extract(epoch from e.first_seen_at - x.p) / 3600) age_h
                        from events e join x on x.event_id = e.id group by 1)
              select json_agg(json_build_object('d', a.d, 'claims', a.claims, 'kept', a.kept, 'keys', a.keys, 'owners', a.owners,
                'top_host', t.host, 'top_n', t.n, 'sourced', ed.sourced, 'two', ed.two, 'age_h', ed.age_h) order by a.d)
              from a left join t using (d) left join ed using (d)),
    'per_hour', (select json_agg(json_build_object('h', h, 'claims', c, 'events', e) order by h) from (
        select date_trunc('hour', received_at) h, count(*) c, count(distinct event_id) e from claim where received_at > now() - interval '48 hours' group by 1) x)
  )
);
