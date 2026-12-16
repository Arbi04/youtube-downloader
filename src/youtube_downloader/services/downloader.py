"""yt-dlp adapter.

This is the **only** module allowed to import ``yt_dlp``. Everything else talks
to the :class:`Downloader` protocol, which keeps the test suite offline and
confines engine swaps to this module.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

import yt_dlp

from youtube_downloader.config import Settings


class JobCancelled(Exception):
    """Raised from a progress hook after the user asks to cancel."""


class DownloadError(Exception):
    """A download failure translated into something the user can act on."""

    def __init__(
        self, code: str, message: str, *, transient: bool = False
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.transient = transient


@dataclass(frozen=True)
class Progress:
    percent: float
    speed: float | None
    eta: int | None


@dataclass(frozen=True)
class RawPreview:
    """Preview fields reported by the engine before product rules run."""

    video_id: str
    title: str
    duration_seconds: int | None
    thumbnail_url: str | None
    heights: tuple[int, ...]


@dataclass(frozen=True)
class RawPlaylistItem:
    """One entry of a Playlist, as reported by a flat extraction."""

    video_id: str
    title: str
    duration_seconds: int | None


@dataclass(frozen=True)
class RawPlaylistPreview:
    playlist_id: str
    title: str
    items: tuple[RawPlaylistItem, ...]


class DownloadPreset(Protocol):
    """Structural target satisfied by Preset without importing youtube.py."""

    @property
    def key(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def height(self) -> int | None: ...

    @property
    def bitrate(self) -> int | None: ...

    @property
    def extension(self) -> str: ...


ProgressCallback = Callable[[Progress], None]
CancelCheck = Callable[[], bool]
YdlFactory = Callable[[dict[str, Any]], Any]


# yt-dlp colourises its messages; users should never see the escape codes.
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# (code, message patterns matched against lowercased error text, advice, transient)
_ERROR_RULES: tuple[tuple[str, tuple[str, ...], str, bool], ...] = (
    (
        "bot_check",
        (
            "confirm you're not a bot",
            "confirm you’re not a bot",
            "sign in to confirm",
            "cookies for the authentication",
            "login required",
            "use --cookies",
        ),
        "YouTube wants proof this isn't a bot. Set YTDLP_COOKIES_FILE to a "
        "cookies.txt exported from a signed-in browser and try again.",
        False,
    ),
    (
        "forbidden",
        ("http error 403", "403: forbidden"),
        "YouTube refused to send this video's data (HTTP 403). This is usually a "
        "temporary block or an expired sign-in, not a broken link — try this video "
        "again. If it keeps failing, export cookies.txt from a signed-in browser.",
        True,
    ),
    (
        "rate_limited",
        (
            "http error 429",
            "429: too many requests",
            "too many requests",
            "rate limit",
            "ratelimit",
        ),
        "YouTube is rate-limiting this machine (HTTP 429). Wait a minute before "
        "trying again; a cookies.txt from a signed-in browser also helps.",
        True,
    ),
    (
        "network",
        (
            "http error 500",
            "http error 502",
            "http error 503",
            "http error 504",
            "connection reset",
            "connection aborted",
            "connection refused",
            "connection error",
            "remote end closed",
            "incompleteread",
            "timed out",
            "timeout",
            "temporary failure",
            "name or service not known",
            "getaddrinfo failed",
            "network is unreachable",
            "unable to download webpage",
        ),
        "The connection to YouTube failed. Check your internet connection and "
        "try again — this is usually temporary.",
        True,
    ),
    (
        "age_restricted",
        (
            "age-restricted",
            "age restricted",
            "confirm your age",
            "inappropriate for some users",
        ),
        "This video is age-restricted. A cookies.txt from a signed-in browser is required.",
        False,
    ),
    (
        "private",
        ("private video", "this video is private", "members-only"),
        "This video is private, so it cannot be downloaded.",
        False,
    ),
    (
        "geo_blocked",
        ("available in your country", "geo restrict", "blocked it in your country"),
        "The uploader or YouTube has blocked this video in your region.",
        False,
    ),
    (
        "format_unavailable",
        ("requested format is not available",),
        "No downloadable format matched this video. If YTDLP_COOKIES_FILE is set, "
        "install Node.js — YouTube's newer formats need a JavaScript runtime to unlock.",
        False,
    ),
    (
        "unavailable",
        (
            "video unavailable",
            "video is unavailable",
            "has been removed",
            "does not exist",
            "no longer available",
            "terminated",
            "is not available",
        ),
        "This video is unavailable — it may have been removed or made private.",
        False,
    ),
    (
        "ffmpeg_missing",
        ("ffmpeg not found", "ffprobe not found", "ffmpeg is not installed"),
        "ffmpeg is required to merge video and audio. Install it and make sure it is on PATH.",
        False,
    ),
)


def map_error(exc: Exception) -> DownloadError:
    """Translate an engine failure into a code, user advice, and retryability."""
    if isinstance(exc, DownloadError):
        return exc

    text = _ANSI_ESCAPE.sub("", str(exc)).lower()
    for code, patterns, message, transient in _ERROR_RULES:
        if any(pattern in text for pattern in patterns):
            return DownloadError(code, message, transient=transient)

    detail = _ANSI_ESCAPE.sub("", str(exc)).strip() or type(exc).__name__
    detail = re.sub(r"^ERROR:\s*", "", detail, flags=re.IGNORECASE)
    return DownloadError("unknown", f"Download failed: {detail}", transient=False)


class Downloader(Protocol):
    def preview(self, video_id: str) -> RawPreview: ...

    def playlist_preview(self, playlist_id: str) -> RawPlaylistPreview: ...

    def download(
        self,
        video_id: str,
        preset: DownloadPreset,
        destination: Path,
        on_progress: ProgressCallback,
        should_cancel: CancelCheck,
    ) -> Path: ...


JS_RUNTIME_CANDIDATES = ("deno", "node", "bun", "quickjs")

# A merged download writes one temporary file per stream, named "... f<id>.<ext>".
_MERGED_PART = re.compile(r"\.f[\w-]+\.[A-Za-z0-9]+$")

# Nothing reads as complete until the job itself is done.
_CAP_BEFORE_DONE = 99.0


def _watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _playlist_url(playlist_id: str) -> str:
    return f"https://www.youtube.com/playlist?list={playlist_id}"


def _format_selector(preset: DownloadPreset) -> str:
    """yt-dlp format string for a Preset.

    The Preset is a ceiling, not a promise of an exact height or codec:
    prefer merged video + AAC audio under the ceiling, then any audio, then a
    progressive stream as a last resort. Codec ranking lives in
    :func:`_format_sort`, where height always beats codec.
    """
    if preset.kind == "audio":
        return "bestaudio[ext=m4a]/bestaudio/best"

    height = preset.height
    return (
        f"bestvideo[height<={height}]+bestaudio[ext=m4a]"
        f"/bestvideo[height<={height}]+bestaudio"
        f"/best[height<={height}]"
    )


def _format_sort(preset: DownloadPreset) -> list[str]:
    """yt-dlp ``format_sort`` order for a Preset.

    Height wins over codec at every resolution under the ceiling. Keeping
    ``lang`` ahead of ``height`` preserves the original audio track on
    multi-language videos; ``height`` then beats ``vcodec:h264`` so a 1440p
    request keeps 1440p VP9/AV1 instead of dropping to 1080p H.264, while any
    height that offers H.264 — including non-16:9 heights like 664p or a 720p
    item inside a 1080p Batch — picks H.264 without losing resolution.
    """
    if preset.kind == "audio":
        return []
    return ["lang", "height", "vcodec:h264"]


def _is_merged_part(filename: str | None) -> bool:
    """True when yt-dlp is writing one stream of a two-stream download."""
    return bool(filename and _MERGED_PART.search(Path(filename).name))


def _make_progress_hook(
    on_progress: ProgressCallback,
    should_cancel: CancelCheck,
    streams: int = 1,
) -> Callable[[dict], None]:
    """Progress for one Job, as a single number that never goes backwards."""
    count = max(1, streams)
    index = 0
    shown = 0.0

    def report(percent: float, speed: float | None, eta: int | None) -> None:
        nonlocal shown
        shown = max(shown, min(percent, _CAP_BEFORE_DONE))
        on_progress(Progress(percent=round(shown, 1), speed=speed, eta=eta))

    def hook(status: dict) -> None:
        nonlocal count, index
        if should_cancel():
            raise JobCancelled()

        state = status.get("status")
        if state == "downloading":
            if count > 1 and index == 0 and not _is_merged_part(status.get("filename")):
                # The selector fell back to one progressive stream.
                count = 1
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            downloaded = status.get("downloaded_bytes") or 0
            within = (downloaded / total) if total else 0.0
            report(
                (index + within) / count * 100,
                status.get("speed"),
                status.get("eta"),
            )
        elif state == "finished":
            index += 1
            report(index / count * 100, None, 0)

    return hook


class YtDlpDownloader:
    """The real engine adapter, configured once from :class:`Settings`."""

    def __init__(
        self,
        settings: Settings,
        *,
        ydl_factory: YdlFactory | None = None,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._settings = settings
        self._ydl_factory: YdlFactory = ydl_factory or yt_dlp.YoutubeDL
        self._which = which

    def _detect_js_runtimes(self) -> dict[str, dict]:
        """Pick the first JavaScript runtime on PATH.

        yt-dlp probes only Deno by default, but most machines ship Node. A
        runtime is not optional once cookies are configured: YouTube then serves
        streams behind the n-sig challenge, and without a solver no video
        streams come back.
        """
        for name in JS_RUNTIME_CANDIDATES:
            if self._which(name):
                return {name: {}}
        return {}

    def _base_options(self) -> dict[str, Any]:
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "windowsfilenames": True,
        }
        if self._settings.cookies_file:
            options["cookiefile"] = str(self._settings.cookies_file)

        runtimes = self._detect_js_runtimes()
        if runtimes:
            options["js_runtimes"] = runtimes

        return options

    def preview(self, video_id: str) -> RawPreview:
        options = {**self._base_options(), "skip_download": True}
        try:
            with self._ydl_factory(options) as ydl:
                info = ydl.extract_info(_watch_url(video_id), download=False)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise map_error(exc) from exc

        formats = (info or {}).get("formats") or []
        heights = {
            int(fmt["height"])
            for fmt in formats
            if fmt.get("height") and fmt.get("vcodec") not in (None, "none")
        }
        return RawPreview(
            video_id=video_id,
            title=(info or {}).get("title") or video_id,
            duration_seconds=(info or {}).get("duration"),
            thumbnail_url=(info or {}).get("thumbnail"),
            heights=tuple(sorted(heights)),
        )

    def playlist_preview(self, playlist_id: str) -> RawPlaylistPreview:
        """List a Playlist's items without touching each video's Preview."""
        options = {
            **self._base_options(),
            "skip_download": True,
            "extract_flat": "in_playlist",
            "noplaylist": False,
        }
        try:
            with self._ydl_factory(options) as ydl:
                info = ydl.extract_info(_playlist_url(playlist_id), download=False)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise map_error(exc) from exc

        entries = (info or {}).get("entries") or []
        items = tuple(
            RawPlaylistItem(
                video_id=entry["id"],
                title=entry.get("title") or entry["id"],
                duration_seconds=entry.get("duration"),
            )
            for entry in entries
            if entry and entry.get("id")
        )
        return RawPlaylistPreview(
            playlist_id=playlist_id,
            title=(info or {}).get("title") or "Playlist",
            items=items,
        )

    def _download_options(
        self,
        preset: DownloadPreset,
        destination: Path,
        on_progress: ProgressCallback,
        should_cancel: CancelCheck,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {
            **self._base_options(),
            "format": _format_selector(preset),
            "outtmpl": f"%(title).120B [%(id)s] {preset.key}.%(ext)s",
            "paths": {"home": str(destination)},
            "progress_hooks": [
                _make_progress_hook(
                    on_progress,
                    should_cancel,
                    streams=1 if preset.kind == "audio" else 2,
                )
            ],
            "overwrites": True,
        }
        if preset.kind == "audio":
            options["writethumbnail"] = True
            options["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": str(preset.bitrate),
                },
                {"key": "FFmpegMetadata"},
                {"key": "EmbedThumbnail"},
            ]
        else:
            options["merge_output_format"] = "mp4"

        sort_order = _format_sort(preset)
        if sort_order:
            options["format_sort"] = sort_order
        return options

    def download(
        self,
        video_id: str,
        preset: DownloadPreset,
        destination: Path,
        on_progress: ProgressCallback,
        should_cancel: CancelCheck,
    ) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        options = self._download_options(preset, destination, on_progress, should_cancel)

        try:
            with self._ydl_factory(options) as ydl:
                info = ydl.extract_info(_watch_url(video_id), download=True)
        except JobCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - translated below
            raise map_error(exc) from exc

        return self._resolve_output(destination, preset, info)

    @staticmethod
    def _resolve_output(
        destination: Path, preset: DownloadPreset, info: dict | None
    ) -> Path:
        for entry in (info or {}).get("requested_downloads") or []:
            for key in ("filepath", "_filename"):
                value = entry.get(key)
                if value and Path(value).exists():
                    return Path(value)

        # Postprocessors can rename the file, so fall back to the newest match.
        matches = sorted(
            destination.glob(f"*{preset.key}*.{preset.extension}"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        if not matches:
            raise DownloadError(
                "unknown", "The download finished but no file was produced."
            )
        return matches[0]
