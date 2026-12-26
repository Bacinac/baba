"""Which tracks of a message the embedder samples."""

from baba_core.wire import TracksMessage, TrackWire
from baba_embedder.__main__ import Embedder

T = 1_750_000_000_000_000_000


def _due(*tracks):
    embedder = object.__new__(Embedder)
    embedder._debounce = {}
    msg = TracksMessage(
        camera_id="patio",
        sequence=1,
        timestamp_ns=T,
        tracks=list(tracks),
        frame_width=1280,
        frame_height=576,
    )
    return [t.track_id for t in embedder._due_tracks(msg, T)]


def _track(tid, **kw):
    return TrackWire(
        track_id=tid,
        x1=10,
        y1=10,
        x2=110,
        y2=260,
        class_id=0,
        class_name="person",
        confidence=0.9,
        **kw,
    )


def test_only_a_person_seen_on_this_frame_is_sampled():
    assert _due(
        _track(1, last_matched_ns=T),
        _track(2),
        _track(3, last_matched_ns=T - 600_000_000),
        _track(4, motion_state="parked", held=True, last_matched_ns=T - 9_000_000_000),
    ) == [1, 2]


def test_an_unseen_face_retries_while_seated_and_a_new_epoch_reuses_no_evidence():
    from baba_embedder.__main__ import _TrackDebounce

    embedder = object.__new__(Embedder)
    sample = _TrackDebounce(epoch=10, last_embed_ns=T)
    embedder._debounce = {("patio", 1): sample}
    seat = _track(1, motion_state="stationary")
    wire = TracksMessage(
        camera_id="patio",
        sequence=12,
        timestamp_ns=T,
        tracks=[seat],
        frame_width=1280,
        frame_height=576,
        epoch=10,
    )
    assert embedder._due_tracks(wire, T + 14_000_000_000) == []
    assert embedder._due_tracks(wire, T + 15_000_000_000) == [seat]
    embedder._remember_faces("patio", [seat], [90], [False])
    assert not sample.has_face
    embedder._remember_faces("patio", [seat], [90], [True])
    assert sample.has_face
    assert embedder._due_tracks(wire, T + 15_000_000_000) == []
    assert embedder._due_tracks(wire, T + 300_000_000_000) == [seat]
    sample.epoch = 9
    assert embedder._due_tracks(wire, T + 1_000_000_000) == [seat]
    assert not embedder._debounce[("patio", 1)].has_face
