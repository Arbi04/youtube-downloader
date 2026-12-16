from pathlib import Path

import pytest
import yt_dlp

from youtube_downloader.config import Settings
from youtube_downloader.services.downloader import (
    DownloadError,
    JobCancelled,
    Progress,
    YtDlpDownloader,
    map_error,
)
from youtube_downloader.services.youtube import preset_by_key


def _make_ydl_factory(
    *,
    info: dict | None = None,
    error: Exception | None = None,
    events: list[dict] | None = None,
    captured: dict | None = None,
):
    """Build a fake YoutubeDL factory for testing YtDlpDownloader at its seam."""

    class FakeYdl:
        def __init__(self, options):
            self._options = options
            if captured is not None:
                captured.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def extract_info(self, url, download=False):
            if captured is not None:
                captured["url"] = url
                captured["download"] = download
            if error is not None:
                raise error
            for event in events or ():
                for hook in self._options.get("progress_hooks") or ():
                    hook(event)
            return info

    return FakeYdl


def _run_download(
    tmp_path,
    preset_key="mp4-720",
    *,
    settings: Settings | None = None,
    which=None,
    events: list[dict] | None = None,
    error: Exception | None = None,
    info: dict | None = None,
    create_file: bool = True,
    on_progress=None,
    should_cancel=None,
):
    preset = preset_by_key(preset_key)
    destination = tmp_path / "out"
    destination.mkdir(parents=True, exist_ok=True)
    produced = destination / f"Video [dQw4w9WgXcQ] {preset.key}.{preset.extension}"
    if create_file:
        produced.write_bytes(b"data")

    captured: dict = {}
    resolved_info = (
        info
        if info is not None
        else ({"requested_downloads": [{"filepath": str(produced)}]} if create_file else {})
    )
    downloader = YtDlpDownloader(
        settings or Settings(),
        ydl_factory=_make_ydl_factory(
            info=resolved_info, error=error, events=events, captured=captured
        ),
        which=which or (lambda _name: None),
    )
    result = downloader.download(
        "dQw4w9WgXcQ",
        preset,
        destination,
        on_progress or (lambda _progress: None),
        should_cancel or (lambda: False),
    )
    return result, captured


@pytest.mark.parametrize(
    ("text", "code", "transient"),
    [
        ("ERROR: Sign in to confirm you're not a bot. Use --cookies", "bot_check", False),
        ("ERROR: This video is age-restricted", "age_restricted", False),
        ("ERROR: Private video. Sign in if you've been granted access", "private", False),
        ("ERROR: The uploader has not made this video available in your country", "geo_blocked", False),
        ("ERROR: Video unavailable", "unavailable", False),
        ("ERROR: [youtube] 00000000000: This video is unavailable", "unavailable", False),
        ("ERROR: ffmpeg not found. Please install or provide the path", "ffmpeg_missing", False),
        ("ERROR: Requested format is not available. Use --list-formats", "format_unavailable", False),
        (
            "ERROR: \x1b[0;31mERROR:\x1b[0m unable to download video data: "
            "HTTP Error 403: Forbidden",
            "forbidden",
            True,
        ),
        ("ERROR: HTTP Error 429: Too Many Requests", "rate_limited", True),
        ("ERROR: Unable to download webpage: HTTP Error 503: Service Unavailable", "network", True),
        ("ERROR: [Errno 104] Connection reset by peer", "network", True),
        ("ERROR: The read operation timed out", "network", True),
        ("ERROR: something exploded", "unknown", False),
    ],
)
def test_map_error_translates_engine_failures_and_retryability(text, code, transient):
    error = map_error(RuntimeError(text))

    assert error.code == code
    assert error.transient is transient
    assert error.message


def test_map_error_strips_yt_dlp_colour_codes():
    error = map_error(
        RuntimeError("\x1b[0;31mERROR:\x1b[0m unable to download video data: HTTP Error 403")
    )

    assert "\x1b[" not in error.message
    assert "[0;31m" not in error.message
    assert "403" in error.message
    assert "try this video again" in error.message


def test_map_error_tells_the_user_how_to_fix_a_bot_check():
    error = map_error(RuntimeError("Sign in to confirm you're not a bot"))

    assert "YTDLP_COOKIES_FILE" in error.message


def test_map_error_passes_download_errors_through():
    original = DownloadError("private", "This video is private.")

    assert map_error(original) is original


def test_map_error_survives_an_empty_message():
    error = map_error(RuntimeError(""))

    assert error.code == "unknown"
    assert error.transient is False
    assert "RuntimeError" in error.message


def _stream(format_id, downloaded, total, extension="mp4", speed=1.0):
    """The shape yt-dlp reports while writing one stream of a merged download."""
    return {
        "status": "downloading",
        "downloaded_bytes": downloaded,
        "total_bytes": total,
        "speed": speed,
        "eta": 5,
        "filename": f"C:/tmp/Video [dQw4w9WgXcQ] mp4-720.f{format_id}.{extension}",
    }


def test_audio_download_reports_percentage_speed_and_eta(tmp_path):
    seen: list[Progress] = []
    events = [
        {
            "status": "downloading",
            "total_bytes": 1000,
            "downloaded_bytes": 250,
            "speed": 1_500_000.0,
            "eta": 12,
        }
    ]

    _run_download(tmp_path, "mp3-192", events=events, on_progress=seen.append)

    assert seen == [Progress(percent=25.0, speed=1_500_000.0, eta=12)]


def test_download_handles_unknown_total_and_parks_at_99(tmp_path):
    seen: list[Progress] = []
    events = [
        {"status": "downloading", "downloaded_bytes": 500},
        _stream("140", 1000, 1000, extension="m4a"),
        {"status": "finished"},
    ]

    _run_download(tmp_path, "mp3-192", events=events, on_progress=seen.append)

    assert [progress.percent for progress in seen] == [0.0, 99.0, 99.0]


def test_merged_video_download_gives_each_stream_its_own_slice(tmp_path):
    seen: list[Progress] = []
    events = [
        _stream("137", 500, 1000),
        {"status": "finished"},
        _stream("140", 250, 1000, extension="m4a"),
    ]

    _run_download(tmp_path, "mp4-720", events=events, on_progress=seen.append)

    assert [progress.percent for progress in seen] == [25.0, 50.0, 62.5]


def test_progress_never_goes_backwards_across_streams(tmp_path):
    seen: list[Progress] = []
    events = [
        _stream("137", 0, 1000),
        _stream("137", 500, 1000),
        _stream("137", 1000, 1000),
        {"status": "finished"},
        _stream("140", 0, 1000, extension="m4a"),
        _stream("140", 250, 1000, extension="m4a"),
        _stream("140", 1000, 1000, extension="m4a"),
        {"status": "finished"},
    ]

    _run_download(tmp_path, "mp4-1440", events=events, on_progress=seen.append)

    percents = [progress.percent for progress in seen]
    assert percents == sorted(percents)
    assert percents[0] == 0.0
    assert percents[-1] == 99.0


def test_progressive_fallback_uses_the_whole_bar(tmp_path):
    seen: list[Progress] = []
    events = [
        {
            "status": "downloading",
            "downloaded_bytes": 250,
            "total_bytes": 1000,
            "filename": "C:/tmp/Video [dQw4w9WgXcQ] mp4-720.mp4",
        }
    ]

    _run_download(tmp_path, "mp4-720", events=events, on_progress=seen.append)

    assert seen[0].percent == 25.0


def test_download_raises_job_cancelled_when_cancelled(tmp_path):
    events = [{"status": "downloading", "downloaded_bytes": 1, "total_bytes": 2}]

    with pytest.raises(JobCancelled):
        _run_download(
            tmp_path,
            "mp4-720",
            events=events,
            should_cancel=lambda: True,
        )


def test_download_translates_engine_failures(tmp_path):
    with pytest.raises(DownloadError) as exc:
        _run_download(
            tmp_path,
            "mp4-720",
            error=RuntimeError("ERROR: HTTP Error 403: Forbidden"),
        )

    assert exc.value.code == "forbidden"
    assert exc.value.transient is True


@pytest.mark.parametrize("preset_key", ["mp3-128", "mp3-192", "mp3-320"])
def test_audio_preset_passes_its_bitrate_to_ffmpeg(tmp_path, preset_key):
    preset = preset_by_key(preset_key)
    _, captured = _run_download(tmp_path, preset_key)

    assert captured["postprocessors"][0] == {
        "key": "FFmpegExtractAudio",
        "preferredcodec": "mp3",
        "preferredquality": str(preset.bitrate),
    }


def test_output_template_names_the_preset_and_caps_the_title(tmp_path):
    _, captured = _run_download(tmp_path, "mp4-720")

    assert captured["outtmpl"] == "%(title).120B [%(id)s] mp4-720.%(ext)s"
    assert captured["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert captured["download"] is True


def test_resolve_output_falls_back_to_newest_matching_file_and_errors_when_missing(tmp_path):
    destination = tmp_path / "fallback"
    destination.mkdir()
    produced = destination / "Renamed [dQw4w9WgXcQ] mp3-192.mp3"
    produced.write_bytes(b"audio")
    downloader = YtDlpDownloader(
        Settings(),
        ydl_factory=_make_ydl_factory(info={}),
    )

    resolved = downloader.download(
        "dQw4w9WgXcQ",
        preset_by_key("mp3-192"),
        destination,
        lambda _p: None,
        lambda: False,
    )
    assert resolved == produced

    empty_dest = tmp_path / "empty"
    with pytest.raises(DownloadError, match="no file was produced"):
        downloader.download(
            "dQw4w9WgXcQ",
            preset_by_key("mp3-192"),
            empty_dest,
            lambda _p: None,
            lambda: False,
        )


def _format(format_id, height, vcodec, acodec, ext, tbr):
    return {
        "format_id": format_id,
        "height": height,
        "vcodec": vcodec,
        "acodec": acodec,
        "ext": ext,
        "protocol": "https",
        "tbr": tbr,
    }


def _pick_format(tmp_path, preset_key, formats=None, reverse=False):
    """Capture real YtDlpDownloader options and run yt-dlp's sorter and selector."""
    if formats is None:
        formats = [
            _format("137", 1080, "avc1.640028", "none", "mp4", 819),
            _format("399", 1080, "av01.0.08M.08", "none", "mp4", 561),
            _format("400", 1440, "av01.0.12M.08", "none", "mp4", 1224),
            _format("271", 1440, "vp9", "none", "webm", 2263),
            _format("140", None, "none", "mp4a.40.2", "m4a", 128),
            _format("251", None, "none", "opus", "webm", 148),
        ]
    _, captured = _run_download(tmp_path, preset_key)
    ordered = list(reversed(formats)) if reverse else list(formats)
    options = {"quiet": True}
    if "format_sort" in captured:
        options["format_sort"] = captured["format_sort"]
    ydl = yt_dlp.YoutubeDL(options)
    info = {
        "formats": [dict(item) for item in ordered],
        "has_merged_format": False,
        "incomplete_formats": False,
    }
    ydl.sort_formats(info)
    selector = ydl.build_format_selector(captured["format"])

    return list(selector(info))[0]


@pytest.mark.parametrize("reverse", [False, True])
def test_1080_selector_keeps_h264_at_the_requested_height(tmp_path, reverse):
    picked = _pick_format(tmp_path, "mp4-1080", reverse=reverse)

    assert picked["format_id"] == "137+140"
    assert picked["height"] == 1080


@pytest.mark.parametrize("reverse", [False, True])
def test_1440_selector_keeps_1440_instead_of_dropping_to_1080_h264(tmp_path, reverse):
    """A 1440p request must not settle for a 1080p H.264 stream."""
    picked = _pick_format(tmp_path, "mp4-1440", reverse=reverse)

    assert picked["height"] == 1440
    assert not picked["vcodec"].startswith("avc1")
    assert picked["acodec"] == "mp4a.40.2"


@pytest.mark.parametrize("reverse", [False, True])
def test_non_exact_height_under_ceiling_still_prefers_h264(tmp_path, reverse):
    """Non-16:9 videos (e.g. 664p under mp4-720) still get H.264 without losing height."""
    formats = [
        _format("398", 664, "av01.0.05M.08", "none", "mp4", 400),
        _format("247", 664, "vp9", "none", "webm", 500),
        _format("136", 664, "avc1.4d401f", "none", "mp4", 600),
        _format("140", None, "none", "mp4a.40.2", "m4a", 128),
    ]

    picked = _pick_format(tmp_path, "mp4-720", formats=formats, reverse=reverse)

    assert picked["format_id"] == "136+140"
    assert picked["height"] == 664
    assert picked["vcodec"].startswith("avc1")


def test_audio_selector_picks_best_m4a_under_yt_dlp(tmp_path):
    picked = _pick_format(tmp_path, "mp3-192")

    assert picked["format_id"] == "140"


def test_video_download_passes_format_sort_and_audio_omits_it(tmp_path):
    _, video_options = _run_download(tmp_path / "video", "mp4-720")
    _, audio_options = _run_download(tmp_path / "audio", "mp3-192")

    assert video_options["format_sort"] == ["lang", "height", "vcodec:h264"]
    assert "format_sort" not in audio_options


def test_cookies_are_only_passed_when_configured(tmp_path):
    _, default_options = _run_download(tmp_path / "default")
    assert "cookiefile" not in default_options

    cookies = tmp_path / "cookies.txt"
    _, configured_options = _run_download(
        tmp_path / "cookies", settings=Settings(cookies_file=cookies)
    )
    assert configured_options["cookiefile"] == str(cookies)


def test_js_runtime_detection_prefers_deno_and_falls_back_to_node(tmp_path):
    _, deno_opts = _run_download(
        tmp_path / "deno", which=lambda name: f"/usr/bin/{name}"
    )
    _, node_opts = _run_download(
        tmp_path / "node",
        which=lambda name: "C:/node/node.exe" if name == "node" else None,
    )
    _, none_opts = _run_download(tmp_path / "none", which=lambda _name: None)

    assert deno_opts["js_runtimes"] == {"deno": {}}
    assert node_opts["js_runtimes"] == {"node": {}}
    assert "js_runtimes" not in none_opts


def test_video_preview_filters_non_video_streams_and_translates_errors():
    captured: dict = {}
    downloader = YtDlpDownloader(
        Settings(),
        ydl_factory=_make_ydl_factory(
            info={
                "title": None,
                "duration": 95,
                "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hq.jpg",
                "formats": [
                    {"height": 720, "vcodec": "avc1"},
                    {"height": 360, "vcodec": "avc1"},
                    {"height": 1080, "vcodec": "none"},
                    {"height": 1080, "vcodec": None},
                    {"height": None, "vcodec": "avc1"},
                ],
            },
            captured=captured,
        ),
    )

    raw = downloader.preview("dQw4w9WgXcQ")

    assert captured["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert captured["download"] is False
    assert captured["skip_download"] is True
    assert raw.title == "dQw4w9WgXcQ"
    assert raw.heights == (360, 720)
    assert raw.duration_seconds == 95

    broken = YtDlpDownloader(
        Settings(),
        ydl_factory=_make_ydl_factory(error=RuntimeError("ERROR: Private video")),
    )
    with pytest.raises(DownloadError) as exc:
        broken.preview("dQw4w9WgXcQ")
    assert exc.value.code == "private"


def test_playlist_preview_reads_flat_entries():
    captured: dict = {}
    downloader = YtDlpDownloader(
        Settings(),
        ydl_factory=_make_ydl_factory(
            info={
                "title": "My list",
                "entries": [
                    {"id": "aaaaaaaaaaa", "title": "One", "duration": 61},
                    None,
                    {"id": "bbbbbbbbbbb", "title": None, "duration": None},
                ],
            },
            captured=captured,
        ),
    )

    raw = downloader.playlist_preview("PL1234567890")

    assert captured["url"] == "https://www.youtube.com/playlist?list=PL1234567890"
    assert captured["download"] is False
    assert captured["extract_flat"] == "in_playlist"
    assert captured["noplaylist"] is False
    assert raw.title == "My list"
    assert [item.video_id for item in raw.items] == ["aaaaaaaaaaa", "bbbbbbbbbbb"]
    assert raw.items[0].duration_seconds == 61
    assert raw.items[1].title == "bbbbbbbbbbb"


def test_playlist_preview_translates_engine_failures():
    broken = YtDlpDownloader(
        Settings(),
        ydl_factory=_make_ydl_factory(error=RuntimeError("ERROR: Private playlist")),
    )

    with pytest.raises(DownloadError):
        broken.playlist_preview("PL1234567890")


def test_yt_dlp_is_imported_only_by_the_downloader():
    root = Path(__file__).resolve().parents[1] / "src" / "youtube_downloader"
    offenders = [
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if path.name != "downloader.py"
        and "import yt_dlp" in path.read_text(encoding="utf-8")
    ]

    assert offenders == []
