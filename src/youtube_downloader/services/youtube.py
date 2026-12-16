"""YouTube URL validation, Preview shaping, Preset ladder, and intake checks.

Pure domain logic: no network, no ffmpeg, no yt-dlp. Every URL is checked
against the host allowlist before any engine call runs.
"""

from __future__ import annotations

import json
import re
import string
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

if TYPE_CHECKING:
    from youtube_downloader.services.downloader import (
        Downloader,
        RawPlaylistPreview,
        RawPreview,
    )

ALLOWED_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }
)

# Path prefixes that carry the video id in the following segment.
_ID_SEGMENTS = frozenset({"shorts", "embed", "live", "v"})

_VIDEO_ID_LENGTH = 11
_VIDEO_ID_CHARS = frozenset(string.ascii_letters + string.digits + "-_")

# Real ids vary: PL…, UU…, RD…, OLAK5uy_…, and short ones like WL.
_PLAYLIST_ID = re.compile(r"^[A-Za-z0-9_-]{2,100}$")

# A Batch is capped by temp disk and the user's patience, not by YouTube.
MAX_BATCH_ITEMS = 25


class InvalidUrl(ValueError):
    """The input is not a downloadable YouTube video or Playlist URL."""


class UnknownPreset(ValueError):
    """The Preset key does not exist in the ladder."""


class InvalidVideoId(ValueError):
    """The submitted video id is not an 11-character YouTube id."""


class PresetUnavailable(ValueError):
    """The chosen Preset exceeds the source video's tallest stream."""


class InvalidBatchItems(ValueError):
    """The Playlist items form payload is malformed, empty, or invalid."""


@dataclass(frozen=True)
class _VideoTarget:
    video_id: str


@dataclass(frozen=True)
class _PlaylistTarget:
    playlist_id: str


class PresetKind(str, Enum):
    VIDEO = "video"
    AUDIO = "audio"


@dataclass(frozen=True)
class Preset:
    """A static user-facing download target in the Preset ladder."""

    key: str
    label: str
    kind: PresetKind
    height: int | None = None
    bitrate: int | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        if self.kind == PresetKind.VIDEO and not self.height:
            raise ValueError(f"Video preset {self.key!r} needs a height.")
        if self.kind == PresetKind.AUDIO and not self.bitrate:
            raise ValueError(f"Audio preset {self.key!r} needs a bitrate.")

    @property
    def extension(self) -> str:
        return "mp3" if self.kind == PresetKind.AUDIO else "mp4"


PRESETS: tuple[Preset, ...] = (
    Preset("mp4-360", "MP4 360p", PresetKind.VIDEO, height=360),
    Preset("mp4-480", "MP4 480p", PresetKind.VIDEO, height=480),
    Preset("mp4-720", "MP4 720p", PresetKind.VIDEO, height=720),
    Preset("mp4-1080", "MP4 1080p", PresetKind.VIDEO, height=1080),
    Preset(
        "mp4-1440",
        "MP4 1440p",
        PresetKind.VIDEO,
        height=1440,
        note="usually VP9/AV1",
    ),
    Preset("mp3-128", "MP3 128k", PresetKind.AUDIO, bitrate=128),
    Preset("mp3-192", "MP3 192k", PresetKind.AUDIO, bitrate=192),
    Preset("mp3-320", "MP3 320k", PresetKind.AUDIO, bitrate=320),
)

PRESETS_BY_KEY = {preset.key: preset for preset in PRESETS}
MIN_VIDEO_HEIGHT = min(
    preset.height
    for preset in PRESETS
    if preset.kind == PresetKind.VIDEO and preset.height is not None
)


def preset_by_key(key: str) -> Preset:
    try:
        return PRESETS_BY_KEY[key]
    except KeyError:
        raise UnknownPreset(f"Unknown preset: {key!r}") from None


@dataclass(frozen=True)
class PresetAvailability:
    """A Preset paired with its availability and note for a specific Preview."""

    preset: Preset
    available: bool
    note: str | None = None

    @property
    def key(self) -> str:
        return self.preset.key

    @property
    def label(self) -> str:
        return self.preset.label

    @property
    def extension(self) -> str:
        return self.preset.extension


@dataclass(frozen=True)
class Preview:
    """Single-video Preview shaped for the UI."""

    video_id: str
    title: str
    duration_seconds: int | None
    thumbnail_url: str | None
    max_height: int | None
    presets: tuple[PresetAvailability, ...]


@dataclass(frozen=True)
class PlaylistItem:
    """One item in a Playlist Preview."""

    video_id: str
    title: str
    duration_seconds: int | None


@dataclass(frozen=True)
class PlaylistPreview:
    """A Playlist Preview shaped for the UI, with stateless form payload."""

    playlist_id: str
    title: str
    items: tuple[PlaylistItem, ...]
    total: int
    presets: tuple[Preset, ...]
    items_payload: str

    @property
    def truncated(self) -> bool:
        return self.total > len(self.items)


@dataclass(frozen=True)
class JobIntake:
    """Validated inputs to start a single Job."""

    video_id: str
    preset: Preset


@dataclass(frozen=True)
class BatchIntake:
    """Validated inputs to start a Playlist Batch."""

    playlist_title: str
    preset: Preset
    items: tuple[tuple[str, str], ...]


def _is_video_id(value: str) -> bool:
    return len(value) == _VIDEO_ID_LENGTH and set(value) <= _VIDEO_ID_CHARS


def _as_url(text: str) -> str:
    if "://" in text:
        return text
    if ":" in text.split("/")[0]:
        # An opaque scheme such as javascript: or data: — never a real link.
        return text
    return f"https://{text}"


def _video_id_from(parsed, host: str) -> str:
    if host == "youtu.be":
        return parsed.path.lstrip("/").split("/")[0]

    video_id = parse_qs(parsed.query).get("v", [""])[0]
    if video_id:
        return video_id

    segments = [segment for segment in parsed.path.split("/") if segment]
    if len(segments) >= 2 and segments[0] in _ID_SEGMENTS:
        return segments[1]
    return ""


def _parse_target(raw: str) -> _VideoTarget | _PlaylistTarget:
    """Decide what the user pasted: one video, or a Playlist.

    ``watch?v=…&list=…`` stays a single video on purpose — a link copied
    from a video page must never silently turn into a 25-item Batch.
    """
    text = (raw or "").strip()
    if not text:
        raise InvalidUrl("Paste a YouTube link first.")

    parsed = urlparse(_as_url(text))
    if parsed.scheme not in {"http", "https"}:
        raise InvalidUrl("Only http and https links are supported.")

    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise InvalidUrl("That is not a YouTube link.")

    if parsed.path.rstrip("/") == "/playlist":
        playlist_id = parse_qs(parsed.query).get("list", [""])[0]
        if not _PLAYLIST_ID.match(playlist_id):
            raise InvalidUrl("That playlist link is missing a valid list id.")
        return _PlaylistTarget(playlist_id)

    video_id = _video_id_from(parsed, host)
    if not _is_video_id(video_id):
        raise InvalidUrl("That link does not point at a single video.")
    return _VideoTarget(video_id)


def _preset_is_available(preset: Preset, max_height: int | None) -> bool:
    """Whether a Preset can be chosen for a video with the given tallest stream.

    Unknown height leaves every Preset available so the engine can fall back.
    Videos shorter than the lowest video Preset (e.g. 240p) still keep that
    lowest rung available as a ceiling rather than blocking MP4 entirely.
    """
    if preset.kind == PresetKind.AUDIO or max_height is None:
        return True
    height = preset.height or 0
    return max_height >= height or height == MIN_VIDEO_HEIGHT


def _available_presets(max_height: int | None) -> tuple[PresetAvailability, ...]:
    choices: list[PresetAvailability] = []
    for preset in PRESETS:
        available = _preset_is_available(preset, max_height)
        note = preset.note
        if (
            preset.kind == PresetKind.VIDEO
            and max_height is not None
            and max_height < (preset.height or 0)
        ):
            note = f"max {max_height}p"
        choices.append(PresetAvailability(preset=preset, available=available, note=note))
    return tuple(choices)


def _shape_preview(raw: RawPreview) -> Preview:
    heights = [height for height in raw.heights if height]
    max_height = max(heights) if heights else None
    return Preview(
        video_id=raw.video_id,
        title=raw.title,
        duration_seconds=raw.duration_seconds,
        thumbnail_url=raw.thumbnail_url,
        max_height=max_height,
        presets=_available_presets(max_height),
    )


def _shape_playlist_preview(raw: RawPlaylistPreview) -> PlaylistPreview:
    if not raw.items:
        raise InvalidUrl("That playlist has no videos we can download.")
    items = tuple(
        PlaylistItem(
            video_id=item.video_id,
            title=item.title,
            duration_seconds=item.duration_seconds,
        )
        for item in raw.items[:MAX_BATCH_ITEMS]
    )
    payload = json.dumps([[item.video_id, item.title] for item in items])
    return PlaylistPreview(
        playlist_id=raw.playlist_id,
        title=raw.title or "Playlist",
        items=items,
        total=len(raw.items),
        presets=PRESETS,
        items_payload=payload,
    )


def fetch_preview(url: str, downloader: Downloader) -> Preview | PlaylistPreview:
    """Validate a YouTube URL, fetch its Preview via ``downloader``, and shape it."""
    target = _parse_target(url)
    if isinstance(target, _PlaylistTarget):
        return _shape_playlist_preview(downloader.playlist_preview(target.playlist_id))
    return _shape_preview(downloader.preview(target.video_id))


def validate_job(
    video_id: str,
    preset_key: str,
    max_height: str | int | None = None,
) -> JobIntake:
    """Validate single-Job form inputs against Preset and height constraints."""
    chosen = preset_by_key(preset_key)
    if not _is_video_id(video_id):
        raise InvalidVideoId("That video id is not valid.")

    limit: int | None = None
    if isinstance(max_height, int) and not isinstance(max_height, bool):
        limit = max_height
    elif isinstance(max_height, str) and max_height.strip().isdigit():
        limit = int(max_height.strip())

    if not _preset_is_available(chosen, limit):
        raise PresetUnavailable(f"That video tops out at {limit}p.")

    return JobIntake(video_id=video_id, preset=chosen)


def _parse_items(raw: str) -> list[tuple[str, str]]:
    """Decode the serialized Playlist items posted back by the Preview form."""
    payload = json.loads(raw)
    if not isinstance(payload, list):
        raise TypeError("items must be a list")

    pairs: list[tuple[str, str]] = []
    for entry in payload:
        if not isinstance(entry, list) or len(entry) != 2:
            raise TypeError("each item must be a [video_id, title] pair")
        video_id, title = entry
        if not isinstance(video_id, str) or not isinstance(title, str):
            raise TypeError("each item must be a [video_id, title] pair")
        pairs.append((video_id, title))
    return pairs


def validate_batch(
    playlist_title: str,
    preset_key: str,
    items_json: str,
) -> BatchIntake:
    """Validate Batch form inputs, JSON item payload, and video ids."""
    chosen = preset_by_key(preset_key)
    try:
        raw_pairs = _parse_items(items_json)
    except (TypeError, ValueError) as exc:
        raise InvalidBatchItems(
            "This playlist form is out of date. Check the link again to rebuild it."
        ) from exc

    cleaned: list[tuple[str, str]] = []
    for video_id, title in raw_pairs:
        if not _is_video_id(video_id):
            raise InvalidBatchItems("That playlist contains a video we cannot download.")
        cleaned.append((video_id, (title or video_id).strip()[:200] or video_id))

    if not cleaned:
        raise InvalidBatchItems("That playlist has no videos.")

    title = (playlist_title or "").strip() or "Playlist"
    return BatchIntake(
        playlist_title=title,
        preset=chosen,
        items=tuple(cleaned[:MAX_BATCH_ITEMS]),
    )
