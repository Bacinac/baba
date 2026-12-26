import hashlib
import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest


def test_unknown_minimal_detector_stops_before_any_download(tmp_path, monkeypatch, capsys):
    path = Path(__file__).resolve().parents[1] / "tools/download_models.py"
    spec = importlib.util.spec_from_file_location("baba_model_provisioning_probe", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(
        sys,
        "argv",
        [str(path), "--minimal", "--detector", "missing-detector", "--models-dir", str(tmp_path)],
    )

    def fetch(*_args):
        pytest.fail("an unknown selected detector must not download a replacement")

    monkeypatch.setattr(module, "fetch", fetch)
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert "unknown detector" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def _load_downloader(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "tools/download_models.py"
    spec = importlib.util.spec_from_file_location("baba_model_download_probe", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _fake_hub(monkeypatch, served: Path):
    hub = types.ModuleType("huggingface_hub")
    utils = types.ModuleType("huggingface_hub.utils")
    for name in ("EntryNotFoundError", "RepositoryNotFoundError", "RevisionNotFoundError"):
        setattr(utils, name, type(name, (Exception,), {}))
    calls = []

    def hf_hub_download(*, repo_id, filename, revision):
        calls.append((repo_id, filename, revision))
        return str(served)

    hub.hf_hub_download = hf_hub_download
    hub.utils = utils
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "huggingface_hub.utils", utils)
    return calls


def test_every_fetched_file_is_pinned_to_a_commit_and_a_sha256(monkeypatch):
    module = _load_downloader(monkeypatch)
    names = [s.target_name for s in module.ALL_MODELS]
    assert len(names) == len(set(names))
    for spec in module.ALL_MODELS:
        assert re.fullmatch(r"[0-9a-f]{40}", spec.revision), spec.target_name
        assert set(spec.sha256) == set(spec.files()), spec.target_name
        for digest in spec.sha256.values():
            assert re.fullmatch(r"[0-9a-f]{64}", digest), spec.target_name


def test_download_is_asked_for_at_the_pinned_revision_and_kept_when_its_hash_matches(
    tmp_path, monkeypatch
):
    module = _load_downloader(monkeypatch)
    served = tmp_path / "hub-blob"
    served.write_bytes(b"weights")
    calls = _fake_hub(monkeypatch, served)
    spec = module.ModelSpec(
        "m.onnx",
        "org/repo",
        "a" * 40,
        {"model.onnx": hashlib.sha256(b"weights").hexdigest()},
        onnx_file="model.onnx",
        sidecars=(),
    )
    out = tmp_path / "models"
    out.mkdir()
    assert module.fetch(out, spec)
    assert calls == [("org/repo", "model.onnx", "a" * 40)]
    assert (out / "m.onnx").read_bytes() == b"weights"
    assert sorted(p.name for p in out.iterdir()) == ["m.onnx"]


def test_download_whose_content_differs_from_the_pin_is_refused(tmp_path, monkeypatch):
    module = _load_downloader(monkeypatch)
    served = tmp_path / "hub-blob"
    served.write_bytes(b"force-pushed weights")
    _fake_hub(monkeypatch, served)
    spec = module.ModelSpec(
        "m.onnx",
        "org/repo",
        "a" * 40,
        {"model.onnx": hashlib.sha256(b"weights").hexdigest()},
        onnx_file="model.onnx",
        sidecars=(),
    )
    out = tmp_path / "models"
    out.mkdir()
    assert not module.fetch(out, spec)
    assert not list(out.iterdir())


def test_file_already_on_disk_is_verified_before_it_is_skipped(tmp_path, monkeypatch):
    module = _load_downloader(monkeypatch)
    calls = _fake_hub(monkeypatch, tmp_path / "never-read")
    spec = module.ModelSpec(
        "m.onnx",
        "org/repo",
        "a" * 40,
        {
            "model.onnx": hashlib.sha256(b"weights").hexdigest(),
            "config.json": hashlib.sha256(b"{}").hexdigest(),
        },
        onnx_file="model.onnx",
        sidecars=("config.json",),
    )
    out = tmp_path / "models"
    out.mkdir()
    (out / "m.onnx").write_bytes(b"weights")
    (out / "m.config.json").write_bytes(b"{} truncated")
    assert not module.fetch(out, spec)
    assert calls == []
    assert (out / "m.config.json").read_bytes() == b"{} truncated"
