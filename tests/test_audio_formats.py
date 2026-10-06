import asyncio

import pytest

from mediaguard.attachments import Status, inspect_attachment
from mediaguard.config import Config
from mediaguard.configuration import (AUDIO_FORMATS, ConfigurationError, actionable_match,
                                      enabled_audio_formats, save_audio_formats)
from mediaguard.database import Database
from test_inspection import FLAC, M4A, MP3, OPUS, VORBIS, WAV, attachment


def test_legacy_defaults_guild_scope_restart_and_unrelated_settings(tmp_path):
    path = tmp_path / "settings.sqlite3"
    database = Database(path)
    database.migrate()
    config = Config()
    assert enabled_audio_formats(database.protection_for(1, config)) == tuple(AUDIO_FORMATS)
    database.save_protection(1, True, [20], True, 40, (70,), "report", "warn_only")
    original = database.protection_for(1, config)
    saved = save_audio_formats(database, config, 1, ["mp3", "wav"])
    assert enabled_audio_formats(saved) == ("mp3", "wav")
    assert saved["excluded_audio_formats"] == ("flac", "opus", "ogg-vorbis", "m4a")
    assert {key: value for key, value in saved.items() if key != "excluded_audio_formats"} == {
        key: value for key, value in original.items() if key != "excluded_audio_formats"
    }
    assert enabled_audio_formats(database.protection_for(2, config)) == tuple(AUDIO_FORMATS)
    restarted = Database(path)
    restarted.migrate()
    assert enabled_audio_formats(restarted.protection_for(1, config)) == ("mp3", "wav")
    restarted.save_protection(1, False, [20], True, 40, (70,), "report", "auto_delete")
    assert enabled_audio_formats(restarted.protection_for(1, config)) == ("mp3", "wav")
    assert enabled_audio_formats(save_audio_formats(restarted, config, 1, list(AUDIO_FORMATS))) == tuple(AUDIO_FORMATS)


@pytest.mark.parametrize("invalid", [[], ["not-supported"], ["mp3", "mp3"], ["mp3", 1], "mp3"])
def test_invalid_or_empty_format_selection_is_not_saved(tmp_path, invalid):
    database = Database(tmp_path / "settings.sqlite3")
    database.migrate()
    with pytest.raises(ConfigurationError):
        save_audio_formats(database, Config(), 1, invalid)
    assert enabled_audio_formats(database.protection_for(1, Config())) == tuple(AUDIO_FORMATS)


def test_exclusions_preserve_future_format_default():
    assert enabled_audio_formats({"excluded_audio_formats": ("opus", "retired-format")}) == (
        "mp3", "wav", "flac", "ogg-vorbis", "m4a"
    )


@pytest.mark.parametrize(("name", "content", "detected"), [
    ("song.mp3", MP3, "mp3"), ("song.wav", WAV, "wav"),
    ("song.flac", FLAC, "flac"), ("song.opus", OPUS, "opus"),
    ("song.ogg", VORBIS, "ogg-vorbis"), ("song.m4a", M4A, "m4a"),
    ("misleading.mp3", OPUS, "opus"), ("misleading.ogg", MP3, "mp3"),
])
def test_detected_content_controls_policy_independent_of_filename(name, content, detected):
    async def fetch(item, start=0):
        return item.content[start:start + 4096]

    item = attachment(name, content, "audio/mpeg")
    result = asyncio.run(inspect_attachment(item, fetch))
    assert result.status is Status.MATCH
    assert result.media_type == detected
    assert actionable_match(result, {"excluded_audio_formats": ()})
    assert not actionable_match(result, {"excluded_audio_formats": (detected,)})
    assert result.status is Status.MATCH
