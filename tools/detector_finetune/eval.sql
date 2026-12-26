-- Held-out frames: moments the pipeline itself marked, per camera.
--   person / car  tracks that were not suppressed
--   phantom       tracks the pipeline suppressed (its own false positives)
--   realperson    short person tracks that carried a face or an identity
--   random        any moment of the last 14 days
-- Output cam|kind|epoch, the input of extract.py.
with base as (
    select
        c.slug,
        t.class_name,
        t.suppressed_reason is not null as sup,
        t.face_px is not null or t.global_id is not null as known,
        t.ended_at - t.started_at as dur,
        t.started_at + (t.ended_at - t.started_at) / 2 as mid
    from tracks_all as t inner join cameras as c on t.camera_id = c.id
    where
        t.started_at > now() - interval '30 days' and t.ended_at is not null
        and c.slug in ('west', 'patio', 'shed', 'backyard')
        and t.class_name in ('person', 'car') and t.n_observations >= 6
),

recent as (
    select
        *,
        row_number() over (partition by slug, class_name, sup order by md5(mid::text)) as rn
    from base
    where mid > now() - interval '14 days'
),

real as (
    select
        *,
        row_number() over (partition by slug order by md5(mid::text)) as rn
    from base
    where class_name = 'person' and not sup and known and dur < interval '90 seconds'
)

select
    slug,
    case when sup then 'phantom' else class_name end as kind,
    extract(epoch from mid)::bigint as epoch
from recent
where
    (class_name = 'person' and not sup and rn <= 14) or (class_name = 'car' and not sup and rn <= 6)
    or (sup and rn <= 4)
union all
select
    slug,
    'realperson' as kind,
    extract(epoch from mid)::bigint as epoch
from real
where rn <= 15
union all
select
    s,
    'random' as kind,
    extract(epoch from now() - interval '14 days')::bigint
    + (abs(hashtext(s || g)) % 1200000) as epoch
from unnest(array['west', 'patio', 'shed', 'backyard']) as s, generate_series(1, 4) as g;
