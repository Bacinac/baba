-- When each segment's first frame arrived, for extract.py --starts: cam|file|epoch.
SELECT
    c.slug,
    regexp_replace(r.path, '^.*/', '') AS file,
    extract(EPOCH FROM r.started_at) AS epoch
FROM recordings AS r INNER JOIN cameras AS c ON r.camera_id = c.id;
