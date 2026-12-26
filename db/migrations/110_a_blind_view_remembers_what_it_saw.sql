-- A view that goes blind remembers what it last saw.
--
-- A view abstains from the place vote while it has committed `blinded` or its
-- camera has stopped producing frames. Abstaining is right for a view that
-- never saw the car. It is wrong for one that saw it standing there a second
-- before it went dark: on 07.12 shed falsely read P2 `empty` at 22:52, west kept
-- saying `present`, and at 23:59:21 west went `blinded` in the midnight dark.
-- That left shed's wrong `empty` as the only vote, the place was released, and
-- a departure was announced for a car that stood until 09:12 the next morning.
--
-- `sighted_state` is the last state the region committed while it could see,
-- carried through `blinded`. The release reads it: a view that was `present`
-- when it lost sight vetoes a departure until it sees again.
ALTER TABLE scene_region_status ADD COLUMN IF NOT EXISTS sighted_state text;

UPDATE scene_region_status SET sighted_state = current_state
WHERE current_state IS DISTINCT FROM 'blinded';

-- A region blind right now: the state it went blind from is on the last
-- transition into `blinded`.
UPDATE scene_region_status s
SET
    sighted_state = (
        SELECT e.payload ->> 'from_state'
        FROM events AS e
        WHERE
            e.kind = 'scene_state_change'
            AND e.payload ->> 'region_id' = s.region_id::text
            AND e.payload ->> 'to_state' = 'blinded'
            AND e.payload ->> 'from_state' IS DISTINCT FROM 'blinded'
        ORDER BY e.at DESC
        LIMIT 1
    )
WHERE s.current_state = 'blinded';
