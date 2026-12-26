-- A track a face confirmed says so in its source.
--
-- `face_verified` is written only where a face named the track: finalize's
-- face match and its adoption of a live FACE verdict (`_mark_face_verified`,
-- which also demands a sample of naming size in the row), and the late face
-- resweep, which writes it in the same statement that checks for that face.
-- No body, plate or operator path sets it. So every face-verified track was
-- named by a face, whatever its source column says.
--
-- Two of those three paths wrote 'body' anyway: the live-verdict adoption
-- (`Naming.source` looked only at a finalize-time face) and the late resweep
-- (a literal). On prod 838 person tracks carried face_verified with 'body',
-- among them all 69 of Ivo's confirmed patio tracks in two weeks, and
-- tools/audit_face_names.py, which audits face-named tracks by this column,
-- never saw them.
--
-- Idempotent: a second run matches nothing.
UPDATE tracks
SET identity_source = 'face'
WHERE
    face_verified
    AND identity_source = 'body';
