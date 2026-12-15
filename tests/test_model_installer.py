"""Tests for app/voice/model_installer.py. Never makes a real network
call to Hugging Face — httpx.get/httpx.stream are mocked throughout, so
this suite is fast, deterministic, and doesn't depend on an external
service being reachable (or matching a fixed snapshot of its content).
"""

import hashlib
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from app.voice import model_installer as mi
from app.voice.model_installer import (
    ModelFileInfo,
    ModelInfo,
    ModelInstaller,
    fetch_model_info,
    incomplete_reason,
)

FAKE_HF_RESPONSE = {
    "cardData": {"license": "mit"},
    "siblings": [
        {"rfilename": ".gitattributes", "size": 1477},
        {"rfilename": "README.md", "size": 1991},
        {"rfilename": "config.json", "size": 2249},
        {
            "rfilename": "model.bin",
            "size": 75538270,
            "lfs": {"sha256": "dcb76c6586fc06cbdac6dd21f14cfd129cc4cdd9dce19bf4ffa62e59cbe6e6d1"},
        },
        {"rfilename": "tokenizer.json", "size": 2203239},
        {"rfilename": "vocabulary.txt", "size": 459861},
    ],
}


def _mock_get_response(json_data, status_ok=True):
    response = MagicMock()
    response.json.return_value = json_data
    if status_ok:
        response.raise_for_status = MagicMock()
    else:
        response.raise_for_status = MagicMock(side_effect=Exception("HTTP error"))
    return response


# ---------------------------------------------------------------------------
# fetch_model_info
# ---------------------------------------------------------------------------

def test_fetch_model_info_parses_required_files_only(tmp_path, monkeypatch):
    from app.voice import model_installer
    monkeypatch.setattr(model_installer, "models_dir", lambda: tmp_path)

    with patch("httpx.get", return_value=_mock_get_response(FAKE_HF_RESPONSE)):
        info = fetch_model_info()

    names = [f.name for f in info.files]
    assert names == ["config.json", "model.bin", "tokenizer.json", "vocabulary.txt"]
    assert ".gitattributes" not in names
    assert "README.md" not in names


def test_fetch_model_info_captures_model_bin_sha256():
    with patch("httpx.get", return_value=_mock_get_response(FAKE_HF_RESPONSE)):
        info = fetch_model_info()
    model_bin = next(f for f in info.files if f.name == "model.bin")
    assert model_bin.sha256 == "dcb76c6586fc06cbdac6dd21f14cfd129cc4cdd9dce19bf4ffa62e59cbe6e6d1"


def test_fetch_model_info_small_files_have_no_sha256():
    with patch("httpx.get", return_value=_mock_get_response(FAKE_HF_RESPONSE)):
        info = fetch_model_info()
    config = next(f for f in info.files if f.name == "config.json")
    assert config.sha256 is None
    assert config.size == 2249


def test_fetch_model_info_total_size_sums_required_files_only():
    with patch("httpx.get", return_value=_mock_get_response(FAKE_HF_RESPONSE)):
        info = fetch_model_info()
    expected = 2249 + 75538270 + 2203239 + 459861
    assert info.total_size == expected


def test_fetch_model_info_license_from_card_data():
    with patch("httpx.get", return_value=_mock_get_response(FAKE_HF_RESPONSE)):
        info = fetch_model_info()
    assert info.license == "mit"


def test_fetch_model_info_raises_on_http_error():
    with patch("httpx.get", return_value=_mock_get_response({}, status_ok=False)):
        with pytest.raises(Exception):
            fetch_model_info()


# ---------------------------------------------------------------------------
# ModelInstaller — full install flow, everything downloaded is fake bytes
# ---------------------------------------------------------------------------

def _fake_content_for(file_info: ModelFileInfo) -> bytes:
    """Deterministic fake bytes matching *file_info*'s declared size,
    and — for model.bin — its declared sha256 too, so the installer's
    real verification logic is genuinely exercised end to end."""
    if file_info.sha256:
        # Brute-searching a preimage is infeasible; instead build content
        # whose hash IS file_info.sha256 by construction: we don't need
        # the *real* whisper file, just bytes whose sha256 matches what
        # fetch_model_info() reported — so tests use a fake sha256 that
        # matches deterministic fake content instead of the real one.
        return file_info.name.encode() * 10
    return b"x" * file_info.size


def _fixture_model_info(tmp_path) -> ModelInfo:
    files = [
        ModelFileInfo(name="config.json", size=10),
        # A complete listing: model.bin always carries a checksum. Tests that
        # need other model.bin bytes replace this entry.
        ModelFileInfo(name="model.bin", size=40, sha256=hashlib.sha256(b"x" * 40).hexdigest()),
        ModelFileInfo(name="tokenizer.json", size=15),
        ModelFileInfo(name="vocabulary.txt", size=20),
    ]
    return ModelInfo(
        repo="Systran/faster-whisper-tiny",
        display_name="Whisper tiny (multilingual, CTranslate2)",
        license="mit",
        source_url="https://huggingface.co/Systran/faster-whisper-tiny",
        destination=str(tmp_path / "installed"),
        language_note="test",
        files=files,
        total_size=sum(f.size for f in files),
    )


@contextmanager
def _fake_stream(content_by_file):
    """Mimics httpx.stream("GET", url, ...) as a context manager whose
    .iter_bytes() yields the right fake content for the URL requested."""
    def _stream(method, url, **kwargs):
        name = url.rsplit("/", 1)[-1]
        content = content_by_file[name]

        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.iter_bytes = MagicMock(return_value=iter([content]))

        @contextmanager
        def _cm(*a, **k):
            yield response
        return _cm()

    with patch("httpx.stream", side_effect=_stream):
        yield


def test_install_end_to_end_success(tmp_path):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    # Make model.bin's declared sha256 match fixed fake content.
    model_bin_content = b"MODEL-BIN-CONTENT-FOR-TEST"
    info.files[1] = ModelFileInfo(name="model.bin", size=len(model_bin_content), sha256=hashlib.sha256(model_bin_content).hexdigest())
    info.total_size = sum(f.size for f in info.files)

    content_by_file = {
        "config.json": b"x" * info.files[0].size,
        "model.bin": model_bin_content,
        "tokenizer.json": b"x" * info.files[2].size,
        "vocabulary.txt": b"x" * info.files[3].size,
    }

    with patch.object(installer, "_run", wraps=installer._run):
        with patch("app.voice.model_installer.fetch_model_info", return_value=info):
            with _fake_stream(content_by_file):
                installer._run()

    state = installer.state()
    assert state.status == "complete"
    dest = tmp_path / "installed"
    assert (dest / "model.bin").read_bytes() == model_bin_content
    assert (dest / "config.json").exists()


def test_install_fails_on_checksum_mismatch(tmp_path):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    info.files[1] = ModelFileInfo(name="model.bin", size=10, sha256="0" * 64)  # will never match
    info.total_size = sum(f.size for f in info.files)

    content_by_file = {
        "config.json": b"x" * info.files[0].size,
        "model.bin": b"y" * info.files[1].size,
        "tokenizer.json": b"x" * info.files[2].size,
        "vocabulary.txt": b"x" * info.files[3].size,
    }

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with _fake_stream(content_by_file):
            installer._run()

    state = installer.state()
    assert state.status == "error"
    assert "checksum" in state.message.lower()
    assert not (tmp_path / "installed").exists()


def test_install_fails_on_size_mismatch_for_unhashed_file(tmp_path):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    info.files[0] = ModelFileInfo(name="config.json", size=999999)  # declared size won't match actual bytes below
    info.total_size = sum(f.size for f in info.files)

    content_by_file = {
        "config.json": b"short",
        "model.bin": b"x" * info.files[1].size,
        "tokenizer.json": b"x" * info.files[2].size,
        "vocabulary.txt": b"x" * info.files[3].size,
    }

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with _fake_stream(content_by_file):
            installer._run()

    state = installer.state()
    assert state.status == "error"
    assert "unexpected size" in state.message.lower()


def test_install_reports_error_when_info_fetch_fails(tmp_path):
    installer = ModelInstaller()
    with patch("app.voice.model_installer.fetch_model_info", side_effect=RuntimeError("network down")):
        installer._run()
    state = installer.state()
    assert state.status == "error"
    assert "connection" in state.message.lower() or "reach" in state.message.lower()


def test_cancel_before_download_starts_stops_cleanly(tmp_path):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    installer.cancel()  # cancel before _run() even begins downloading

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        installer._run()

    assert installer.state().status == "cancelled"


# ---------------------------------------------------------------------------
# start() / cancel() — single-flight behavior
# ---------------------------------------------------------------------------

def test_start_returns_true_and_runs_in_background(tmp_path):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    info.files[1] = ModelFileInfo(name="model.bin", size=4, sha256=hashlib.sha256(b"data").hexdigest())
    content_by_file = {
        "config.json": b"x" * info.files[0].size,
        "model.bin": b"data",
        "tokenizer.json": b"x" * info.files[2].size,
        "vocabulary.txt": b"x" * info.files[3].size,
    }

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with _fake_stream(content_by_file):
            started = installer.start()
            assert started is True
            for _ in range(50):
                if installer.state().status in ("complete", "error", "cancelled"):
                    break
                time.sleep(0.05)

    assert installer.state().status == "complete"


def test_start_returns_false_when_already_running():
    installer = ModelInstaller()
    installer._thread = MagicMock(is_alive=MagicMock(return_value=True))
    assert installer.start() is False


def test_cancel_sets_the_event():
    installer = ModelInstaller()
    assert installer._cancel_event.is_set() is False
    installer.cancel()
    assert installer._cancel_event.is_set() is True


# ---------------------------------------------------------------------------
# Incomplete listings, revision pinning, and never losing an installed model
# ---------------------------------------------------------------------------

def _good_content(info):
    return {
        "config.json": b"x" * info.files[0].size,
        "model.bin": b"x" * 40,
        "tokenizer.json": b"x" * info.files[2].size,
        "vocabulary.txt": b"x" * info.files[3].size,
    }


def _no_download(*args, **kwargs):
    raise AssertionError("nothing may be downloaded for an incomplete listing")


def test_listing_missing_a_required_file_installs_nothing(tmp_path):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    info.files = [f for f in info.files if f.name != "tokenizer.json"]

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with patch("httpx.stream", side_effect=_no_download):
            installer._run()

    state = installer.state()
    assert state.status == "error"
    assert "tokenizer.json" in state.message
    assert "nothing was downloaded or installed" in state.message
    assert not (tmp_path / "installed").exists()


def test_listing_without_model_bin_checksum_installs_nothing(tmp_path):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    info.files[1] = ModelFileInfo(name="model.bin", size=40, sha256=None)

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with patch("httpx.stream", side_effect=_no_download):
            installer._run()

    state = installer.state()
    assert state.status == "error"
    assert "checksum" in state.message
    assert not (tmp_path / "installed").exists()


@pytest.mark.parametrize("mutate,expected", [
    (lambda files: files.append(ModelFileInfo(name="config.json", size=10)), "more than once"),
    (lambda files: files.__setitem__(0, ModelFileInfo(name="config.json", size=0)), "no usable size"),
    (lambda files: files.__setitem__(1, ModelFileInfo(name="model.bin", size=40, sha256="abc")), "no checksum"),
])
def test_incomplete_reason_names_the_problem(tmp_path, mutate, expected):
    info = _fixture_model_info(tmp_path)
    assert incomplete_reason(info) is None
    mutate(info.files)
    assert expected in incomplete_reason(info)


def test_fetch_model_info_pins_the_commit_the_listing_describes():
    response = dict(FAKE_HF_RESPONSE, sha="a" * 40)
    with patch("httpx.get", return_value=_mock_get_response(response)):
        assert fetch_model_info().revision == "a" * 40


@pytest.mark.parametrize("sha", [None, "", "main", "../../evil", "A" * 39, "g" * 40])
def test_fetch_model_info_ignores_a_revision_that_is_not_a_commit_id(sha):
    response = dict(FAKE_HF_RESPONSE)
    if sha is not None:
        response["sha"] = sha
    with patch("httpx.get", return_value=_mock_get_response(response)):
        assert fetch_model_info().revision == "main"


def test_downloads_use_the_pinned_revision(tmp_path):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    info.revision = "b" * 40
    requested = []
    content = _good_content(info)

    def _stream(method, url, **kwargs):
        requested.append(url)
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.iter_bytes = MagicMock(return_value=iter([content[url.rsplit("/", 1)[-1]]]))

        @contextmanager
        def _cm():
            yield response
        return _cm()

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with patch("httpx.stream", side_effect=_stream):
            installer._run()

    assert installer.state().status == "complete"
    assert requested and all(f"/resolve/{'b' * 40}/" in url for url in requested)


def test_successful_install_replaces_an_existing_model_and_leaves_no_staging(tmp_path):
    dest = tmp_path / "installed"
    dest.mkdir()
    (dest / "model.bin").write_bytes(b"OLD")
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with _fake_stream(_good_content(info)):
            installer._run()

    assert installer.state().status == "complete"
    assert (dest / "model.bin").read_bytes() == b"x" * 40
    assert sorted(p.name for p in tmp_path.iterdir()) == ["installed"]


def test_failed_promotion_keeps_the_existing_model(tmp_path, monkeypatch):
    dest = tmp_path / "installed"
    dest.mkdir()
    (dest / "model.bin").write_bytes(b"OLD")
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    real_replace = mi.os.replace

    def _replace(src, dst):
        # Moving the old model aside works; moving the new one in fails.
        if ".staging-" in str(src):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(mi.os, "replace", _replace)
    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with _fake_stream(_good_content(info)):
            installer._run()

    assert installer.state().status == "error"
    assert (dest / "model.bin").read_bytes() == b"OLD"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["installed"]


def test_failed_download_keeps_the_existing_model(tmp_path):
    dest = tmp_path / "installed"
    dest.mkdir()
    (dest / "model.bin").write_bytes(b"OLD")
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    info.files[1] = ModelFileInfo(name="model.bin", size=40, sha256="0" * 64)  # never matches

    with patch("app.voice.model_installer.fetch_model_info", return_value=info):
        with _fake_stream(_good_content(info)):
            installer._run()

    assert installer.state().status == "error"
    assert (dest / "model.bin").read_bytes() == b"OLD"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["installed"]


def test_cancel_after_the_last_file_promotes_nothing(tmp_path):
    dest = tmp_path / "installed"
    dest.mkdir()
    (dest / "model.bin").write_bytes(b"OLD")
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    real_verify = installer._verify_file

    def _verify_then_cancel(target, file_info, hasher):
        ok = real_verify(target, file_info, hasher)
        if file_info.name == info.files[-1].name:
            installer.cancel()
        return ok

    with patch.object(installer, "_verify_file", side_effect=_verify_then_cancel):
        with patch("app.voice.model_installer.fetch_model_info", return_value=info):
            with _fake_stream(_good_content(info)):
                installer._run()

    assert installer.state().status == "cancelled"
    assert (dest / "model.bin").read_bytes() == b"OLD"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["installed"]


def test_install_failure_log_carries_no_path_or_traceback(tmp_path, caplog):
    installer = ModelInstaller()
    info = _fixture_model_info(tmp_path)
    secret_dir = str(tmp_path)

    def _boom(*args, **kwargs):
        raise OSError(f"cannot write {secret_dir}/installed/model.bin")

    with caplog.at_level("DEBUG", logger="jarvis.voice.model_installer"):
        with patch("app.voice.model_installer.fetch_model_info", return_value=info):
            with patch("httpx.stream", side_effect=_boom):
                installer._run()

    assert installer.state().status == "error"
    for record in caplog.records:
        assert record.exc_info is None
        assert secret_dir not in record.getMessage()
