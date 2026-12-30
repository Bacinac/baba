# Tracker modules

The tracker service lives in `services/tracker/src/baba_tracker/`. `__main__.py` holds the service core only: `TrackerService`, its per-camera state, intake, `run` and `main`. Everything a test can exercise without the service lives in a module of its own.

| Module               | Holds                                                                                                        |
| -------------------- | ------------------------------------------------------------------------------------------------------------ |
| `motion.py`          | `MotionTracker`, its window helpers and the wire codes `MOTION_ACTIVE`, `MOTION_STATIONARY`, `MOTION_PARKED` |
| `track_smoothing.py` | `ClassStabilizer` and `BoxHold`                                                                              |
| `association.py`     | Norfair set-up, the IoU and ReID distances, `PerCameraTrackers`, `_advance` and `_PROC_EPOCH`                |
| `norfair_wire.py`    | `_DetData`, `_build_norfair_detections`, `_tracked_to_wire` and `_dedup_wire_tracks`                         |
| `crops.py`           | `_crop`, `_crop_nv12_to_rgb` and `_crop_rgb`                                                                 |

## Rules

- A symbol is imported from the module that defines it, in code and in tests. `__main__.py` re-exports nothing.
- The motion codes have one definition, in `motion.py`; `anchor_hold.py` and `track_smoothing.py` import them from there.
- `motion.py` and `crops.py` import no other tracker module. `track_smoothing.py` imports only `motion.py`. `norfair_wire.py` imports `motion.py`, `track_smoothing.py`, `phantom_spots.py` and `zone_masks.py`. No module imports `__main__.py`.
- Every module logs through the logger `baba.tracker`, so a log line reads the same whichever module wrote it.

## Tests

- `tests/test_tracker_audit.py` and `tests/test_tracker_association.py` import from `motion`, `track_smoothing`, `association` and `norfair_wire` directly.
- `tests/test_tracker_service.py` imports `baba_tracker.__main__ as tm` and replaces the service's collaborators there (`nats_connect`, `CameraSettings`, `PhantomSpots`, `ZoneMasks`, `IdentityStamp`, `OSNetOnnxBackend`, `FrameRingReader`, `ViewStore`). A collaborator that the service constructs must stay named in `__main__.py` for those replacements to take effect.
