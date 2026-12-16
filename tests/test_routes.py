import html
import io
import json
import re
import zipfile

import pytest
from fastapi.testclient import TestClient

from fakes import PLAYLIST_ID, FakeDownloader, ManualExecutor
from youtube_downloader.app import create_app
from youtube_downloader.config import Settings
from youtube_downloader.services.downloader import (
    DownloadError,
    Progress,
    RawPlaylistItem,
    RawPlaylistPreview,
    RawPreview,
)

VIDEO_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
VIDEO_ID = "dQw4w9WgXcQ"
PLAYLIST_URL = f"https://www.youtube.com/playlist?list={PLAYLIST_ID}"

BATCH_ITEMS = [
    ["aaaaaaaaaaa", "First song"],
    ["bbbbbbbbbbb", "Second song"],
    ["ccccccccccc", "Third song"],
]


@pytest.fixture
def client_factory(tmp_path):
    def build(downloader=None, max_concurrent=1, max_queued=1):
        settings = Settings(
            temp_root=tmp_path / "jobs",
            max_concurrent_jobs=max_concurrent,
            max_queued_jobs=max_queued,
        )
        downloader = downloader or FakeDownloader()
        executor = ManualExecutor()
        app = create_app(
            settings=settings,
            downloader=downloader,
            executor=executor,
            sleep=lambda seconds: None,
        )
        return TestClient(app), downloader, executor

    return build


def _start_job(client, preset="mp4-720", max_height="720"):
    response = client.post(
        "/jobs",
        data={"video_id": VIDEO_ID, "preset": preset, "max_height": max_height},
    )
    job_id = re.search(r'hx-get="/jobs/([0-9a-f]+)"', response.text)
    return response, (job_id.group(1) if job_id else None)


def test_index_renders_the_form(client_factory):
    client, _, _ = client_factory()

    response = client.get("/")

    assert response.status_code == 200
    assert 'hx-post="/preview"' in response.text
    assert "Check link" in response.text


def test_static_assets_are_served_locally(client_factory):
    client, _, _ = client_factory()

    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/htmx.min.js").status_code == 200


def test_preview_renders_metadata_and_presets(client_factory):
    client, _, _ = client_factory()

    response = client.post("/preview", data={"url": VIDEO_URL})

    assert response.status_code == 200
    assert "Test video" in response.text
    assert "3:42" in response.text
    assert "MP4 360p" in response.text
    assert "MP4 480p" in response.text
    assert "MP4 1440p" in response.text
    assert "MP3 128k" in response.text
    assert "MP3 192k" in response.text
    assert "MP3 320k" in response.text
    assert "VP9/AV1" not in response.text


def test_preview_keeps_taller_presets_visible_but_disabled(client_factory):
    client, _, _ = client_factory()  # fake video tops out at 720p

    response = client.post("/preview", data={"url": VIDEO_URL})

    assert "max 720p" in response.text
    compact = " ".join(response.text.split())
    assert 'value="mp4-1080" disabled' in compact
    assert 'value="mp4-1440" disabled' in compact
    assert "usually VP9/AV1" not in response.text


@pytest.mark.parametrize("heights", [(1080, 1440), ()])
def test_preview_notes_the_codec_on_the_1440_preset(client_factory, heights):
    downloader = FakeDownloader(
        RawPreview(
            video_id=VIDEO_ID,
            title="Tall video",
            duration_seconds=60,
            thumbnail_url=None,
            heights=heights,
        )
    )
    client, _, _ = client_factory(downloader)

    response = client.post("/preview", data={"url": VIDEO_URL})

    assert "usually VP9/AV1" in response.text
    assert 'value="mp4-1440" disabled' not in " ".join(response.text.split())


def test_preview_keeps_360_enabled_with_ceiling_note_on_240p_video(client_factory):
    downloader = FakeDownloader(
        RawPreview(
            video_id=VIDEO_ID,
            title="Old clip",
            duration_seconds=30,
            thumbnail_url=None,
            heights=(144, 240),
        )
    )
    client, _, _ = client_factory(downloader)

    response = client.post("/preview", data={"url": VIDEO_URL})
    compact = " ".join(response.text.split())

    assert 'value="mp4-360" disabled' not in compact
    assert 'value="mp4-360" > <span class="preset-label">MP4 360p</span> <span class="preset-note">max 240p</span>' in compact
    assert 'value="mp4-480" disabled' in compact
    assert "usually VP9/AV1" not in response.text


def test_preview_rejects_non_youtube_links(client_factory):
    client, _, _ = client_factory()

    response = client.post("/preview", data={"url": "https://vimeo.com/12345"})

    assert response.status_code == 200
    assert "not a YouTube link" in response.text


def test_preview_surfaces_engine_errors(client_factory):
    class BrokenDownloader(FakeDownloader):
        def preview(self, video_id):
            raise DownloadError("bot_check", "Set YTDLP_COOKIES_FILE and retry.")

    client, _, _ = client_factory(BrokenDownloader())

    response = client.post("/preview", data={"url": VIDEO_URL})

    assert response.status_code == 200
    assert "YTDLP_COOKIES_FILE" in response.text


def test_starting_a_job_renders_a_polling_progress_bar(client_factory):
    client, downloader, _ = client_factory()

    response, job_id = _start_job(client)

    assert response.status_code == 200
    assert job_id is not None
    assert 'hx-trigger="every 1s"' in response.text
    assert "Cancel" in response.text
    assert downloader.calls == []


def test_finished_job_offers_the_file_and_stops_polling(client_factory):
    client, _, executor = client_factory()
    _, job_id = _start_job(client)

    executor.run_next()
    response = client.get(f"/jobs/{job_id}")

    assert "Save file" in response.text
    assert "hx-trigger" not in response.text


@pytest.mark.parametrize("preset", ["mp4-1080", "mp4-1440"])
def test_preset_above_the_video_height_is_refused(client_factory, preset):
    client, _, _ = client_factory()

    response, job_id = _start_job(client, preset=preset, max_height="720")

    assert response.status_code == 409
    assert job_id is None
    assert "tops out at 720p" in response.text


def test_lowest_mp4_preset_is_accepted_as_a_ceiling_for_a_240p_video(client_factory):
    client, _, _ = client_factory()

    accepted, job_id = _start_job(client, preset="mp4-360", max_height="240")
    refused, refused_job_id = _start_job(client, preset="mp4-480", max_height="240")

    assert accepted.status_code == 200
    assert job_id is not None
    assert refused.status_code == 409
    assert refused_job_id is None
    assert "tops out at 240p" in refused.text


def test_queue_full_is_refused(client_factory):
    client, _, _ = client_factory(max_concurrent=1, max_queued=0)

    first, _ = _start_job(client)
    second, _ = _start_job(client)

    assert first.status_code == 200
    assert second.status_code == 429
    assert "Too many downloads" in second.text


def test_cancelling_a_job_shows_the_cancelled_state(client_factory):
    client, downloader, executor = client_factory()
    _, job_id = _start_job(client)

    cancelled = client.post(f"/jobs/{job_id}/cancel")
    executor.run_next()

    assert "Cancelled" in cancelled.text
    assert downloader.calls == []
    assert "Cancelled" in client.get(f"/jobs/{job_id}").text


def test_file_is_served_once_then_removed(client_factory):
    client, _, executor = client_factory()
    _, job_id = _start_job(client)
    executor.run_next()

    response = client.get(f"/jobs/{job_id}/file")

    assert response.status_code == 200
    assert response.content == b"data"
    assert "attachment" in response.headers["content-disposition"]
    assert client.get(f"/jobs/{job_id}/file").status_code == 404


def test_unknown_job_returns_404(client_factory):
    client, _, _ = client_factory()

    assert client.get("/jobs/deadbeef").status_code == 404

# --- Playlists and batches -------------------------------------------------


def _hidden_items(page: str) -> str:
    """Read the ``items`` field the way a browser would.

    The value is HTML-escaped inside an attribute, so a test that builds the JSON
    by hand would not notice a broken attribute — which is exactly how the
    playlist form shipped broken once. Match either quote style.
    """
    match = re.search(
        r'<input[^>]*name="items"[^>]*value=(?:"([^"]*)"|\'([^\']*)\')', page
    )
    assert match, "the playlist form has no items field"
    return html.unescape(match.group(1) if match.group(1) is not None else match.group(2))


def _start_batch(client, preset="mp3-192"):
    response = client.post(
        "/batches",
        data={
            "playlist_title": "Test playlist",
            "preset": preset,
            "items": json.dumps(BATCH_ITEMS),
        },
    )
    match = re.search(r'hx-get="/batches/([0-9a-f]+)"', response.text)
    return response, (match.group(1) if match else None)


def test_playlist_preview_lists_items_and_offers_every_preset(client_factory):
    client, downloader, _ = client_factory()

    response = client.post("/preview", data={"url": PLAYLIST_URL})

    assert response.status_code == 200
    assert "Test playlist" in response.text
    assert "3 videos" in response.text
    assert "First song" in response.text
    assert "Third song" in response.text
    assert downloader.playlist_calls == [PLAYLIST_ID]
    assert "MP3 320k" in response.text
    assert "usually VP9/AV1" in response.text
    assert "tens of GB" in response.text
    assert "disabled" not in response.text


def test_starting_a_batch_renders_a_polling_checklist(client_factory):
    client, downloader, _ = client_factory()

    response, batch_id = _start_batch(client)

    assert response.status_code == 200
    assert batch_id is not None
    assert 'hx-trigger="every 1s"' in response.text
    assert "First song" in response.text
    assert "Cancel" in response.text
    assert downloader.calls == []


def test_finished_batch_offers_the_archive_and_stops_polling(client_factory):
    client, _, executor = client_factory()
    _, batch_id = _start_batch(client)

    executor.run_next()
    response = client.get(f"/batches/{batch_id}")

    assert "Save archive (3 files)" in response.text
    assert "hx-trigger" not in response.text


def test_archive_is_a_zip_with_the_items_in_order(client_factory):
    client, _, executor = client_factory()
    _, batch_id = _start_batch(client)
    executor.run_next()

    response = client.get(f"/batches/{batch_id}/zip")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
        assert bundle.namelist() == [
            "Test playlist/01 - First song [aaaaaaaaaaa].mp3",
            "Test playlist/02 - Second song [bbbbbbbbbbb].mp3",
            "Test playlist/03 - Third song [ccccccccccc].mp3",
        ]


def test_archive_is_served_once_then_removed(client_factory):
    client, _, executor = client_factory()
    _, batch_id = _start_batch(client)
    executor.run_next()

    assert client.get(f"/batches/{batch_id}/zip").status_code == 200
    assert client.get(f"/batches/{batch_id}/zip").status_code == 404


def test_a_full_queue_refuses_a_batch(client_factory):
    client, _, _ = client_factory(max_concurrent=1, max_queued=0)

    first, _ = _start_batch(client)
    second, _ = _start_batch(client)

    assert first.status_code == 200
    assert second.status_code == 429
    assert "Too many downloads" in second.text


def test_a_batch_with_a_bad_video_id_is_refused(client_factory):
    client, downloader, _ = client_factory()

    response = client.post(
        "/batches",
        data={
            "playlist_title": "Test playlist",
            "preset": "mp3-192",
            "items": json.dumps([["short", "A song"]]),
        },
    )

    assert response.status_code == 200
    assert "cannot download" in response.text
    assert downloader.calls == []


def test_the_rendered_playlist_form_starts_a_batch(client_factory):
    """The browser posts the hidden field as rendered; no hand-built JSON.

    Regression: ``tojson`` does not escape ``"``, so a double-quoted attribute
    was truncated at the first key and the server received ``[[``.
    """
    client, downloader, _ = client_factory()

    page = client.post("/preview", data={"url": PLAYLIST_URL}).text
    items = _hidden_items(page)
    assert json.loads(items) == BATCH_ITEMS

    response = client.post(
        "/batches",
        data={"playlist_title": "Test playlist", "preset": "mp3-192", "items": items},
    )

    assert response.status_code == 200
    assert "no longer valid" not in response.text
    assert "First song" in response.text
    assert 'hx-get="/batches/' in response.text
    assert downloader.calls == []


def test_a_batch_with_unreadable_items_is_refused(client_factory):
    client, _, _ = client_factory()

    response = client.post(
        "/batches",
        data={"playlist_title": "x", "preset": "mp3-192", "items": "not json"},
    )

    assert response.status_code == 200
    assert "out of date" in response.text


def test_cancelling_a_batch_shows_the_cancelled_state(client_factory):
    client, downloader, executor = client_factory()
    _, batch_id = _start_batch(client)

    cancelled = client.post(f"/batches/{batch_id}/cancel")
    executor.run_next()

    assert "Cancelled" in cancelled.text
    assert downloader.calls == []
    assert "Cancelled" in client.get(f"/batches/{batch_id}").text


def test_unknown_batch_returns_404(client_factory):
    client, _, _ = client_factory()

    assert client.get("/batches/deadbeef").status_code == 404


# --- Retrying the items that failed ----------------------------------------


class FailOnceDownloader(FakeDownloader):
    """Fails one video until the test asks it to recover."""

    def __init__(self, video_id: str) -> None:
        super().__init__()
        self.failing = video_id

    def download(self, video_id, preset, destination, on_progress, should_cancel):
        if video_id == self.failing:
            self.calls.append((video_id, preset.key))
            raise DownloadError("private", "This video is private.")
        return super().download(
            video_id, preset, destination, on_progress, should_cancel
        )


def test_retrying_failed_items_continues_the_same_batch(client_factory):
    downloader = FailOnceDownloader("bbbbbbbbbbb")
    client, _, executor = client_factory(downloader)
    _, batch_id = _start_batch(client)
    executor.run_next()

    finished = client.get(f"/batches/{batch_id}")
    assert "2 of 3 saved" in finished.text
    assert "Save archive (2 files)" in finished.text
    assert "Retry 1 failed item" in finished.text

    downloader.failing = None
    retried = client.post(f"/batches/{batch_id}/retry")

    assert retried.status_code == 200
    # Same Batch and same counter; the archive is rebuilt, so no stale link.
    assert f'/batches/{batch_id}/zip' not in retried.text
    assert "2 of 3 saved" in retried.text
    assert "of the item being retried" in retried.text
    assert "First song" in retried.text
    assert "Third song" in retried.text
    assert "Save the earlier archive" not in retried.text

    executor.run_next()
    done = client.get(f"/batches/{batch_id}")

    assert "3 of 3 saved" in done.text
    assert done.text.count("Save archive (3 files)") == 1
    assert "Retry" not in done.text
    assert "Save the earlier archive" not in done.text


def test_saving_a_partial_archive_does_not_block_retry(client_factory):
    downloader = FailOnceDownloader("bbbbbbbbbbb")
    client, _, executor = client_factory(downloader)
    _, batch_id = _start_batch(client)
    executor.run_next()

    partial = client.get(f"/batches/{batch_id}/zip")
    assert partial.status_code == 200
    with zipfile.ZipFile(io.BytesIO(partial.content)) as bundle:
        assert bundle.namelist() == [
            "Test playlist/01 - First song [aaaaaaaaaaa].mp3",
            "Test playlist/03 - Third song [ccccccccccc].mp3",
        ]

    # Serving a partial archive keeps its files, so the failed item is still
    # retryable in the exact "save what worked, then retry" order.
    downloader.failing = None
    retried = client.post(f"/batches/{batch_id}/retry")
    assert retried.status_code == 200
    executor.run_next()

    done = client.get(f"/batches/{batch_id}")
    assert "3 of 3 saved" in done.text
    complete = client.get(f"/batches/{batch_id}/zip")
    assert complete.status_code == 200
    with zipfile.ZipFile(io.BytesIO(complete.content)) as bundle:
        assert bundle.namelist() == [
            "Test playlist/01 - First song [aaaaaaaaaaa].mp3",
            "Test playlist/02 - Second song [bbbbbbbbbbb].mp3",
            "Test playlist/03 - Third song [ccccccccccc].mp3",
        ]


def test_a_refused_retry_keeps_the_card_intact(client_factory, tmp_path):
    downloader = FailOnceDownloader("bbbbbbbbbbb")
    client, _, executor = client_factory(downloader)
    _, batch_id = _start_batch(client)
    executor.run_next()

    for path in (tmp_path / "jobs" / batch_id).rglob("*.mp3"):
        path.unlink()

    response = client.post(f"/batches/{batch_id}/retry")

    assert response.status_code == 409
    assert "saved files are gone" in response.text
    # The error lives inside the card; the item list and archive link survive.
    assert "First song" in response.text
    assert "Save archive (2 files)" in response.text
    assert "Retry 1 failed item" in response.text


def test_retry_is_refused_when_nothing_failed(client_factory):
    client, _, executor = client_factory()
    _, batch_id = _start_batch(client)
    executor.run_next()

    response = client.post(f"/batches/{batch_id}/retry")

    assert response.status_code == 409
    assert "Every video" in response.text


def test_retry_is_refused_while_the_batch_runs(client_factory):
    client, _, _ = client_factory()
    _, batch_id = _start_batch(client)

    response = client.post(f"/batches/{batch_id}/retry")

    assert response.status_code == 409
    assert "Wait for this playlist" in response.text


def test_retrying_an_unknown_batch_returns_404(client_factory):
    client, _, _ = client_factory()

    assert client.post("/batches/deadbeef/retry").status_code == 404


def test_malformed_video_id_and_unknown_presets_return_400(client_factory):
    client, _, _ = client_factory()

    bad_id = client.post(
        "/jobs",
        data={"video_id": "../evil", "preset": "mp4-720", "max_height": "720"},
    )
    bad_job_preset = client.post(
        "/jobs",
        data={"video_id": VIDEO_ID, "preset": "mp4-2160", "max_height": "2160"},
    )
    bad_batch_preset = client.post(
        "/batches",
        data={
            "playlist_title": "Test playlist",
            "preset": "mp4-2160",
            "items": json.dumps(BATCH_ITEMS),
        },
    )

    assert bad_id.status_code == 400
    assert "not valid" in bad_id.text
    assert bad_job_preset.status_code == 400
    assert bad_batch_preset.status_code == 400


def test_empty_and_truncated_playlist_previews(client_factory):
    empty_dl = FakeDownloader(
        raw_playlist=RawPlaylistPreview(PLAYLIST_ID, "Empty", ())
    )
    empty_client, _, _ = client_factory(empty_dl)
    empty_resp = empty_client.post("/preview", data={"url": PLAYLIST_URL})
    assert empty_resp.status_code == 200
    assert "no videos we can download" in empty_resp.text

    long_items = tuple(
        RawPlaylistItem(f"{idx:011d}", f"Track {idx}", 60) for idx in range(30)
    )
    long_dl = FakeDownloader(
        raw_playlist=RawPlaylistPreview(PLAYLIST_ID, "Long list", long_items)
    )
    long_client, _, _ = client_factory(long_dl)
    long_resp = long_client.post("/preview", data={"url": PLAYLIST_URL})
    assert long_resp.status_code == 200
    assert "first 25 of 30" in " ".join(long_resp.text.split())


def test_unknown_cancel_endpoints_return_404(client_factory):
    client, _, _ = client_factory()

    assert client.post("/jobs/deadbeef/cancel").status_code == 404
    assert client.post("/batches/deadbeef/cancel").status_code == 404


def test_running_and_failed_views_render_metrics_and_errors(client_factory):
    class MidFailDownloader(FakeDownloader):
        def download(self, video_id, preset, destination, on_progress, should_cancel):
            on_progress(Progress(percent=50.0, speed=1_572_864.0, eta=75))
            snap = client.get(f"/jobs/{job_id}").text
            assert "50%" in snap
            assert "1.5 MB/s" in snap
            assert "ETA 1m 15s" in snap
            raise DownloadError("private", "This video is private.")

    client, _, executor = client_factory(MidFailDownloader())
    _, job_id = _start_job(client)
    executor.run_next()

    failed = client.get(f"/jobs/{job_id}")
    assert "This video is private." in failed.text

    class AllFailDownloader(FakeDownloader):
        def download(self, video_id, preset, destination, on_progress, should_cancel):
            raise DownloadError("private", "This video is private.")

    batch_client, _, batch_exec = client_factory(AllFailDownloader())
    _, batch_id = _start_batch(batch_client)
    batch_exec.run_next()

    batch_failed = batch_client.get(f"/batches/{batch_id}")
    assert "Every video in this playlist failed." in batch_failed.text
