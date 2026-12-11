-- When each segment's first frame arrived, for extract.py --starts: cam|file|epoch.
SELECT c.slug, regexp_replace(r.path, '^.*/', ''), extract(epoch FROM r.started_at)
FROM recordings r JOIN cameras c ON c.id = r.camera_id;
