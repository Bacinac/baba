-- A camera with a motor has one position its zones were drawn for.
--
-- South turned itself into a bush on 04.12. after its own restart and looked
-- at it for a week: every zone and region on that camera described a view the
-- lens no longer had, and nothing in the pipeline knew.
--
-- ptz_home_preset   the device's preset that IS that position; NULL until the
--                   operator saves one.
-- ptz_home_set_at   when home was last saved. A view reference learned before
--                   this moment describes another position and no longer holds.
-- ptz_away_since    set when a move BABA itself ordered left home, and back to
--                   NULL only once the camera has been returned there. While it
--                   is set the view is away on purpose and nobody may judge it.
--
-- The tracker reads the last two; the cameras_notify trigger already tells it.
ALTER TABLE cameras ADD COLUMN IF NOT EXISTS ptz_home_preset integer;
ALTER TABLE cameras ADD COLUMN IF NOT EXISTS ptz_home_set_at timestamptz;
ALTER TABLE cameras ADD COLUMN IF NOT EXISTS ptz_away_since timestamptz;
