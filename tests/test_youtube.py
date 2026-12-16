import json

import pytest

from fakes import PLAYLIST_ID, FakeDownloader
from youtube_downloader.services.downloader import (
    RawPlaylistItem,
    RawPlaylistPreview,
    RawPreview,
)
from youtube_downloader.services.youtube import (
    MAX_BATCH_ITEMS,
    PRESETS,
    InvalidBatchItems,
    InvalidUrl,
    InvalidVideoId,
    PlaylistPreview,
    Preset,
    PresetKind,
    PresetUnavailable,
    Preview,
    UnknownPreset,
    fetch_preview,
    preset_by_key,
    validate_batch,
    validate_job,
)

VIDEO_ID = "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "raw",
    [
        f"https://www.youtube.com/watch?v={VIDEO_ID}",
        f"http://youtube.com/watch?v={VIDEO_ID}",
        f"https://m.youtube.com/watch?v={VIDEO_ID}",
        f"https://music.youtube.com/watch?v={VIDEO_ID}",
        f"https://youtu.be/{VIDEO_ID}",
        f"youtu.be/{VIDEO_ID}",
        f"www.youtube.com/watch?v={VIDEO_ID}",
        f"https://www.youtube.com/shorts/{VIDEO_ID}",
        f"https://www.youtube.com/embed/{VIDEO_ID}",
        f"https://www.youtube.com/live/{VIDEO_ID}",
        f"https://www.youtube.com/watch?v={VIDEO_ID}&list=PL123&t=42",
        f"  https://youtu.be/{VIDEO_ID}?t=30  ",
    ],
)
def test_fetch_preview_accepts_single_video_links(raw):
    preview = fetch_preview(raw, FakeDownloader())

    assert isinstance(preview, Preview)
    assert preview.video_id == VIDEO_ID


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "    ",
        "not a link",
        "https://vimeo.com/12345",
        "https://example.com/watch?v=dQw4w9WgXcQ",
        f"https://youtube.com.evil.test/watch?v={VIDEO_ID}",
        "javascript:alert(1)",
        "data:text/html,<h1>hi</h1>",
        "file:///etc/passwd",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/@somechannel",
        "https://www.youtube.com/",
        "https://www.youtube.com/playlist",
        "https://www.youtube.com/playlist?list=",
        "https://www.youtube.com/playlist?list=has%20a%20space",
        "https://vimeo.com/playlist?list=PL1234567890",
    ],
)
def test_fetch_preview_rejects_invalid_and_non_youtube_links(raw):
    downloader = FakeDownloader()

    with pytest.raises(InvalidUrl):
        fetch_preview(raw, downloader)

    assert downloader.playlist_calls == []


def test_preset_ladder_pairs_video_heights_with_audio_bitrates():
    assert [preset.key for preset in PRESETS] == [
        "mp4-360",
        "mp4-480",
        "mp4-720",
        "mp4-1080",
        "mp4-1440",
        "mp3-128",
        "mp3-192",
        "mp3-320",
    ]
    assert [
        preset.height for preset in PRESETS if preset.kind == PresetKind.VIDEO
    ] == [360, 480, 720, 1080, 1440]
    assert [
        preset.bitrate for preset in PRESETS if preset.kind == PresetKind.AUDIO
    ] == [128, 192, 320]
    assert all(not hasattr(preset, "available") for preset in PRESETS)
    assert preset_by_key("mp4-360").extension == "mp4"
    assert preset_by_key("mp3-192").extension == "mp3"


def test_video_preset_requires_a_height():
    with pytest.raises(ValueError):
        Preset("bad-video", "Bad video", PresetKind.VIDEO)


def test_audio_preset_requires_a_bitrate():
    with pytest.raises(ValueError):
        Preset("bad-audio", "Bad audio", PresetKind.AUDIO)


def test_unknown_preset_is_rejected():
    with pytest.raises(UnknownPreset):
        preset_by_key("mp4-2160")


def _preview_for_heights(heights: tuple[int, ...]) -> Preview:
    downloader = FakeDownloader(
        RawPreview(
            video_id=VIDEO_ID,
            title="A video",
            duration_seconds=90,
            thumbnail_url="https://i.ytimg.com/vi/x/hq.jpg",
            heights=heights,
        )
    )
    result = fetch_preview(f"https://youtu.be/{VIDEO_ID}", downloader)
    assert isinstance(result, Preview)
    return result


def test_short_video_disables_taller_presets_without_hiding_them():
    preview = _preview_for_heights((360, 480))
    presets = {choice.key: choice for choice in preview.presets}

    assert preview.max_height == 480
    assert presets["mp4-360"].available is True
    assert presets["mp4-480"].available is True
    assert presets["mp4-720"].available is False
    assert presets["mp4-1080"].available is False
    assert presets["mp4-1440"].available is False
    assert presets["mp3-128"].available is True
    assert presets["mp3-192"].available is True
    assert presets["mp3-320"].available is True


def test_sub_360_video_keeps_the_lowest_mp4_preset_available():
    preview = _preview_for_heights((144, 240))
    presets = {choice.key: choice for choice in preview.presets}

    assert preview.max_height == 240
    assert presets["mp4-360"].available is True
    assert presets["mp4-360"].note == "max 240p"
    assert presets["mp4-480"].available is False
    assert presets["mp4-1440"].note == "max 240p"
    assert presets["mp3-128"].available is True
    assert presets["mp3-128"].note is None


def test_1440_preset_carries_its_codec_note_only_when_available():
    at_1440 = {c.key: c for c in _preview_for_heights((1080, 1440)).presets}
    at_720 = {c.key: c for c in _preview_for_heights((720,)).presets}
    unknown = {c.key: c for c in _preview_for_heights(()).presets}

    assert at_1440["mp4-1440"].note == "usually VP9/AV1"
    assert unknown["mp4-1440"].note == "usually VP9/AV1"
    assert at_720["mp4-1440"].note == "max 720p"
    assert all(choice.available for choice in unknown.values())


@pytest.mark.parametrize(
    "raw",
    [
        f"https://www.youtube.com/playlist?list={PLAYLIST_ID}",
        f"http://youtube.com/playlist?list={PLAYLIST_ID}&si=abc123",
        f"https://m.youtube.com/playlist?list={PLAYLIST_ID}",
        "https://music.youtube.com/playlist?list=OLAK5uy_abcdef",
        "www.youtube.com/playlist?list=WL",
    ],
)
def test_fetch_preview_recognises_playlist_links(raw):
    preview = fetch_preview(raw, FakeDownloader())

    assert isinstance(preview, PlaylistPreview)
    assert preview.playlist_id


def _raw_playlist(count: int, title: str = "A list") -> RawPlaylistPreview:
    return RawPlaylistPreview(
        playlist_id=PLAYLIST_ID,
        title=title,
        items=tuple(
            RawPlaylistItem(f"{index:011d}", f"Song {index}", index)
            for index in range(count)
        ),
    )


def test_playlist_preview_truncates_and_prepares_stateless_payload():
    downloader = FakeDownloader(raw_playlist=_raw_playlist(40))

    preview = fetch_preview(
        f"https://www.youtube.com/playlist?list={PLAYLIST_ID}", downloader
    )

    assert isinstance(preview, PlaylistPreview)
    assert len(preview.items) == MAX_BATCH_ITEMS
    assert preview.total == 40
    assert preview.truncated is True
    assert [item.title for item in preview.items[:2]] == ["Song 0", "Song 1"]
    assert json.loads(preview.items_payload)[:2] == [
        ["00000000000", "Song 0"],
        ["00000000001", "Song 1"],
    ]

    intake = validate_batch(preview.title, "mp3-192", preview.items_payload)
    assert len(intake.items) == MAX_BATCH_ITEMS


def test_empty_playlist_is_rejected_and_blank_title_falls_back():
    empty = FakeDownloader(raw_playlist=_raw_playlist(0))
    with pytest.raises(InvalidUrl, match="no videos"):
        fetch_preview(f"https://www.youtube.com/playlist?list={PLAYLIST_ID}", empty)

    untitled = FakeDownloader(raw_playlist=_raw_playlist(1, title=""))
    preview = fetch_preview(
        f"https://www.youtube.com/playlist?list={PLAYLIST_ID}", untitled
    )
    assert isinstance(preview, PlaylistPreview)
    assert preview.title == "Playlist"
    assert preview.truncated is False


def test_validate_job_checks_preset_video_id_and_height_ceiling():
    intake = validate_job(VIDEO_ID, "mp4-360", "240")
    assert intake.video_id == VIDEO_ID
    assert intake.preset.key == "mp4-360"

    assert validate_job(VIDEO_ID, "mp4-1440", "").preset.key == "mp4-1440"
    assert validate_job(VIDEO_ID, "mp3-320", "240").preset.key == "mp3-320"

    with pytest.raises(UnknownPreset):
        validate_job(VIDEO_ID, "mp4-2160", "1080")

    for bad_id in ("short", "../etc/passwd", "dQw4w9WgXcQ ", "invalid!char"):
        with pytest.raises(InvalidVideoId):
            validate_job(bad_id, "mp4-720", "720")

    with pytest.raises(PresetUnavailable, match="tops out at 720p"):
        validate_job(VIDEO_ID, "mp4-1080", "720")


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "{}",
        json.dumps([["only-one"]]),
        json.dumps([[123, "Title"]]),
        json.dumps([["short", "A song"]]),
        "[]",
    ],
)
def test_validate_batch_rejects_malformed_or_invalid_items(payload):
    with pytest.raises(InvalidBatchItems):
        validate_batch("My list", "mp3-192", payload)


def test_validate_batch_rejects_unknown_preset():
    with pytest.raises(UnknownPreset):
        validate_batch("My list", "mp4-2160", json.dumps([[VIDEO_ID, "Song"]]))


def test_validate_batch_strips_titles_caps_count_and_falls_back():
    payload = json.dumps(
        [(f"{index:011d}", f"  {'x' * 250}  ") for index in range(30)]
    )
    intake = validate_batch("   ", "mp3-192", payload)

    assert intake.playlist_title == "Playlist"
    assert len(intake.items) == MAX_BATCH_ITEMS
    assert intake.items[0] == ("00000000000", "x" * 200)

    blank = validate_batch("List", "mp3-192", json.dumps([[VIDEO_ID, "   "]]))
    assert blank.items == ((VIDEO_ID, VIDEO_ID),)
