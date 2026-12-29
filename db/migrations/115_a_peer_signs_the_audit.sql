-- A peer that changes a setting has no users row to sign with.
--
-- The house (DIDA, over its peer key) writes the site's position, and
-- admin_audit.user_id is a foreign key into users: the row was refused and the
-- change left no trace. `actor` names who did it when no person did, as the
-- peer names itself (`peer:dida`); user_id stays NULL for such a row.
ALTER TABLE admin_audit ADD COLUMN IF NOT EXISTS actor text;
