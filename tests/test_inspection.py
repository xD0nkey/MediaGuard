import asyncio
from types import SimpleNamespace

import pytest
from discord import MessageReferenceType

from mediaguard.activity import Activity
from mediaguard.attachments import PREFIX_BYTES, Status, detect_audio, download_prefix
from mediaguard.discord_service import DiscordService, make_client


MP3_FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 413
MP3 = MP3_FRAME * 2
WAV = b"RIFF" + b"\x24\x00\x00\x00" + b"WAVEfmt " + b"\x00" * 24
FLAC = b"fLaC\x80\x00\x00\x22" + b"\x00" * 34
OPUS = b"OggS\x00\x02" + b"\x00" * 20 + b"\x01\x08OpusHead" + b"\x00" * 16
VORBIS = b"OggS\x00\x02" + b"\x00" * 20 + b"\x01\x07\x01vorbis" + b"\x00" * 16
M4A = b"\x00\x00\x00\x14ftypM4A \x00\x00\x00\x00isom"


def attachment(filename="file.txt", content=b"plain text", mime="text/plain", size=None):
    return SimpleNamespace(
        filename=filename,
        content_type=mime,
        size=len(content) if size is None else size,
        url="https://cdn.discordapp.com/attachments/1/2/synthetic",
        content=content,
    )


def message(*attachments, guild=True, author_id=10, forward=False, snapshots=(), content="private message body"):
    return SimpleNamespace(
        guild=object() if guild else None,
        author=SimpleNamespace(id=author_id),
        attachments=list(attachments),
        reference=SimpleNamespace(type=MessageReferenceType.forward) if forward else None,
        message_snapshots=list(snapshots),
        content=content,
    )


def id3_tag(size):
    syncsafe = bytes((size >> shift) & 0x7F for shift in (21, 14, 7, 0))
    return b"ID3\x03\x00\x00" + syncsafe + b"\x00" * size


def service(fail_offset_fetch=False):
    fetched = []

    async def fetch(item, start=0):
        fetched.append(item.url)
        if item.content is None or (start and fail_offset_fetch):
            raise OSError("synthetic download failure")
        return item.content[start:start + PREFIX_BYTES]

    activity = Activity()
    return DiscordService(activity, fetch_prefix=fetch), fetched


def inspect(bot, msg, bot_user_id=99):
    return asyncio.run(bot.inspect_message(msg, bot_user_id))


def test_text_own_message_and_dm_do_no_work():
    bot, fetched = service()
    assert inspect(bot, message(content="https://example.invalid/audio.mp3")) == ()
    assert inspect(bot, message(attachment("song.mp3", MP3), author_id=99)) == ()
    assert inspect(bot, message(attachment("song.mp3", MP3), guild=False)) == ()
    assert fetched == []
    assert bot.activity.recent() == []


@pytest.mark.parametrize(
    ("filename", "content", "media_type"),
    [
        ("song.mp3", MP3, "mp3"),
        ("song.wav", WAV, "wav"),
        ("song.flac", FLAC, "flac"),
        ("song.opus", OPUS, "opus"),
        ("song.ogg", VORBIS, "ogg-vorbis"),
        ("song.m4a", M4A, "m4a"),
    ],
)
def test_supported_audio_signatures(filename, content, media_type):
    bot, fetched = service()
    result, = inspect(bot, message(attachment(filename, content, "application/octet-stream")))
    assert result.status is Status.MATCH
    assert result.media_type == media_type
    assert result.inspection_complete
    assert len(fetched) == 1


def test_id3_mp3_and_renamed_audio():
    with_tag = b"ID3\x03\x00\x00\x00\x00\x00\x00" + MP3
    assert detect_audio(with_tag) == "mp3"
    bot, _ = service()
    result, = inspect(bot, message(attachment("notes.txt", WAV, "text/plain")))
    assert result.status is Status.MATCH
    assert result.extension == ".txt"
    assert result.declared_mime == "text/plain"


def test_small_id3_tag_mp3_needs_one_fetch():
    bot, fetched = service()
    result, = inspect(bot, message(attachment("song.mp3", id3_tag(100) + MP3, "audio/mpeg")))
    assert result.status is Status.MATCH
    assert result.media_type == "mp3"
    assert len(fetched) == 1


def test_large_id3_tag_mp3_is_detected_with_second_fetch():
    bot, fetched = service()
    result, = inspect(bot, message(attachment("song.mp3", id3_tag(50 * 1024) + MP3, "audio/mpeg")))
    assert result.status is Status.MATCH
    assert result.reason == "audio_signature"
    assert result.media_type == "mp3"
    assert len(fetched) == 2


def test_flac_with_prepended_id3_tag_is_detected():
    bot, _ = service()
    small, large = inspect(bot, message(attachment("a.flac", id3_tag(20) + FLAC),
                                        attachment("b.flac", id3_tag(50 * 1024) + FLAC)))
    assert (small.status, small.media_type) == (Status.MATCH, "flac")
    assert (large.status, large.media_type) == (Status.MATCH, "flac")


def test_failed_second_fetch_falls_back_to_id3_match():
    bot, fetched = service(fail_offset_fetch=True)
    result, = inspect(bot, message(attachment("song.bin", id3_tag(50 * 1024) + MP3)))
    assert result.status is Status.MATCH
    assert result.reason == "id3_tag"
    assert result.media_type == "mp3"
    assert len(fetched) == 2


@pytest.mark.parametrize("second_response", [b"", b"\xff\xfb\x90\x00" + b"\x00" * 10])
def test_short_second_fetch_falls_back_to_id3_match(second_response):
    bot, _ = service()
    calls = []

    async def fetch(item, start=0):
        calls.append(start)
        return second_response if start else item.content[:PREFIX_BYTES]

    bot.fetch_prefix = fetch
    result, = inspect(bot, message(attachment("song.mp3", id3_tag(50 * 1024) + MP3)))
    assert (result.status, result.media_type, result.reason) == (Status.MATCH, "mp3", "id3_tag")
    assert calls == [0, 50 * 1024 + 10]


@pytest.mark.parametrize(("audio", "media_type"), [(MP3, "mp3"), (FLAC, "flac")])
def test_sufficient_second_fetch_uses_signature(audio, media_type):
    bot, fetched = service()
    result, = inspect(bot, message(attachment("song.bin", id3_tag(50 * 1024) + audio)))
    assert (result.status, result.media_type, result.reason) == (Status.MATCH, media_type, "audio_signature")
    assert len(fetched) == 2


@pytest.mark.parametrize("second_response", [b"", b"\xff\xfb\x90\x00"])
def test_malformed_id3_never_uses_short_fetch_fallback(second_response):
    bot, _ = service()
    calls = []

    async def fetch(item, start=0):
        calls.append(start)
        return second_response if start else item.content[:PREFIX_BYTES]

    bot.fetch_prefix = fetch
    malformed = b"ID3\x05\x00\x00" + bytes((0, 3, 0, 0)) + b"\x00" * (50 * 1024)
    result, = inspect(bot, message(attachment("song.mp3", malformed)))
    assert (result.status, result.reason) == (Status.UNAVAILABLE, "media_evidence_unresolved")
    assert calls == [0]


def test_large_id3_tag_without_audio_stays_unresolved():
    bot, _ = service()
    result, = inspect(bot, message(attachment("song.mp3", id3_tag(50 * 1024) + b"\x00" * 5000)))
    assert result.status is Status.UNAVAILABLE
    assert result.reason == "media_evidence_unresolved"


def test_ordinary_attachment_is_safe_and_misleading_audio_is_unavailable():
    bot, _ = service()
    safe, unresolved = inspect(bot, message(attachment(), attachment("song.mp3", b"not an mp3", "audio/mpeg")))
    assert safe.status is Status.SAFE
    assert safe.inspection_complete
    assert unresolved.status is Status.UNAVAILABLE
    assert not unresolved.inspection_complete
    assert unresolved.extension == ".mp3"
    assert unresolved.declared_mime == "audio/mpeg"


def test_generic_mp4_brand_and_video_are_not_claimed_as_audio():
    bot, _ = service()
    generic = b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00"
    video_brand = b"\x00\x00\x00\x10ftypavc1\x00\x00\x00\x00"
    container, video, unknown = inspect(bot, message(attachment("clip.mp4", generic, "video/mp4"),
                                                     attachment("clip.mp4", b"unknown"),
                                                     attachment("song.m4a", video_brand, "audio/mp4")))
    assert container.status is Status.UNAVAILABLE
    assert video.status is Status.UNAVAILABLE
    assert unknown.status is Status.UNAVAILABLE


@pytest.mark.parametrize("brand", [b"M4A ", b"M4B ", b"mp42", b"isom"])
@pytest.mark.parametrize(("filename", "mime", "expected"), [
    ("song.m4a", "application/octet-stream", Status.MATCH),
    ("book.m4b", None, Status.MATCH),
    ("song.aac", None, Status.MATCH),
    ("upload.bin", "audio/mp4", Status.MATCH),
    ("clip.mp4", "video/mp4", Status.UNAVAILABLE),
    ("upload.bin", "application/octet-stream", Status.UNAVAILABLE),
])
def test_mp4_audio_brands_require_declared_audio(brand, filename, mime, expected):
    bot, _ = service()
    content = b"\x00\x00\x00\x14ftyp" + brand + b"\x00\x00\x00\x00" + b"mp41"
    result, = inspect(bot, message(attachment(filename, content, mime)))
    assert result.status is expected
    if expected is Status.MATCH:
        assert result.media_type == "m4a"


def test_download_failure_is_not_safe_and_large_files_are_inspected():
    bot, fetched = service()
    failed = attachment("song.mp3", None, "audio/mpeg", size=100)
    large = attachment("large.bin", MP3 * 10, size=200 * 1024 * 1024)
    first, second = inspect(bot, message(failed, large))
    assert (first.status, first.reason) == (Status.UNAVAILABLE, "download_failed")
    assert (second.status, second.media_type) == (Status.MATCH, "mp3")
    assert len(fetched) == 2


@pytest.mark.parametrize("size", [-1, "100", 1.5])
def test_invalid_size_is_unavailable_without_fetch(size):
    bot, fetched = service()
    result, = inspect(bot, message(attachment("song.mp3", MP3, size=size)))
    assert (result.status, result.reason) == (Status.UNAVAILABLE, "size_unavailable")
    assert fetched == []


def test_short_download_is_unavailable_even_for_plain_filename():
    bot, _ = service()
    result, = inspect(bot, message(attachment("note.txt", b"", size=100)))
    assert result.status is Status.UNAVAILABLE
    assert result.reason == "incomplete_download"


def test_forwarded_attachment_uses_same_inspector():
    bot, fetched = service()
    snapshot = SimpleNamespace(attachments=[attachment("renamed.bin", FLAC)], embeds=[])
    result, = inspect(bot, message(forward=True, snapshots=[snapshot]))
    assert result.status is Status.MATCH
    assert result.source == "forward"
    assert result.media_type == "flac"
    assert len(fetched) == 1


def test_forward_without_snapshot_is_unavailable():
    bot, fetched = service()
    result, = inspect(bot, message(forward=True))
    assert result.status is Status.UNAVAILABLE
    assert result.reason == "forward_snapshot_unavailable"
    assert fetched == []


def test_forward_embed_is_not_claimed_safe():
    bot, _ = service()
    snapshot = SimpleNamespace(attachments=[], embeds=[object()])
    result, = inspect(bot, message(forward=True, snapshots=[snapshot]))
    assert result.status is Status.UNAVAILABLE
    assert result.reason == "forward_embeds_not_inspected"


def test_forward_snapshot_without_media_metadata_is_unavailable():
    bot, fetched = service()
    snapshot = SimpleNamespace(attachments=[], embeds=[])
    result, = inspect(bot, message(forward=True, snapshots=[snapshot]))
    assert result.status is Status.UNAVAILABLE
    assert result.reason == "forward_media_metadata_unavailable"
    assert fetched == []


def test_no_body_or_attachment_content_is_logged_or_persisted(tmp_path):
    from mediaguard.config import Config
    from mediaguard.runtime import Runtime

    runtime = Runtime(Config(), tmp_path)
    runtime.start()
    async def fetch(item):
        return item.content
    runtime.discord.fetch_prefix = fetch
    inspect(runtime.discord, message(attachment("sensitive-name.mp3", MP3), content="private phrase"))
    activity = str(runtime.activity.recent())
    assert "sensitive-name" not in activity
    assert "private phrase" not in activity
    assert "private-name" not in activity
    with runtime.database.connect() as connection:
        assert {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {"schema_migrations", "guild_protection", "blocked_embed_phrases",
                                                                                                              "blocked_filename_phrases"}
    runtime.stop()


def test_no_enforcement_or_arbitrary_url_fetch():
    bot, fetched = service()
    msg = message(content="https://example.invalid/file.mp3")
    msg.delete = lambda: pytest.fail("enforcement was invoked")
    msg.edit = lambda: pytest.fail("enforcement was invoked")
    msg.reply = lambda: pytest.fail("moderator alert was invoked")
    assert inspect(bot, msg) == ()
    assert fetched == []


def test_discord_on_message_hook_uses_existing_client_without_network():
    bot, fetched = service()

    async def run():
        client = make_client(bot)
        try:
            await client.on_message(message(attachment("song.wav", WAV)))
        finally:
            await client.close()

    asyncio.run(run())
    assert len(fetched) == 1
    assert bot.activity.recent() == []


def test_unexpected_intake_error_records_only_a_code():
    async def broken_fetch(_):
        raise RuntimeError("private phrase")

    bot = DiscordService(Activity(), fetch_prefix=broken_fetch)

    async def run():
        client = make_client(bot)
        try:
            await client.on_message(message(attachment("private-name.wav", WAV)))
        finally:
            await client.close()

    asyncio.run(run())
    activity = str(bot.activity.recent())
    assert "discord_intake_error" in activity
    assert "private phrase" not in activity
    assert "private-name" not in activity


def test_download_prefix_rejects_non_discord_url():
    item = attachment()
    item.url = "https://example.invalid/private"
    with pytest.raises(OSError):
        asyncio.run(download_prefix(item))


def test_download_prefix_reads_only_bounded_bytes(monkeypatch):
    calls = {}

    class Content:
        remaining = PREFIX_BYTES

        async def read(self, count):
            calls.setdefault("read_counts", []).append(count)
            sent = min(count, 1024, self.remaining)
            self.remaining -= sent
            return b"x" * sent

    class Response:
        status = 200
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    class Session:
        def __init__(self, timeout):
            calls["timeout"] = timeout.total

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        def get(self, url, **kwargs):
            calls.update(url=url, **kwargs)
            return Response()

    monkeypatch.setattr("mediaguard.attachments.aiohttp.ClientSession", Session)
    with pytest.raises(ValueError):
        asyncio.run(download_prefix(attachment(), -1))
    prefix = asyncio.run(download_prefix(attachment()))
    assert len(prefix) == PREFIX_BYTES
    assert calls["read_counts"][0] == PREFIX_BYTES
    assert calls["read_counts"] == [4096, 3072, 2048, 1024]
    assert calls["headers"] == {"Range": f"bytes=0-{PREFIX_BYTES - 1}"}
    assert calls["allow_redirects"] is False
    assert calls["timeout"] == 8


def test_download_prefix_offset_requires_partial_content(monkeypatch):
    calls = {}

    class Content:
        async def read(self, count):
            return b""

    class Response:
        content = Content()

        def __init__(self, status):
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    class Session:
        status = 200

        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        def get(self, url, **kwargs):
            calls.update(kwargs)
            return Response(Session.status)

    monkeypatch.setattr("mediaguard.attachments.aiohttp.ClientSession", Session)
    with pytest.raises(OSError):
        asyncio.run(download_prefix(attachment(), 51210))
    assert calls["headers"] == {"Range": f"bytes=51210-{51210 + PREFIX_BYTES - 1}"}
    Session.status = 206
    assert asyncio.run(download_prefix(attachment(), 51210)) == b""
