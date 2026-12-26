-- Training moments from the whole archive, per camera and group:
--   person / vehicle / animal  tracks of those COCO classes
--   sup                        suppressed tracks (what the live model got wrong)
--   random                     any moment since the archive began
-- extract.py adds 350 keyframes per camera from random segments on top and
-- drops every moment within 15 min of a held-out frame. Output cam|group|epoch.
\set since '2026-09-11 00:00+00'
with base as (
    select
        c.slug,
        t.class_id,
        t.suppressed_reason is not null as sup,
        t.started_at + (t.ended_at - t.started_at) / 2 as mid
    from tracks_all as t inner join cameras as c on t.camera_id = c.id
    where
        t.ended_at is not null and t.class_id in (0, 1, 2, 3, 5, 7, 14, 15, 16)
        and t.n_observations >= 4
),

g as (
    select
        *,
        case
            when sup then 'sup' when class_id = 0 then 'person'
            when class_id in (1, 2, 3, 5, 7) then 'vehicle' else 'animal'
        end as grp
    from base
),

r as (
    select
        *,
        row_number() over (partition by slug, grp order by md5(mid::text)) as rn
    from g
)

select
    slug,
    grp,
    extract(epoch from mid)::bigint as epoch
from r
where
    (grp = 'person' and rn <= 120) or (grp = 'vehicle' and rn <= 60)
    or (grp = 'animal' and rn <= 30) or (grp = 'sup' and rn <= 40)
union all
select
    s,
    'random' as grp,
    extract(epoch from timestamptz :'since')::bigint
    + (abs(hashtext('ft' || s || g)) % (extract(epoch from now() - timestamptz :'since')::bigint))
        as epoch
from unnest(array['west', 'patio', 'shed', 'backyard', 'door', 'gate', 'south']) as s,
    generate_series(1, 340) as g;
