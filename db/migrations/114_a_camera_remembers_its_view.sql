-- What each camera has looked at, so the tracker can tell when it looks
-- somewhere else (camera_view.py). South rebooted on 4.12.2026, ran its
-- pan/tilt self-test and faced a bush for six days with nothing said.
--
-- One row per learned look of the view: the same ground under day, dusk, IR
-- or a lamp. `signature` is the tracker's own encoding (float16 gradient
-- cells); a row of another shape is ignored by the reader. Kept here rather
-- than in the tracker's memory because a restart after a move would learn the
-- wrong view as home and announce the camera's return.
CREATE TABLE IF NOT EXISTS camera_view_refs (
    camera_id  uuid        NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    learned_at timestamptz NOT NULL,
    matched_at timestamptz NOT NULL,
    signature  bytea       NOT NULL,
    PRIMARY KEY (camera_id, learned_at)
);
