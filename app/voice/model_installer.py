"""Guided local speech-model download — the "Install local speech
model" action on the setup page. Never runs without an explicit user
action (no silent download, matching CLAUDE.md's STT rules): the exact
model, source, license, size, destination, and per-file checksums are
shown before anything is fetched.

model.bin's SHA256 is fetched live from Hugging Face's API at
install/preview time, never hardcoded here — this stays correct if the
model repository is ever updated, rather than silently failing every
future install against a stale value baked into this file. The three
small supporting files (config.json, tokenizer.json, vocabulary.txt)
aren't LFS-tracked and don't carry a content hash from the API, so
their integrity check is a downloaded-byte-count match instead of a
SHA256 — stated plainly here rather than silently treating all four
files as equally verified.

What is downloaded is pinned to the exact repository revision the
listing described (`ModelInfo.revision`), so the checksums shown before
the download and the files fetched cannot come from two different
commits. A listing that does not name every required file, or names
model.bin without a checksum, installs nothing: an incomplete model
directory reported as "complete" is a speech feature that can never
work and no action that could fix it.

Nothing already installed is removed until its replacement is complete
and verified. The download is staged next to the destination, on the
same filesystem, and promoted by rename; a model that was already there
is moved aside first and put back if the promotion fails.

Runs as a background thread with cooperative cancellation and a polled
progress object — the same "an external call must never block or be
allowed to silently outlive the request that started it" shape already
used for tool execution, STT transcription, and the OS credential store
(app/core/tool_registry.py, FasterWhisperAdapter.transcribe(),
app/core/credentials.py).
"""

import hashlib
import os
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import httpx

from app.core.app_paths import models_dir
from app.core.safe_traceback import describe
from app.logging_config import get_logger

logger = get_logger("voice.model_installer")

HF_API_URL = "https://huggingface.co/api/models/{repo}?blobs=true"
HF_RESOLVE_URL = "https://huggingface.co/{repo}/resolve/{revision}/{filename}"
# A commit id as Hugging Face reports it. Anything else falls back to the
# branch name, which is what this module always used — never to a value
# taken from the response without checking its shape, because it becomes
# part of a URL.
_REVISION = re.compile(r"^[0-9a-f]{40}$")
DEFAULT_REVISION = "main"
# The one file whose integrity is checked by content rather than by size.
HASHED_FILE = "model.bin"

MODEL_REPO = "Systran/faster-whisper-tiny"
MODEL_DISPLAY_NAME = "Whisper tiny (multilingual, CTranslate2)"
MODEL_LICENSE_FALLBACK = "MIT"
MODEL_SOURCE_URL = f"https://huggingface.co/{MODEL_REPO}"
INSTALL_DIR_NAME = "faster-whisper-tiny"
REQUIRED_FILES = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")

# Honest, not a marketing claim: Whisper's own published language list is
# used verbatim; nothing here asserts JARVIS has verified quality for any
# specific language, and Montenegrin is named explicitly because it is
# NOT a separate language Whisper was trained on (distinct from, but
# often confused with, Serbian/Croatian/Bosnian, which share close
# linguistic roots but are not interchangeable for transcription purposes).
LANGUAGE_NOTE = (
    "Whisper tiny's training data covers about 99 languages, including Serbian, per "
    "OpenAI's original whisper-tiny model card. JARVIS has not independently verified "
    "transcription quality for any specific language. Montenegrin is not a separate "
    "language Whisper was trained on."
)

DOWNLOAD_CHUNK_BYTES = 256 * 1024


def default_install_dir() -> Path:
    return models_dir() / INSTALL_DIR_NAME


@dataclass
class ModelFileInfo:
    name: str
    size: int
    sha256: Optional[str] = None  # None means "verified by size only" — see module docstring


@dataclass
class ModelInfo:
    repo: str
    display_name: str
    license: str
    source_url: str
    destination: str
    language_note: str
    files: List[ModelFileInfo]
    total_size: int
    revision: str = DEFAULT_REVISION


def incomplete_reason(info: ModelInfo) -> Optional[str]:
    """Why *info* is not a complete, checkable description of the model,
    or None. Checked before a byte is downloaded."""
    names = [f.name for f in info.files]
    missing = [name for name in REQUIRED_FILES if name not in names]
    if missing:
        return f"the listing does not include {', '.join(missing)}"
    if len(names) != len(set(names)):
        return "the listing names a file more than once"
    for file_info in info.files:
        if not isinstance(file_info.size, int) or file_info.size <= 0:
            return f"the listing gives no usable size for {file_info.name}"
    hashed = next(f for f in info.files if f.name == HASHED_FILE)
    if not hashed.sha256 or not re.fullmatch(r"[0-9a-f]{64}", hashed.sha256):
        return f"the listing gives no checksum for {HASHED_FILE}"
    if info.revision != DEFAULT_REVISION and not _REVISION.match(info.revision):
        return "the listing names an unrecognised revision"
    return None


def fetch_model_info(timeout_seconds: float = 10.0) -> ModelInfo:
    """Live query to Hugging Face's API. Raises on failure — callers
    (the /onboarding/speech-model/info route, and the installer's own
    background thread) turn that into a safe, honest error rather than
    ever falling back to guessed or cached values."""
    response = httpx.get(HF_API_URL.format(repo=MODEL_REPO), timeout=timeout_seconds)
    response.raise_for_status()
    data = response.json()

    by_name = {}
    for sibling in data.get("siblings", []):
        name = sibling.get("rfilename")
        if name not in REQUIRED_FILES:
            continue
        by_name[name] = ModelFileInfo(
            name=name,
            size=sibling.get("size", 0),
            sha256=(sibling.get("lfs") or {}).get("sha256"),
        )

    files = [by_name[name] for name in REQUIRED_FILES if name in by_name]
    revision = str(data.get("sha") or "").lower()
    return ModelInfo(
        repo=MODEL_REPO,
        display_name=MODEL_DISPLAY_NAME,
        license=(data.get("cardData") or {}).get("license") or MODEL_LICENSE_FALLBACK,
        source_url=MODEL_SOURCE_URL,
        destination=str(default_install_dir()),
        language_note=LANGUAGE_NOTE,
        files=files,
        total_size=sum(f.size for f in files),
        revision=revision if _REVISION.match(revision) else DEFAULT_REVISION,
    )


@dataclass
class InstallState:
    status: str = "idle"  # idle | checking | downloading | verifying | installing | complete | error | cancelled
    current_file: str = ""
    bytes_downloaded: int = 0
    bytes_total: int = 0
    message: str = ""


class ModelInstaller:
    """One install at a time — matches this codebase's existing
    single-process, single-flight model (pending actions, the session
    token store, etc. all work the same way)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = InstallState()
        self._cancel_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def state(self) -> InstallState:
        with self._lock:
            return InstallState(**vars(self._state))

    def _set_state(self, **fields) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self._state, key, value)

    def start(self) -> bool:
        """Returns False without starting a second install if one is
        already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._cancel_event.clear()
            self._state = InstallState(status="checking", message="Checking model info…")
            thread = threading.Thread(target=self._run, daemon=True, name="jarvis-model-install")
            self._thread = thread
        thread.start()
        return True

    def cancel(self) -> None:
        self._cancel_event.set()

    def _cancelled(self) -> bool:
        if self._cancel_event.is_set():
            self._set_state(status="cancelled", message="Cancelled.")
            return True
        return False

    def _run(self) -> None:
        try:
            info = fetch_model_info()
        except Exception as exc:
            logger.warning("Could not fetch speech model info. %s", describe(exc))
            self._set_state(status="error", message="Could not reach Hugging Face to check the model. Check your connection and try again.")
            return

        problem = incomplete_reason(info)
        if problem is not None:
            logger.warning("Speech model listing refused: %s.", problem)
            self._set_state(
                status="error",
                message=f"Hugging Face's description of the model was incomplete ({problem}), "
                        "so nothing was downloaded or installed. Try again later.",
            )
            return

        self._set_state(status="downloading", bytes_total=info.total_size, bytes_downloaded=0)
        downloaded_so_far = 0
        dest_dir = Path(info.destination)
        staging: Optional[Path] = None

        try:
            dest_dir.parent.mkdir(parents=True, exist_ok=True)
            # Staged beside the destination so promotion is a rename on one
            # filesystem, never a copy that can be interrupted halfway.
            staging = Path(tempfile.mkdtemp(prefix=f".{dest_dir.name}.staging-", dir=dest_dir.parent))

            for file_info in info.files:
                if self._cancelled():
                    return

                self._set_state(current_file=file_info.name)
                target = staging / file_info.name
                hasher = hashlib.sha256()
                url = HF_RESOLVE_URL.format(
                    repo=info.repo, revision=info.revision, filename=file_info.name,
                )

                with httpx.stream("GET", url, timeout=30.0, follow_redirects=True) as response:
                    response.raise_for_status()
                    with open(target, "wb") as fh:
                        for chunk in response.iter_bytes(chunk_size=DOWNLOAD_CHUNK_BYTES):
                            if self._cancelled():
                                return
                            fh.write(chunk)
                            hasher.update(chunk)
                            downloaded_so_far += len(chunk)
                            self._set_state(bytes_downloaded=downloaded_so_far)

                if not self._verify_file(target, file_info, hasher):
                    return

            # A cancel pressed while the last file was verifying is still a
            # cancel: nothing is promoted after it.
            if self._cancelled():
                return

            self._set_state(status="installing", message="Installing…")
            self._promote(staging, dest_dir)
            staging = None

            self._set_state(status="complete", message=f"Speech model installed at {dest_dir}.")
            logger.info("Speech model installed (revision %s).", info.revision[:12])

        except Exception as exc:
            logger.warning("Speech model install failed. %s", describe(exc))
            self._set_state(status="error", message="Download failed. Check your connection and try again.")
        finally:
            if staging is not None and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _promote(staging: Path, dest_dir: Path) -> None:
        """Put the verified download in place without ever leaving the
        destination empty or half-written. An existing model is moved
        aside, not deleted, until the new one is in place; if the move in
        fails, it is put back and the failure propagates."""
        if not dest_dir.exists():
            os.replace(staging, dest_dir)
            return
        previous = Path(tempfile.mkdtemp(prefix=f".{dest_dir.name}.previous-", dir=dest_dir.parent))
        previous.rmdir()  # only the unique name is wanted; os.replace needs it absent
        os.replace(dest_dir, previous)
        try:
            os.replace(staging, dest_dir)
        except Exception:
            os.replace(previous, dest_dir)
            raise
        shutil.rmtree(previous, ignore_errors=True)

    def _verify_file(self, target: Path, file_info: ModelFileInfo, hasher) -> bool:
        self._set_state(status="verifying", message=f"Verifying {file_info.name}…")
        if file_info.sha256:
            actual = hasher.hexdigest()
            if actual != file_info.sha256:
                self._set_state(status="error", message=f"Checksum mismatch for {file_info.name} — download may be corrupted. Try again.")
                return False
        else:
            actual_size = target.stat().st_size
            if actual_size != file_info.size:
                self._set_state(status="error", message=f"{file_info.name} downloaded with an unexpected size — try again.")
                return False
        self._set_state(status="downloading")  # more files may follow
        return True


model_installer = ModelInstaller()
