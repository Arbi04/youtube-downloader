import os
import threading
import time
import zipfile
from dataclasses import FrozenInstanceError, replace

import pytest

from fakes import FakeDownloader, ManualExecutor
from youtube_downloader.config import Settings
from youtube_downloader.services.downloader import (
    DownloadError,
    JobCancelled,
    Progress,
)
from youtube_downloader.services.jobs import (
    ITEM_GAP_SECONDS,
    JobRegistry,
    JobState,
    QueueFull,
    RetryUnavailable,
)
from youtube_downloader.services.youtube import preset_by_key

ITEMS = [
    ("aaaaaaaaaaa", "One"),
    ("bbbbbbbbbbb", "Two"),
    ("ccccccccccc", "Three"),
]


@pytest.fixture
def settings(tmp_path):
    return Settings(
        temp_root=tmp_path / "jobs", max_concurrent_jobs=1, max_queued_jobs=1
    )


@pytest.fixture
def executor():
    return ManualExecutor()


def make_registry(
    settings, executor, downloader=None, clock=time.monotonic, sleep=None
):
    return JobRegistry(
        downloader or FakeDownloader(),
        settings,
        executor=executor,
        clock=clock,
        sleep=sleep or (lambda _seconds: None),
    )


class FlakyDownloader(FakeDownloader):
    """Fails matching video(s) a given number of times, then delegates to FakeDownloader."""

    def __init__(
        self,
        video_id: str,
        failures: int,
        code: str = "forbidden",
        *,
        transient: bool = True,
    ) -> None:
        super().__init__()
        self.video_id = video_id
        self.remaining = failures
        self.code = code
        self.transient = transient

    def download(self, video_id, preset, destination, on_progress, should_cancel):
        if video_id == self.video_id and self.remaining:
            self.remaining -= 1
            self.calls.append((video_id, preset.key))
            raise DownloadError(
                self.code, "Temporary refusal.", transient=self.transient
            )
        return super().download(
            video_id, preset, destination, on_progress, should_cancel
        )


def test_submitted_job_starts_queued_and_returns_frozen_snapshot(settings, executor):
    registry = make_registry(settings, executor)

    job = registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))

    assert job.state == JobState.QUEUED
    assert job.file_available is False
    assert registry.get(job.id) == job
    assert len(executor.pending) == 1
    with pytest.raises(FrozenInstanceError):
        job.progress = 50.0  # type: ignore[misc]


def test_job_completes_and_enforces_atomic_one_shot_checkout(settings, executor):
    registry = make_registry(settings, executor)
    job = registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))

    executor.run_next()

    done = registry.get(job.id)
    assert done is not None
    assert done.state == JobState.DONE
    assert done.progress == 100.0
    assert done.file_available is True

    first = registry.checkout_file(job.id)
    second = registry.checkout_file(job.id)
    assert first is not None
    assert second is None
    assert first.filename == "file.mp4"
    assert first.media_type == "video/mp4"
    assert first.path.read_bytes() == b"data"
    assert registry.get(job.id).file_available is False

    first.release()
    first.release()  # idempotent
    assert not (settings.temp_root / job.id).exists()


def test_failure_and_unexpected_errors_record_failure_and_clean_up(settings, executor):
    def fail(preset, destination, should_cancel):
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "partial.part").write_bytes(b"x")
        raise DownloadError("private", "This video is private.")

    registry = make_registry(settings, executor, FakeDownloader(behaviour=fail))
    job = registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    executor.run_next()

    failed = registry.get(job.id)
    assert failed is not None
    assert failed.state == JobState.FAILED
    assert failed.error is not None and failed.error.code == "private"
    assert not (settings.temp_root / job.id).exists()

    def crash(preset, destination, should_cancel):
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "partial.part").write_bytes(b"x")
        raise OSError("disk exploded")

    crash_registry = make_registry(settings, executor, FakeDownloader(behaviour=crash))
    crashed = crash_registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    executor.run_next()

    crashed_view = crash_registry.get(crashed.id)
    assert crashed_view is not None
    assert crashed_view.state == JobState.FAILED
    assert crashed_view.error is not None and crashed_view.error.code == "unknown"
    assert not (settings.temp_root / crashed.id).exists()


def test_cancelling_a_queued_job_never_runs_it_and_frees_its_slot_cleanly(tmp_path):
    settings = Settings(
        temp_root=tmp_path / "jobs", max_concurrent_jobs=1, max_queued_jobs=0
    )
    executor = ManualExecutor()
    downloader = FakeDownloader()
    registry = make_registry(settings, executor, downloader)

    first = registry.submit("dQw4w9WgXcQ", preset_by_key("mp3-192"))
    assert registry.cancel(first.id).state == JobState.CANCELLED

    # Slot freed immediately; cancelling did not corrupt slot capacity for later Jobs.
    second = registry.submit("dQw4w9WgXcQ", preset_by_key("mp3-192"))
    with pytest.raises(QueueFull):
        registry.submit("dQw4w9WgXcQ", preset_by_key("mp3-192"))

    executor.run_next()  # stale cancelled task must not decrement second's slot
    with pytest.raises(QueueFull):
        registry.submit("dQw4w9WgXcQ", preset_by_key("mp3-192"))

    executor.run_next()  # second runs and frees its slot
    assert downloader.calls == [("dQw4w9WgXcQ", "mp3-192")]
    assert registry.get(first.id).state == JobState.CANCELLED
    assert registry.get(second.id).state == JobState.DONE


def test_cancelling_a_running_job_stops_it_on_the_next_hook(settings, executor):
    holder: dict[str, object] = {}

    def stop_on_hook(preset, destination, should_cancel):
        holder["registry"].cancel(holder["id"])
        if should_cancel():
            raise JobCancelled()
        return destination / "never.mp4"

    registry = make_registry(
        settings, executor, FakeDownloader(behaviour=stop_on_hook)
    )
    holder["registry"] = registry
    job = registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    holder["id"] = job.id

    executor.run_next()

    assert registry.get(job.id).state == JobState.CANCELLED


def test_single_job_retries_transient_errors_staying_running_during_backoff(
    settings, executor
):
    downloader = FlakyDownloader(
        "dQw4w9WgXcQ", failures=2, code="forbidden", transient=True
    )
    observed: list[tuple[float, JobState]] = []
    holder: dict[str, object] = {}

    def record_sleep(seconds: float) -> None:
        observed.append((seconds, holder["registry"].get(holder["id"]).state))

    registry = make_registry(settings, executor, downloader, sleep=record_sleep)
    holder["registry"] = registry
    job = registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    holder["id"] = job.id

    executor.run_next()

    assert registry.get(job.id).state == JobState.DONE
    assert [call[0] for call in downloader.calls] == ["dQw4w9WgXcQ"] * 3
    assert observed == [(2.0, JobState.RUNNING), (5.0, JobState.RUNNING)]


def test_cancelling_a_single_job_during_backoff_stops_retrying(settings, executor):
    downloader = FlakyDownloader(
        "dQw4w9WgXcQ", failures=2, code="network", transient=True
    )
    holder: dict[str, object] = {}

    def cancel_during_backoff(_seconds: float) -> None:
        holder["registry"].cancel(holder["id"])

    registry = make_registry(
        settings, executor, downloader, sleep=cancel_during_backoff
    )
    holder["registry"] = registry
    job = registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    holder["id"] = job.id

    executor.run_next()

    assert registry.get(job.id).state == JobState.CANCELLED
    assert len(downloader.calls) == 1


def test_queue_full_and_snapshot_isolation_with_real_executor(tmp_path):
    settings = Settings(
        temp_root=tmp_path / "jobs", max_concurrent_jobs=1, max_queued_jobs=0
    )
    started = threading.Event()
    release = threading.Event()

    def blocking_download(preset, destination, should_cancel):
        started.set()
        release.wait(timeout=5)
        destination.mkdir(parents=True, exist_ok=True)
        path = destination / f"file.{preset.extension}"
        path.write_bytes(b"real-thread")
        return path

    registry = JobRegistry(
        FakeDownloader(behaviour=blocking_download),
        settings,
        sleep=lambda _seconds: None,
    )
    job = registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    assert started.wait(timeout=5)

    running_snapshot = registry.get(job.id)
    assert running_snapshot is not None
    assert running_snapshot.state == JobState.RUNNING
    assert running_snapshot.progress == 50.0

    with pytest.raises(QueueFull):
        registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))

    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        current = registry.get(job.id)
        if current is not None and current.finished:
            break
        time.sleep(0.01)

    finished_snapshot = registry.get(job.id)
    assert finished_snapshot is not None and finished_snapshot.state == JobState.DONE
    # Earlier snapshot stayed immutable and unmutated by worker completion.
    assert running_snapshot.state == JobState.RUNNING
    assert running_snapshot.progress == 50.0


def test_timeout_fails_the_job_without_retrying(settings, executor):
    ticks = iter([0.0, 500.0, 500.0])
    settings = replace(settings, job_timeout_seconds=1)
    downloader = FakeDownloader(
        behaviour=lambda preset, dest, should_cancel: (
            (_ for _ in ()).throw(JobCancelled())
            if should_cancel()
            else dest / "never.mp4"
        )
    )
    registry = make_registry(
        settings, executor, downloader, clock=lambda: next(ticks, 500.0)
    )
    job = registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))

    executor.run_next()

    failed = registry.get(job.id)
    assert failed is not None
    assert failed.state == JobState.FAILED
    assert failed.error is not None and failed.error.code == "timeout"
    assert failed.error.transient is False
    assert len(downloader.calls) == 1


def test_sweep_removes_only_stale_directories(settings, executor):
    registry = make_registry(settings, executor)
    settings.temp_root.mkdir(parents=True, exist_ok=True)

    stale = settings.temp_root / "old"
    fresh = settings.temp_root / "new"
    stale.mkdir()
    fresh.mkdir()
    now = time.time()
    os.utime(stale, (now - 3 * 60 * 60, now - 3 * 60 * 60))
    os.utime(fresh, (now, now))

    removed = registry.sweep(older_than_seconds=2 * 60 * 60, now=now)

    assert removed == 1
    assert not stale.exists()
    assert fresh.exists()


def test_sweep_is_a_no_op_without_a_temp_root(settings, executor):
    registry = make_registry(settings, executor)

    assert registry.sweep() == 0


# --- Batches ---------------------------------------------------------------


class FailingDownloader(FakeDownloader):
    def __init__(self, fail_on: str) -> None:
        super().__init__()
        self.fail_on = fail_on

    def download(self, video_id, preset, destination, on_progress, should_cancel):
        if video_id == self.fail_on:
            self.calls.append((video_id, preset.key))
            raise DownloadError("private", "This video is private.", transient=False)
        return super().download(
            video_id, preset, destination, on_progress, should_cancel
        )


def test_batch_runs_items_in_order_and_names_entries_from_jobs(settings, executor):
    downloader = FakeDownloader()
    registry = make_registry(settings, executor, downloader)

    batch = registry.submit_batch("A list", ITEMS[:2], preset_by_key("mp3-192"))
    assert batch.state == JobState.QUEUED
    assert batch.has_archive is False
    assert downloader.calls == []

    executor.run_next()

    done = registry.get_batch(batch.id)
    assert done is not None
    assert [job.state for job in done.items] == [JobState.DONE, JobState.DONE]
    assert done.state == JobState.DONE
    assert done.has_archive is True
    assert [call[0] for call in downloader.calls] == ["aaaaaaaaaaa", "bbbbbbbbbbb"]

    checkout = registry.checkout_archive(batch.id)
    assert checkout is not None
    assert registry.checkout_archive(batch.id) is None  # one-shot when complete
    with zipfile.ZipFile(checkout.path) as bundle:
        assert bundle.namelist() == [
            "A list/01 - One [aaaaaaaaaaa].mp3",
            "A list/02 - Two [bbbbbbbbbbb].mp3",
        ]
    checkout.release()
    assert not (settings.temp_root / batch.id).exists()


def test_batch_progress_and_retry_progress_track_running_item(settings, executor):
    observed: list[tuple[float, float]] = []
    holder: dict[str, object] = {}

    class MidProgressDownloader(FakeDownloader):
        def download(self, video_id, preset, destination, on_progress, should_cancel):
            if video_id == "bbbbbbbbbbb" and not holder.get("failed_once"):
                holder["failed_once"] = True
                raise DownloadError("private", "Private", transient=False)
            on_progress(Progress(percent=40.0, speed=10.0, eta=2))
            snap = holder["registry"].get_batch(holder["id"])
            observed.append((snap.progress, snap.retry_progress))
            return super().download(
                video_id, preset, destination, on_progress, should_cancel
            )

    registry = make_registry(settings, executor, MidProgressDownloader())
    holder["registry"] = registry
    batch = registry.submit_batch("A list", ITEMS[:2], preset_by_key("mp3-192"))
    holder["id"] = batch.id
    executor.run_next()

    assert observed[0] == (20.0, 40.0)
    registry.retry_batch(batch.id)
    executor.run_next()
    assert observed[1] == (70.0, 40.0)


def test_a_failing_item_does_not_stop_the_batch(settings, executor):
    registry = make_registry(settings, executor, FailingDownloader("bbbbbbbbbbb"))

    batch = registry.submit_batch("A list", ITEMS, preset_by_key("mp3-192"))
    executor.run_next()

    done = registry.get_batch(batch.id)
    assert done is not None
    assert [job.state for job in done.items] == [
        JobState.DONE,
        JobState.FAILED,
        JobState.DONE,
    ]
    assert done.state == JobState.DONE
    assert done.items[1].error.code == "private"

    checkout = registry.checkout_archive(batch.id)
    assert checkout is not None
    with zipfile.ZipFile(checkout.path) as bundle:
        assert bundle.namelist() == [
            "A list/01 - One [aaaaaaaaaaa].mp3",
            "A list/03 - Three [ccccccccccc].mp3",
        ]
    checkout.release()


def test_every_item_failing_leaves_no_archive(settings, executor):
    class AllFail(FakeDownloader):
        def download(self, video_id, preset, destination, on_progress, should_cancel):
            raise DownloadError("unavailable", "This video is unavailable.")

    registry = make_registry(settings, executor, AllFail())

    batch = registry.submit_batch("A list", ITEMS[:2], preset_by_key("mp4-360"))
    executor.run_next()

    failed = registry.get_batch(batch.id)
    assert failed is not None
    assert failed.state == JobState.FAILED
    assert failed.has_archive is False
    assert failed.failed == failed.items
    assert registry.checkout_archive(batch.id) is None
    assert not (settings.temp_root / batch.id).exists()


def test_cancelling_a_batch_stops_remaining_items_and_cancels_during_gap(
    settings, executor
):
    holder: dict[str, object] = {}

    class CancelFirst(FakeDownloader):
        def download(self, video_id, preset, destination, on_progress, should_cancel):
            self.calls.append((video_id, preset.key))
            holder["registry"].cancel_batch(holder["id"])
            if should_cancel():
                raise JobCancelled()
            return super().download(
                video_id, preset, destination, on_progress, should_cancel
            )

    registry = make_registry(settings, executor, CancelFirst())
    holder["registry"] = registry
    batch = registry.submit_batch("A list", ITEMS, preset_by_key("mp4-360"))
    holder["id"] = batch.id
    executor.run_next()

    cancelled = registry.get_batch(batch.id)
    assert cancelled is not None
    assert cancelled.state == JobState.CANCELLED
    assert [job.state for job in cancelled.items] == [JobState.CANCELLED] * 3
    assert cancelled.has_archive is False
    assert not (settings.temp_root / batch.id).exists()

    # Cancelling during ITEM_GAP_SECONDS stops the next item before it runs.
    gap_holder: dict[str, object] = {}

    def cancel_in_gap(_seconds: float) -> None:
        gap_holder["registry"].cancel_batch(gap_holder["id"])

    gap_dl = FakeDownloader()
    gap_reg = make_registry(settings, executor, gap_dl, sleep=cancel_in_gap)
    gap_holder["registry"] = gap_reg
    gap_batch = gap_reg.submit_batch("A list", ITEMS[:2], preset_by_key("mp3-192"))
    gap_holder["id"] = gap_batch.id
    executor.run_next()

    gap_done = gap_reg.get_batch(gap_batch.id)
    assert gap_done is not None and gap_done.state == JobState.CANCELLED
    assert [call[0] for call in gap_dl.calls] == ["aaaaaaaaaaa"]


def test_a_batch_costs_one_queue_slot(settings, executor):
    registry = make_registry(settings, executor)  # capacity 1 + 1 = 2

    registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    registry.submit_batch("A list", ITEMS, preset_by_key("mp4-720"))

    with pytest.raises(QueueFull):
        registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))


def test_archive_sanitizes_windows_unsafe_folder_and_item_titles(settings, executor):
    registry = make_registry(settings, executor)

    batch = registry.submit_batch(
        "AC/DC: Live?", [("aaaaaaaaaaa", "Track: 1/2?")], preset_by_key("mp3-192")
    )
    executor.run_next()

    checkout = registry.checkout_archive(batch.id)
    assert checkout is not None
    assert checkout.filename == "AC-DC- Live-.zip"
    with zipfile.ZipFile(checkout.path) as bundle:
        assert bundle.namelist() == [
            "AC-DC- Live-/01 - Track- 1-2- [aaaaaaaaaaa].mp3"
        ]
    checkout.release()


# --- Retrying inside the same Batch ----------------------------------------


def test_retry_reruns_only_failed_items_and_isolates_in_flight_partial_archive(
    settings, executor
):
    downloader = FlakyDownloader(
        "bbbbbbbbbbb", failures=1, code="private", transient=False
    )
    registry = make_registry(settings, executor, downloader)

    batch = registry.submit_batch("A list", ITEMS, preset_by_key("mp3-192"))
    executor.run_next()

    partial = registry.checkout_archive(batch.id)
    assert partial is not None
    assert partial.path.exists()

    # Start Retry BEFORE partial checkout is released; gen-0 stays untouched until released.
    retried = registry.retry_batch(batch.id)
    assert retried is not None
    assert retried.state == JobState.QUEUED
    assert retried.has_archive is False
    assert retried.retrying is True
    assert [job.state for job in retried.items] == [
        JobState.DONE,
        JobState.QUEUED,
        JobState.DONE,
    ]
    assert partial.path.exists()

    executor.run_next()

    done = registry.get_batch(batch.id)
    assert done is not None
    assert [job.state for job in done.items] == [JobState.DONE] * 3
    assert done.state == JobState.DONE
    assert done.retrying is False
    assert done.has_archive is True

    complete = registry.checkout_archive(batch.id)
    assert complete is not None
    assert complete.path != partial.path
    with zipfile.ZipFile(complete.path) as bundle:
        assert bundle.namelist() == [
            "A list/01 - One [aaaaaaaaaaa].mp3",
            "A list/02 - Two [bbbbbbbbbbb].mp3",
            "A list/03 - Three [ccccccccccc].mp3",
        ]

    # Releasing gen-1 while gen-0 is still streaming waits until gen-0 also releases.
    complete.release()
    assert partial.path.exists()
    partial.release()
    assert not (settings.temp_root / batch.id).exists()


def test_transient_failure_is_retried_with_backoff(settings, executor):
    downloader = FlakyDownloader("aaaaaaaaaaa", failures=2, code="forbidden")
    naps: list[float] = []
    registry = make_registry(settings, executor, downloader, sleep=naps.append)

    batch = registry.submit_batch("A list", ITEMS[:1], preset_by_key("mp3-192"))
    executor.run_next()

    done = registry.get_batch(batch.id)
    assert done is not None and done.items[0].state == JobState.DONE
    assert [call[0] for call in downloader.calls] == ["aaaaaaaaaaa"] * 3
    assert naps == [2.0, 5.0]


def test_transient_failure_gives_up_after_three_tries(settings, executor):
    downloader = FlakyDownloader("aaaaaaaaaaa", failures=99, code="network")
    naps: list[float] = []
    registry = make_registry(settings, executor, downloader, sleep=naps.append)

    batch = registry.submit_batch("A list", ITEMS[:1], preset_by_key("mp3-192"))
    executor.run_next()

    failed = registry.get_batch(batch.id)
    assert failed is not None
    assert failed.items[0].state == JobState.FAILED
    assert failed.items[0].error.code == "network"
    assert len(downloader.calls) == 3
    assert naps == [2.0, 5.0]
    assert failed.state == JobState.FAILED


def test_permanent_failures_are_not_retried(settings, executor):
    downloader = FlakyDownloader(
        "aaaaaaaaaaa", failures=99, code="private", transient=False
    )
    naps: list[float] = []
    registry = make_registry(settings, executor, downloader, sleep=naps.append)

    batch = registry.submit_batch("A list", ITEMS[:1], preset_by_key("mp3-192"))
    executor.run_next()

    failed = registry.get_batch(batch.id)
    assert failed is not None and failed.items[0].state == JobState.FAILED
    assert len(downloader.calls) == 1
    assert naps == []


def test_playlist_items_are_spaced_apart(settings, executor):
    naps: list[float] = []
    registry = make_registry(settings, executor, sleep=naps.append)

    batch = registry.submit_batch("A list", ITEMS[:2], preset_by_key("mp3-192"))
    executor.run_next()

    done = registry.get_batch(batch.id)
    assert [job.state for job in done.items] == [JobState.DONE, JobState.DONE]
    assert naps == [ITEM_GAP_SECONDS]


def test_retry_is_refused_while_queued_or_cancelled_or_missing_files_or_full(
    settings, executor
):
    downloader = FlakyDownloader(
        "bbbbbbbbbbb", failures=1, code="private", transient=False
    )
    registry = make_registry(settings, executor, downloader)

    queued_batch = registry.submit_batch("A list", ITEMS, preset_by_key("mp3-192"))
    with pytest.raises(RetryUnavailable, match="Wait for this playlist") as exc:
        registry.retry_batch(queued_batch.id)
    assert exc.value.batch.id == queued_batch.id

    registry.cancel_batch(queued_batch.id)
    with pytest.raises(RetryUnavailable, match="cancelled"):
        registry.retry_batch(queued_batch.id)

    batch = registry.submit_batch("A list", ITEMS, preset_by_key("mp3-192"))
    executor.run_next()  # stale cancelled batch exits immediately
    executor.run_next()  # runs the active batch

    # Fill capacity (2): 2 single Jobs.
    registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    registry.submit("dQw4w9WgXcQ", preset_by_key("mp4-720"))
    with pytest.raises(QueueFull) as q_exc:
        registry.retry_batch(batch.id)
    assert q_exc.value.batch is not None and q_exc.value.batch.id == batch.id

    # Remove saved files from disk behind the registry.
    for path in (settings.temp_root / batch.id).rglob("*.mp3"):
        path.unlink()
    with pytest.raises(RetryUnavailable, match="saved files are gone"):
        registry.retry_batch(batch.id)


def test_cancelling_a_queued_retry_keeps_the_saved_files(settings, executor):
    downloader = FlakyDownloader(
        "bbbbbbbbbbb", failures=1, code="private", transient=False
    )
    registry = make_registry(settings, executor, downloader)
    batch = registry.submit_batch("A list", ITEMS, preset_by_key("mp3-192"))
    executor.run_next()

    registry.retry_batch(batch.id)
    cancelled = registry.cancel_batch(batch.id)

    assert cancelled is not None
    assert cancelled.state == JobState.DONE
    assert cancelled.retrying is False
    assert cancelled.items[1].state == JobState.FAILED
    assert cancelled.items[1].error.code == "cancelled"
    assert cancelled.has_archive is True

    checkout = registry.checkout_archive(batch.id)
    assert checkout is not None
    with zipfile.ZipFile(checkout.path) as bundle:
        assert bundle.namelist() == [
            "A list/01 - One [aaaaaaaaaaa].mp3",
            "A list/03 - Three [ccccccccccc].mp3",
        ]
    checkout.release()

    # Cancelling did not turn the item into an unretryable "cancelled" state.
    registry.retry_batch(batch.id)
    executor.run_next()  # stale cancelled task is a no-op
    executor.run_next()  # new retry owns the batch

    done = registry.get_batch(batch.id)
    assert done.items[1].state == JobState.DONE
    complete = registry.checkout_archive(batch.id)
    assert complete is not None
    with zipfile.ZipFile(complete.path) as bundle:
        assert bundle.namelist() == [
            "A list/01 - One [aaaaaaaaaaa].mp3",
            "A list/02 - Two [bbbbbbbbbbb].mp3",
            "A list/03 - Three [ccccccccccc].mp3",
        ]
    complete.release()


def test_cancelling_a_running_retry_keeps_the_saved_files(settings, executor):
    holder: dict[str, object] = {}

    class CancelOnRetryDownloader(FakeDownloader):
        def __init__(self) -> None:
            super().__init__()
            self.mode = "fail_b"

        def download(self, video_id, preset, destination, on_progress, should_cancel):
            if self.mode == "fail_b" and video_id == "bbbbbbbbbbb":
                self.calls.append((video_id, preset.key))
                raise DownloadError("private", "Private", transient=False)
            if self.mode == "cancel_retry":
                self.calls.append((video_id, preset.key))
                holder["registry"].cancel_batch(holder["id"])
                raise JobCancelled()
            return super().download(
                video_id, preset, destination, on_progress, should_cancel
            )

    downloader = CancelOnRetryDownloader()
    registry = make_registry(settings, executor, downloader)
    holder["registry"] = registry
    batch = registry.submit_batch("A list", ITEMS, preset_by_key("mp3-192"))
    holder["id"] = batch.id
    executor.run_next()

    downloader.mode = "cancel_retry"
    registry.retry_batch(batch.id)
    executor.run_next()

    mid = registry.get_batch(batch.id)
    assert mid is not None
    assert mid.state == JobState.DONE
    assert mid.items[1].state == JobState.FAILED
    assert mid.items[1].error.code == "cancelled"

    downloader.mode = "succeed"
    registry.retry_batch(batch.id)
    executor.run_next()

    done = registry.get_batch(batch.id)
    assert done.items[1].state == JobState.DONE
    complete = registry.checkout_archive(batch.id)
    assert complete is not None
    with zipfile.ZipFile(complete.path) as bundle:
        assert bundle.namelist() == [
            "A list/01 - One [aaaaaaaaaaa].mp3",
            "A list/02 - Two [bbbbbbbbbbb].mp3",
            "A list/03 - Three [ccccccccccc].mp3",
        ]
    complete.release()
