# Event-manager modules

The event-manager service lives in `services/event-manager/src/baba_event_manager/`. `__main__.py` holds `EventManager`: intake (`_observe`), the configuration listeners, the snapshot, camera liveness, lens and view, the re-ID resweeps, finalization and persistence. What one tracker wire does to one track record lives in modules of its own.

| Module           | Holds                                                                                                                                      |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `observation.py` | `open_record`, `continued_record`, `note_observation`, `votes_on_class`, `travel_px` and `travel_ratio`                                    |
| `motion.py`      | `note_motion`, `came_to_rest` and `left_rest`: the `object_parked` and `object_unparked` transitions                                       |
| `zone_events.py` | `admitting_zones`, `ZoneVisits` (enter, dwell, exit and the cooldown ledger), `open_zone_exits`, `leave_all_zones` and `zone_gate_verdict` |

## Rules

- A symbol is imported from the module that defines it, in code and in tests. `__main__.py` re-exports nothing.
- The modules hold no configuration and no zones resolver. `EventManager._config` is replaced whole on every tunables change and `_zones` is set only in `run()`, so `static_move_ratio`, `dwell_threshold_ms` and the resolver are passed at each call.
- `ZoneVisits` owns the cooldown ledger, one per `EventManager`. The cooldown is asked once per visit, at its enter.
- Transitions are collected into `pending` under the state lock, motion before zones for each track, and written after the lock is released, in that order.
- `EventManager._close_zones` writes the events of `open_zone_exits` first and calls `leave_all_zones` only afterwards. A failed write leaves the zone state in place, so the finalization retry files the same exits under the same event ids.
- `motion.py` imports `observation.py`; `observation.py` and `zone_events.py` import no sibling but `_state.py` and `_gating.py`. No module imports `__main__.py`.
- Every module logs through the logger `baba.event-manager`, so a log line reads the same whichever module wrote it.

## Tests

- `tests/test_observe.py` covers the three modules through `EventManager._observe`: enter, dwell and exit, the cooldown, the class an exit carries, the motion gate, parking and departure, a flipping parked box, a hold wire, a continuation and the class vote.
- `tests/test_presence.py` imports `came_to_rest` from `motion` and `zone_gate_verdict` from `zone_events`.
- `tests/test_face_realigned.py` and `tests/test_identity_one_judge.py` read `__main__.py` as text: the `set_canonical_face(conn, track_id,` call and the two `face_verified = true` statements must stay in that file, or the tests must follow them.
