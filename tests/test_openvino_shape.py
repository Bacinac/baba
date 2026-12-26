"""The reshape has to know which axes are pixels.

It treated every non-batch axis as spatial, so on the live detector's
[1, 3, 512, 512] the channel count — static, and not 512 — was reported as a
spatial dim that could not be reshaped. The warning fired on every start,
naming "[3]", and told the operator their input size was ignored while H and W
were exactly what they asked for.
"""

from pathlib import Path

_SRC = (
    Path(__file__).resolve().parent.parent
    / "backends/openvino/src/baba_backend_openvino/backend.py"
)


def _pure():
    """Load the pure shape functions without importing openvino."""
    src = _SRC.read_text()
    start = src.index("def spatial_axes(")
    end = src.index("class OpenVINOBackend")
    ns: dict = {}
    # Our own source, cut out so the rule runs without importing openvino.
    exec(compile("from __future__ import annotations\n" + src[start:end], str(_SRC), "exec"), ns)  # noqa: S102
    return ns


def _spatial_axes():
    return _pure()["spatial_axes"]


def _planned(dims, **kw):
    kw.setdefault("build_spatial", 640)
    return _pure()["planned_dims"](dims, **kw)


def test_nchw_names_the_trailing_two():
    assert _spatial_axes()(4) == {2, 3}


def test_the_channel_axis_is_not_a_pixel_axis():
    """[1, 3, 512, 512]: axis 1 is the channel count. Including it is what
    produced the "[3]" in the warning on every detector start."""
    assert 1 not in _spatial_axes()(4)
    assert 0 not in _spatial_axes()(4)


def test_an_unfamiliar_rank_is_left_alone():
    """Better to leave a shape untouched than to guess which axes are pixels —
    a dynamic axis picked wrongly gets SET to the input size."""
    for rank in (1, 2, 3, 5):
        assert _spatial_axes()(rank) == set()


def test_small_model_without_a_named_size_only_gets_its_batch_set():
    """DINOv2 exports [?, ?, ?, ?]: anything but the batch is left as declared."""
    assert _planned([None, None, None, None], static_batch=1, batch_only=True) == ({0: 1}, [])
    assert _planned([None, 3, None, None], static_batch=1, batch_only=True, input_hw=None) == (
        {0: 1},
        [],
    )


def test_named_size_pins_a_dynamic_h_and_w():
    """SCRFD-10G is [?, 3, ?, ?]: dynamic H/W ran 19.7 ms against 5.7 ms static
    on the Arc, so the size it is always fed is compiled in."""
    assert _planned(
        [None, 3, None, None], static_batch=1, batch_only=True, input_hw=(320, 320)
    ) == ({0: 1, 2: 320, 3: 320}, [])
    assert _planned(
        [None, 3, None, None], static_batch=1, batch_only=True, input_hw=(288, 512)
    ) == ({0: 1, 2: 288, 3: 512}, [])


def test_named_size_never_overrides_a_static_h_or_w():
    """SCRFD-34G bakes 640; its own size wins and the caller reads it back."""
    assert _planned([1, 3, 640, 640], static_batch=1, batch_only=True, input_hw=(320, 320)) == (
        {0: 1},
        [],
    )


def test_named_size_needs_nchw():
    assert _planned([None, None, None], static_batch=1, batch_only=True, input_hw=(320, 320)) == (
        {0: 1},
        [],
    )


def test_detector_path_is_unchanged():
    assert _planned([None, 3, None, None], static_batch=4, batch_only=False, build_spatial=384) == (
        {0: 4, 2: 384, 3: 384},
        [],
    )
    assert _planned([1, 3, 512, 512], static_batch=None, batch_only=False, build_spatial=384) == (
        {0: None},
        [512, 512],
    )
    assert _planned([1, 3, 384, 384], static_batch=1, batch_only=False, build_spatial=384) == (
        {0: 1},
        [],
    )
