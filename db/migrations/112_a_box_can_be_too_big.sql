-- Maximum detection size, as % of the frame: the SMALLER of bbox_w/frame_w
-- and bbox_h/frame_h. A detection larger than this is dropped by the detector
-- before publishing: a spider web or a drop lit by the IR lamp comes out as
-- one box over half the lens, at a confidence no threshold separates from a
-- real subject.
--
-- The smaller side, where min_box_pct takes the larger: a person standing
-- near the camera fills the frame's height and is still narrow, so a box is
-- too big only when it is big both ways. 0 = no ceiling. Per-camera NULL
-- inherits the global.
ALTER TABLE detector_global_rules ADD COLUMN IF NOT EXISTS max_box_pct real NOT NULL DEFAULT 0;
ALTER TABLE camera_detection_rules ADD COLUMN IF NOT EXISTS max_box_pct real;
