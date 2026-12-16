"""In-memory Job registry, Batch runner, archive builder, and file checkout.

See ``docs/adr/0001-in-process-jobs.md`` for the single-Job model and
``docs/adr/0002-batches.md`` for why a Batch takes one worker slot and runs its
items one after another. State is lost on restart, which is acceptable while
this app is single-user and localhost-only.
"""

from __future__ import annotations

import re
import shutil
import threading
import time
import uuid
import zipfile
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Sequence

from youtube_downloader.config import Settings
from youtube_downloader.services.downloader import (
    DownloadError,
    Downloader,
    JobCancelled,
    Progress,
)
from youtube_downloader.services.youtube import Preset

SWEEP_AFTER_SECONDS = 2 * 60 * 60

# Two waits, three tries: a 403 or a dropped connection is often temporary.
RETRY_DELAYS = (2.0, 5.0)

# A Playlist walks through videos back to back; a short pause keeps YouTube
# from treating 25 requests in a row as abuse.
ITEM_GAP_SECONDS = 2.0

# Characters Windows refuses in a filename, plus control characters.
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATES = frozenset({JobState.DONE, JobState.FAILED, JobState.CANCELLED})


class QueueFull(Exception):
    """Too many Jobs or Batches in flight; the caller should back off."""

    def __init__(self, message: str, *, batch: Batch | None = None) -> None:
        super().__init__(message)
        self.batch = batch


class RetryUnavailable(Exception):
    """The Batch cannot be retried, with a snapshot and message for the UI."""

    def __init__(self, message: str, *, batch: Batch) -> None:
        super().__init__(message)
        self.batch = batch


@dataclass(frozen=True)
class Job:
    """Immutable point-in-time snapshot of a single Job or Batch item."""

    id: str
    video_id: str
    preset: Preset
    title: str | None = None
    state: JobState = JobState.QUEUED
    progress: float = 0.0
    speed: float | None = None
    eta: int | None = None
    error: DownloadError | None = None
    file_available: bool = False

    @property
    def finished(self) -> bool:
        return self.state in TERMINAL_STATES


@dataclass(frozen=True)
class Batch:
    """Immutable point-in-time snapshot of a Playlist Batch."""

    id: str
    playlist_title: str
    preset: Preset
    items: tuple[Job, ...]
    state: JobState = JobState.QUEUED
    has_archive: bool = False
    retrying: bool = False

    @property
    def finished(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def saved(self) -> tuple[Job, ...]:
        return tuple(job for job in self.items if job.state == JobState.DONE)

    @property
    def failed(self) -> tuple[Job, ...]:
        return tuple(job for job in self.items if job.state == JobState.FAILED)

    @property
    def progress(self) -> float:
        if not self.items:
            return 0.0
        if self.finished:
            return 100.0
        settled = sum(1 for job in self.items if job.finished)
        running = next(
            (job.progress for job in self.items if job.state == JobState.RUNNING), 0.0
        )
        return round((settled + running / 100) / len(self.items) * 100, 1)

    @property
    def retry_item(self) -> Job | None:
        """The item a Retry is currently downloading, if any."""
        return next(
            (job for job in self.items if job.state == JobState.RUNNING), None
        )

    @property
    def retry_progress(self) -> float:
        """During a Retry the bar belongs to the item being retried."""
        item = self.retry_item
        return round(item.progress, 1) if item else 0.0


@dataclass(frozen=True)
class FileCheckout:
    """Checked-out artifact handle with idempotent release cleanup."""

    path: Path
    filename: str
    media_type: str
    release: Callable[[], None]


@dataclass
class _JobRecord:
    id: str
    video_id: str
    preset: Preset
    title: str | None = None
    state: JobState = JobState.QUEUED
    progress: float = 0.0
    speed: float | None = None
    eta: int | None = None
    error: DownloadError | None = None
    file_path: Path | None = None
    started_at: float | None = None
    cancel_requested: bool = False
    timed_out: bool = False
    file_claimed: bool = False

    @property
    def finished(self) -> bool:
        return self.state in TERMINAL_STATES

    def reset_for_retry(self) -> None:
        """Clear attempt metrics while keeping the Job running during backoff."""
        self.state = JobState.RUNNING
        self.progress = 0.0
        self.speed = None
        self.eta = None
        self.error = None

    def requeue(self) -> None:
        """Put a failed Batch item back in line for a manual Retry."""
        self.reset_for_retry()
        self.state = JobState.QUEUED
        self.cancel_requested = False
        self.timed_out = False

    def snapshot(self) -> Job:
        return Job(
            id=self.id,
            video_id=self.video_id,
            preset=self.preset,
            title=self.title,
            state=self.state,
            progress=self.progress,
            speed=self.speed,
            eta=self.eta,
            error=self.error,
            file_available=(
                self.state == JobState.DONE
                and self.file_path is not None
                and not self.file_claimed
            ),
        )


@dataclass
class _BatchRecord:
    id: str
    playlist_title: str
    preset: Preset
    items: list[_JobRecord]
    state: JobState = JobState.QUEUED
    zip_path: Path | None = None
    cancel_requested: bool = False
    retrying: bool = False
    generation: int = 0
    archive_claimed: bool = False
    active_readers: dict[Path, int] = field(default_factory=dict)

    @property
    def finished(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def saved(self) -> list[_JobRecord]:
        return [job for job in self.items if job.state == JobState.DONE]

    @property
    def failed(self) -> list[_JobRecord]:
        return [job for job in self.items if job.state == JobState.FAILED]

    def snapshot(self) -> Batch:
        return Batch(
            id=self.id,
            playlist_title=self.playlist_title,
            preset=self.preset,
            items=tuple(job.snapshot() for job in self.items),
            state=self.state,
            has_archive=(self.zip_path is not None and not self.archive_claimed),
            retrying=self.retrying,
        )


def _safe_name(value: str, fallback: str) -> str:
    """A single path component that every OS accepts, capped for sanity."""
    cleaned = _UNSAFE_NAME.sub("-", value or "").strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:80].strip(" .") or fallback


def _build_archive(batch: _BatchRecord, archive_dir: Path) -> Path | None:
    """Pack saved Batch items into a generation-scoped ZIP using Job fields."""
    if not batch.saved:
        return None

    archive_dir.mkdir(parents=True, exist_ok=True)
    folder = _safe_name(batch.playlist_title, "Playlist")
    archive = archive_dir / f"{folder}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
        for index, job in enumerate(batch.items, start=1):
            if job.state != JobState.DONE or job.file_path is None:
                continue
            title = _safe_name(job.title or job.video_id, job.video_id)
            ext = job.file_path.suffix or f".{job.preset.extension}"
            entry = f"{index:02d} - {title} [{job.video_id}]{ext}"
            bundle.write(job.file_path, arcname=f"{folder}/{entry}")
    return archive


class JobRegistry:
    """Owns Job/Batch scheduling, snapshots, retries, and temp artifact lifecycle."""

    def __init__(
        self,
        downloader: Downloader,
        settings: Settings,
        executor: Executor | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._downloader = downloader
        self._settings = settings
        self._executor = executor or ThreadPoolExecutor(
            max_workers=settings.max_concurrent_jobs
        )
        self._clock = clock
        self._sleep = sleep or time.sleep
        self._jobs: dict[str, _JobRecord] = {}
        self._batches: dict[str, _BatchRecord] = {}
        self._slots: set[tuple[str, int]] = set()
        self._lock = threading.RLock()

    @property
    def capacity(self) -> int:
        """Concurrent slots plus waiting slots."""
        return self._settings.max_concurrent_jobs + self._settings.max_queued_jobs

    def submit(self, video_id: str, preset: Preset) -> Job:
        with self._lock:
            self._enforce_capacity()
            record = _JobRecord(
                id=uuid.uuid4().hex[:12], video_id=video_id, preset=preset
            )
            self._jobs[record.id] = record
            self._slots.add((record.id, 0))
            snapshot = record.snapshot()

        self._executor.submit(self._run_job, record, 0)
        return snapshot

    def submit_batch(
        self,
        playlist_title: str,
        items: Sequence[tuple[str, str]],
        preset: Preset,
    ) -> Batch:
        """Queue a Playlist Batch. One Batch costs one slot, not one per item."""
        with self._lock:
            self._enforce_capacity()
            record = _BatchRecord(
                id=uuid.uuid4().hex[:12],
                playlist_title=playlist_title,
                preset=preset,
                items=[
                    _JobRecord(
                        id=uuid.uuid4().hex[:12],
                        video_id=video_id,
                        preset=preset,
                        title=title,
                    )
                    for video_id, title in items
                ],
            )
            self._batches[record.id] = record
            self._slots.add((record.id, 0))
            snapshot = record.snapshot()

        self._executor.submit(self._run_batch, record, None, 0)
        return snapshot

    def retry_batch(self, batch_id: str) -> Batch | None:
        """Re-run the failed items of a finished Batch, in place."""
        stale_archive_dir: Path | None = None
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None:
                return None
            if not batch.finished:
                raise RetryUnavailable(
                    "Wait for this playlist to finish before retrying.",
                    batch=batch.snapshot(),
                )
            if batch.state == JobState.CANCELLED:
                raise RetryUnavailable(
                    "This playlist was cancelled. Start it again to download it.",
                    batch=batch.snapshot(),
                )

            targets = [
                (position, job)
                for position, job in enumerate(batch.items, start=1)
                if job.state == JobState.FAILED
            ]
            if not targets:
                raise RetryUnavailable(
                    "Every video in this playlist was saved.",
                    batch=batch.snapshot(),
                )

            missing = [
                job
                for job in batch.saved
                if job.file_path is None or not job.file_path.exists()
            ]
            if missing:
                raise RetryUnavailable(
                    "The saved files are gone after the archive was downloaded. "
                    "Start this playlist again.",
                    batch=batch.snapshot(),
                )

            if len(self._slots) >= self.capacity:
                raise QueueFull(
                    "Too many downloads in flight. Try again in a moment.",
                    batch=batch.snapshot(),
                )

            for _, job in targets:
                job.requeue()

            old_zip = batch.zip_path
            if old_zip is not None and not batch.active_readers.get(old_zip, 0):
                stale_archive_dir = old_zip.parent

            batch.state = JobState.QUEUED
            batch.zip_path = None
            batch.archive_claimed = False
            batch.cancel_requested = False
            batch.retrying = True
            batch.generation += 1
            generation = batch.generation
            self._slots.add((batch.id, generation))
            snapshot = batch.snapshot()

        if stale_archive_dir is not None:
            shutil.rmtree(stale_archive_dir, ignore_errors=True)

        self._executor.submit(self._run_batch, batch, targets, generation)
        return snapshot

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            record = self._jobs.get(job_id)
            return record.snapshot() if record is not None else None

    def get_batch(self, batch_id: str) -> Batch | None:
        with self._lock:
            record = self._batches.get(batch_id)
            return record.snapshot() if record is not None else None

    def cancel(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.finished:
                return job.snapshot()

            job.cancel_requested = True
            if job.state == JobState.QUEUED:
                job.state = JobState.CANCELLED
                self._slots.discard((job.id, 0))
            return job.snapshot()

    def cancel_batch(self, batch_id: str) -> Batch | None:
        to_remove: Path | None = None
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None:
                return None
            if batch.finished:
                return batch.snapshot()

            batch.cancel_requested = True
            if batch.state == JobState.QUEUED:
                self._slots.discard((batch.id, batch.generation))
                to_remove = self._settle_cancelled(
                    batch,
                    list(enumerate(batch.items, start=1)),
                    keep_saved=batch.retrying,
                )
                # Supersede the deferred executor callback so it becomes a no-op.
                batch.generation += 1
            snapshot = batch.snapshot()

        if to_remove is not None:
            shutil.rmtree(to_remove, ignore_errors=True)
        return snapshot

    def checkout_file(self, job_id: str) -> FileCheckout | None:
        """Atomically claim a completed single Job's file for one-shot delivery."""
        with self._lock:
            job = self._jobs.get(job_id)
            if (
                job is None
                or job.state != JobState.DONE
                or job.file_claimed
                or job.file_path is None
            ):
                return None
            file_path = job.file_path
            if not file_path.exists():
                return None
            job.file_claimed = True
            media_type = (
                "audio/mpeg" if job.preset.extension == "mp3" else "video/mp4"
            )

        released = False

        def release() -> None:
            nonlocal released
            with self._lock:
                if released:
                    return
                released = True
            shutil.rmtree(self._job_dir(job_id), ignore_errors=True)

        return FileCheckout(
            path=file_path,
            filename=file_path.name,
            media_type=media_type,
            release=release,
        )

    def checkout_archive(self, batch_id: str) -> FileCheckout | None:
        """Claim a Batch ZIP archive; complete archives are one-shot, partials stay."""
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None or batch.zip_path is None or batch.archive_claimed:
                return None
            zip_path = batch.zip_path
            if not zip_path.exists():
                return None
            if batch.finished and not batch.failed:
                batch.archive_claimed = True
            batch.active_readers[zip_path] = (
                batch.active_readers.get(zip_path, 0) + 1
            )

        released = False

        def release() -> None:
            nonlocal released
            to_remove: Path | None = None
            with self._lock:
                if released:
                    return
                released = True
                remaining = batch.active_readers.get(zip_path, 0) - 1
                if remaining > 0:
                    batch.active_readers[zip_path] = remaining
                else:
                    batch.active_readers.pop(zip_path, None)
                    if batch.archive_claimed and not batch.active_readers:
                        to_remove = self._batch_dir(batch.id)
                    elif zip_path != batch.zip_path:
                        to_remove = zip_path.parent
            if to_remove is not None:
                shutil.rmtree(to_remove, ignore_errors=True)

        return FileCheckout(
            path=zip_path,
            filename=zip_path.name,
            media_type="application/zip",
            release=release,
        )

    def sweep(
        self, older_than_seconds: int = SWEEP_AFTER_SECONDS, now: float | None = None
    ) -> int:
        """Remove temp directories left behind by a previous run."""
        current = time.time() if now is None else now
        cutoff = current - older_than_seconds
        root = self._settings.temp_root
        if not root.exists():
            return 0

        removed = 0
        for entry in root.iterdir():
            if not entry.is_dir():
                continue
            try:
                modified = entry.stat().st_mtime
            except OSError:
                continue
            if modified < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        return removed

    def _enforce_capacity(self) -> None:
        if len(self._slots) >= self.capacity:
            raise QueueFull("Too many downloads in flight. Try again in a moment.")

    def _job_dir(self, job_id: str) -> Path:
        return self._settings.temp_root / job_id

    def _batch_dir(self, batch_id: str) -> Path:
        return self._settings.temp_root / batch_id

    def _archive_dir(self, batch: _BatchRecord) -> Path:
        return self._batch_dir(batch.id) / f"archive-{batch.generation}"

    @staticmethod
    def _restore_failed(targets: Sequence[tuple[int, _JobRecord]]) -> None:
        """Leave cancelled Retry items retryable instead of losing them."""
        for _, job in targets:
            if job.state not in (JobState.DONE, JobState.FAILED):
                job.state = JobState.FAILED
                job.error = DownloadError("cancelled", "The retry was cancelled.")

    def _settle_cancelled(
        self,
        batch: _BatchRecord,
        targets: Sequence[tuple[int, _JobRecord]],
        keep_saved: bool,
    ) -> Path | None:
        """Finish a cancelled run; return any temp directory safe to delete."""
        to_remove: Path | None = None
        if keep_saved and batch.saved:
            self._restore_failed(targets)
            batch.zip_path = _build_archive(batch, self._archive_dir(batch))
            batch.state = JobState.DONE
        else:
            for _, job in targets:
                if job.state != JobState.DONE:
                    job.state = JobState.CANCELLED
            batch.state = JobState.CANCELLED
            if not batch.active_readers:
                to_remove = self._batch_dir(batch.id)
        batch.retrying = False
        return to_remove

    def _run_job(self, job: _JobRecord, generation: int) -> None:
        with self._lock:
            if (
                (job.id, generation) not in self._slots
                or job.cancel_requested
                or job.state == JobState.CANCELLED
            ):
                self._slots.discard((job.id, generation))
                if not job.finished:
                    job.state = JobState.CANCELLED
                return
            job.state = JobState.RUNNING

        try:
            self._perform_with_retries(job, self._job_dir(job.id), lambda: False)
        finally:
            with self._lock:
                self._slots.discard((job.id, generation))

    def _run_batch(
        self,
        batch: _BatchRecord,
        targets: Sequence[tuple[int, _JobRecord]] | None,
        generation: int,
    ) -> None:
        resumed = targets is not None
        if targets is None:
            targets = list(enumerate(batch.items, start=1))

        cancelled_early_dir: Path | None = None
        with self._lock:
            if generation != batch.generation or (batch.id, generation) not in self._slots:
                return
            if batch.cancel_requested:
                self._slots.discard((batch.id, generation))
                cancelled_early_dir = self._settle_cancelled(batch, targets, resumed)
                batch_dir = None
            else:
                batch.state = JobState.RUNNING
                batch_dir = self._batch_dir(batch.id)

        if batch_dir is None:
            if cancelled_early_dir is not None:
                shutil.rmtree(cancelled_early_dir, ignore_errors=True)
            return

        def batch_cancelled() -> bool:
            with self._lock:
                return batch.cancel_requested

        try:
            for position, (index, job) in enumerate(targets):
                if position and not batch_cancelled():
                    self._sleep(ITEM_GAP_SECONDS)
                if batch_cancelled():
                    with self._lock:
                        if job.state != JobState.DONE:
                            job.state = JobState.CANCELLED
                    continue
                self._perform_with_retries(job, batch_dir / f"{index:02d}", batch_cancelled)
        finally:
            with self._lock:
                self._slots.discard((batch.id, generation))

        to_remove: Path | None = None
        with self._lock:
            if batch.cancel_requested:
                to_remove = self._settle_cancelled(batch, targets, resumed)
            elif batch.saved:
                batch.zip_path = _build_archive(batch, self._archive_dir(batch))
                batch.state = JobState.DONE
            else:
                batch.state = JobState.FAILED
                if not batch.active_readers:
                    to_remove = batch_dir
            batch.retrying = False

        if to_remove is not None:
            shutil.rmtree(to_remove, ignore_errors=True)

    def _perform_with_retries(
        self,
        job: _JobRecord,
        destination: Path,
        is_cancelled: Callable[[], bool],
    ) -> None:
        """Run one single Job or Batch item with backoff on transient errors."""
        attempts = len(RETRY_DELAYS) + 1

        def cancelled() -> bool:
            if is_cancelled():
                return True
            with self._lock:
                return job.cancel_requested

        for attempt in range(1, attempts + 1):
            if attempt > 1:
                if not cancelled():
                    with self._lock:
                        job.reset_for_retry()
                    self._sleep(RETRY_DELAYS[attempt - 2])
                if cancelled():
                    with self._lock:
                        job.state = JobState.CANCELLED
                        job.error = None
                    return

            self._perform(job, destination, is_cancelled)
            if (
                job.state != JobState.FAILED
                or job.error is None
                or not job.error.transient
                or attempt == attempts
            ):
                return

    def _perform(
        self,
        job: _JobRecord,
        destination: Path,
        is_cancelled: Callable[[], bool],
    ) -> None:
        """Download one item and record its outcome."""
        cancelled_before = is_cancelled()
        with self._lock:
            if cancelled_before or job.cancel_requested:
                job.state = JobState.CANCELLED
                job.error = None
                return
            job.state = JobState.RUNNING
            job.started_at = self._clock()

        def on_progress(progress: Progress) -> None:
            with self._lock:
                job.progress = progress.percent
                job.speed = progress.speed
                job.eta = progress.eta

        def should_cancel() -> bool:
            if is_cancelled():
                return True
            with self._lock:
                if job.cancel_requested:
                    return True
                started = (
                    job.started_at if job.started_at is not None else self._clock()
                )
                if self._clock() - started > self._settings.job_timeout_seconds:
                    job.timed_out = True
                    return True
            return False

        try:
            path = self._downloader.download(
                job.video_id, job.preset, destination, on_progress, should_cancel
            )
        except JobCancelled:
            with self._lock:
                if job.timed_out:
                    job.state = JobState.FAILED
                    job.error = DownloadError(
                        "timeout",
                        "The download took too long and was stopped.",
                    )
                else:
                    job.state = JobState.CANCELLED
            shutil.rmtree(destination, ignore_errors=True)
        except DownloadError as exc:
            with self._lock:
                job.state = JobState.FAILED
                job.error = exc
            shutil.rmtree(destination, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user as text
            with self._lock:
                job.state = JobState.FAILED
                job.error = DownloadError("unknown", f"Download failed: {exc}")
            shutil.rmtree(destination, ignore_errors=True)
        else:
            with self._lock:
                job.state = JobState.DONE
                job.progress = 100.0
                job.speed = None
                job.eta = 0
                job.file_path = path
