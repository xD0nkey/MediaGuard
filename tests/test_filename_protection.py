import asyncio
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest
from fastapi.testclient import TestClient

from mediaguard.api import create_app
from mediaguard.attachments import InspectionResult, Status
from mediaguard.config import Config
from mediaguard.configuration import (ConfigurationError, actionable_match, change_protection,
                                      delete_filename_phrase, filename_phrase_by_text, save_audio_formats,
                                      save_filename_phrase, save_filename_protection, save_phrase,
                                      set_filename_phrase_enabled)
from mediaguard.database import Database
from mediaguard.detection_notice import detection_embed
from mediaguard.embed_phrases import match_filenames, normalize_filename
from mediaguard.filename_sources import filename_candidates
from mediaguard.historical_cleanup import scan_audio

from test_dashboard import GUILDS, payload, save
from test_discord_commands import Interaction, command_app, invoke, settings
from test_enforcement import Channel, Message, assert_no_history, handle, setup
from test_historical_cleanup import Guild, no_progress, operation
from test_historical_cleanup import Channel as HistoryChannel
from test_historical_cleanup import message as history_message
from test_inspection import MP3, attachment

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
FILENAME_TITLE = "Prohibited attachment filename"


def rules(*phrases, mode="whole_word"):
    return [{"rule_id": str(index), "phrase": phrase, "normalized_phrase": normalize_filename(phrase),
             "match_mode": mode} for index, phrase in enumerate(phrases)]


def named(filename, title=None):
    return SimpleNamespace(filename=filename, title=title)


def match(filename, *phrases, title=None, mode="whole_word"):
    message = SimpleNamespace(attachments=[named(filename, title)])
    return match_filenames(filename_candidates(message), rules(*phrases, mode=mode))


@pytest.mark.parametrize("filename", [
    "prohibitedword.png", "PROHIBITEDWORD.jpg", "ProhibitedWord.mp4", "prefix_prohibitedword_suffix.gif",
    "prohibitedword", "prohibitedword.pdf", "SPOILER_prohibitedword.png", "a-prohibitedword-b.zip",
    "ｐｒｏｈｉｂｉｔｅｄｗｏｒｄ.png", "prohibited​word.png", "prohibited­word.png",
    "prohibited⁠word.webm", "my file prohibitedword (1).png",
])
def test_single_word_phrase_matches_filename_variants(filename):
    result = match(filename, "prohibitedword")
    assert result.status is Status.MATCH and result.reason == "blocked_filename"
    assert result.filename_matches == ((filename, "prohibitedword", "whole_word", "Attachment filename"),)


@pytest.mark.parametrize("filename", [
    "blocked phrase.png", "blocked_phrase.png", "blocked-phrase.mp4", "BLOCKED_PHRASE.jpg",
    "blocked__phrase.png", "x.blocked.phrase.txt", "Blocked　Phrase.png",
])
def test_multi_word_phrase_matches_common_separators(filename):
    assert match(filename, "blocked phrase") is not None


@pytest.mark.parametrize("filename", [
    "holiday_photo.png", "prohibitedwords.png", "notprohibitedword.png", "blockedphrase.png",
    "blocked_phrases.png", "concatenate.txt", "category.png", "scatter-plot.png", "", "   ",
])
def test_unrelated_or_concatenated_filenames_do_not_match(filename):
    assert match(filename, "prohibitedword", "blocked phrase", "cat") is None


@pytest.mark.parametrize("filename", [None, 123, b"prohibitedword.png", "x" * 2000 + "prohibitedword"])
def test_missing_or_invalid_filename_metadata_is_safe(filename):
    assert match(filename, "prohibitedword") is None


def test_title_is_inspected_and_duplicate_title_is_deduplicated():
    titled = match("image.png", "prohibitedword", title="prohibitedword")
    assert titled.filename_matches == (("prohibitedword", "prohibitedword", "whole_word", "Attachment title"),)
    both = match("prohibitedword.png", "prohibitedword", title="prohibitedword.png")
    assert both.filename_matches == (("prohibitedword.png", "prohibitedword", "whole_word", "Attachment filename"),)


def test_empty_rules_return_quickly_without_reading_candidates():
    def exploding():
        raise AssertionError("candidates read")
        yield
    assert match_filenames(exploding(), []) is None


def test_matches_are_bounded_and_forward_source_is_reported():
    items = [(f"prohibitedword-{index}.png", "Forwarded attachment filename", True) for index in range(30)]
    result = match_filenames(items, rules("prohibitedword"))
    assert len(result.filename_matches) == 10
    assert result.source == "forwarded_filename"


def test_filename_match_is_actionable_only_while_feature_enabled():
    result = match("prohibitedword.png", "prohibitedword")
    assert actionable_match(result, {"filename_protection_enabled": True, "excluded_audio_formats": ("mp3",)})
    assert not actionable_match(result, {"filename_protection_enabled": False})
    assert not actionable_match(result, {})


def database(tmp_path):
    db = Database(tmp_path / "mediaguard.sqlite3")
    db.migrate()
    return db


def test_legacy_and_new_guilds_default_to_disabled_and_empty(tmp_path):
    db = database(tmp_path)
    assert db.protection_for(1, Config())["filename_protection_enabled"] is False
    db.save_protection(1, True, [11], True, 13, (70,), "report", "warn_only")
    assert db.protection_for(1, Config())["filename_protection_enabled"] is False
    assert db.filename_rules(1) == []


def test_migration_adds_column_to_preexisting_rows(tmp_path):
    db = database(tmp_path)
    with db.connect() as connection:
        connection.execute("DELETE FROM schema_migrations WHERE version IN (12, 13)")
        connection.execute("DROP TABLE blocked_filename_phrases")
        connection.execute("ALTER TABLE guild_protection DROP COLUMN filename_protection_enabled")
    db.save_protection(1, True, [11], True, 13, (70,), "report", "warn_only")
    db.migrate()
    assert db.protection_for(1, Config())["filename_protection_enabled"] is False
    assert db.filename_rules(1) == []


def test_toggle_preserves_unrelated_configuration_and_survives_restart(tmp_path):
    db = database(tmp_path)
    config = Config()
    db.save_protection(1, True, [11], True, 13, (70,), "report", "warn_only")
    save_audio_formats(db, config, 1, ["mp3", "wav"])
    save_phrase(db, 1, "Embed", "blocked phrase", True)
    before = db.protection_for(1, config)
    assert save_filename_protection(db, config, 1, True)["filename_protection_enabled"] is True
    after = Database(db.path).protection_for(1, config)
    assert after == {**before, "filename_protection_enabled": True}
    assert len(db.embed_rules(1)) == 1
    save_filename_protection(db, config, 1, False)
    assert db.protection_for(1, config) == before


def test_protection_save_does_not_reset_filename_protection(tmp_path):
    db = database(tmp_path)
    save_filename_protection(db, Config(), 1, True)
    change_protection(db, Config(), GUILDS[0], moderation_mode="warn_only", notifications_enabled=True,
                      detection_channel_id="13")
    assert db.protection_for(1, Config())["filename_protection_enabled"] is True


def test_filename_phrase_lifecycle_and_restart(tmp_path):
    db = database(tmp_path)
    rule = save_filename_phrase(db, 1, "  prohibitedword  ", True)
    assert rule["phrase"] == "prohibitedword" and rule["enabled"] == 1
    set_filename_phrase_enabled(db, 1, rule["rule_id"], False)
    assert Database(db.path).filename_rules(1)[0]["enabled"] == 0
    assert db.filename_rules(1, enabled_only=True) == []
    set_filename_phrase_enabled(db, 1, rule["rule_id"], True)
    assert filename_phrase_by_text(db, 1, "PROHIBITEDWORD")["rule_id"] == rule["rule_id"]
    delete_filename_phrase(db, 1, rule["rule_id"])
    assert db.filename_rules(1) == []
    with pytest.raises(ConfigurationError):
        delete_filename_phrase(db, 1, rule["rule_id"])


@pytest.mark.parametrize("phrase", ["", "   ", "___", "--", None, 5, "x" * 161])
def test_invalid_filename_phrases_are_rejected(tmp_path, phrase):
    with pytest.raises(ConfigurationError):
        save_filename_phrase(database(tmp_path), 1, phrase, True)


def test_invalid_enabled_flags_are_rejected(tmp_path):
    db = database(tmp_path)
    with pytest.raises(ConfigurationError):
        save_filename_phrase(db, 1, "prohibitedword", "yes")
    with pytest.raises(ConfigurationError):
        save_filename_protection(db, Config(), 1, 1)


def test_duplicate_normalized_phrases_are_rejected_per_guild(tmp_path):
    db = database(tmp_path)
    save_filename_phrase(db, 1, "blocked phrase", True)
    for duplicate in ("Blocked_Phrase", "blocked-phrase", "BLOCKED  PHRASE"):
        with pytest.raises(ConfigurationError, match="already exists"):
            save_filename_phrase(db, 1, duplicate, True)
    save_filename_phrase(db, 2, "blocked phrase", True)


def test_filename_and_embed_phrase_lists_are_independent(tmp_path):
    db = database(tmp_path)
    save_phrase(db, 1, "Embed", "prohibitedword", True)
    assert db.filename_rules(1) == []
    save_filename_phrase(db, 1, "prohibitedword", True)
    delete_filename_phrase(db, 1, db.filename_rules(1)[0]["rule_id"])
    assert len(db.embed_rules(1)) == 1


def test_concurrent_updates_preserve_unrelated_settings(tmp_path):
    db = database(tmp_path)
    config = Config()
    db.save_protection(1, True, [11], True, 13, (70,), "report", "warn_only")
    errors = []

    def toggle():
        try:
            for index in range(20):
                save_filename_protection(db, config, 1, index % 2 == 0)
            save_filename_protection(db, config, 1, True)
        except Exception as error:
            errors.append(error)

    def formats():
        try:
            for index in range(20):
                save_audio_formats(db, config, 1, ["mp3"] if index % 2 else ["wav", "flac"])
            save_audio_formats(db, config, 1, ["wav"])
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=toggle), threading.Thread(target=formats)]
    for item in threads:
        item.start()
    for item in threads:
        item.join()
    assert errors == []
    result = db.protection_for(1, config)
    assert result["filename_protection_enabled"] is True
    assert "wav" not in result["excluded_audio_formats"]
    assert (result["channel_ids"], result["exempt_role_ids"], result["moderation_mode"]) == ((11,), (70,), "warn_only")


def guarded(tmp_path, mode="auto_delete", *, phrases=("prohibitedword",), feature=True, notifications=True,
            exempt=(), channels=(), unresolved="allow", enabled=True):
    runtime = setup(tmp_path, notifications=notifications, detection_channel_id=40 if notifications else None)
    runtime.database.save_protection(1, enabled, list(channels), notifications, 40 if notifications else None,
                                     exempt, unresolved, mode)
    save_filename_protection(runtime.database, runtime.config, 1, feature)
    for phrase in phrases:
        save_filename_phrase(runtime.database, 1, phrase, True)
    fetches = []
    original = runtime.discord.fetch_prefix

    async def counted(item, start=0):
        fetches.append(item.filename)
        return await original(item)

    runtime.discord.fetch_prefix = counted
    return runtime, fetches


@pytest.mark.parametrize("item", [
    attachment("prohibitedword.png", PNG, "image/png"),
    attachment("ProhibitedWord.mp4", b"\x00\x00\x00\x18ftypisom" + b"\x00" * 20, "video/mp4"),
    attachment("prohibitedword.mp3", MP3, "audio/mpeg"),
    attachment("prohibitedword.pdf", b"%PDF-1.7", "application/pdf"),
    attachment("prohibitedword.zip", b"PK\x03\x04", "application/zip"),
    attachment("prohibitedword.xyz", b"\x00\x01", None),
    attachment("prohibitedword", b"plain", None),
    attachment("prohibitedword.png", None, None, size=100),
    attachment("prohibitedword.mp4", None, "video/mp4", size=0),
], ids=["image", "video", "audio", "document", "archive", "unknown", "extensionless", "unavailable",
        "no-size"])
def test_every_attachment_type_is_detected_without_downloads(tmp_path, item):
    if item.size == 0:
        item.size = None
    runtime, fetches = guarded(tmp_path)
    destination = Channel(40)
    message = Message(item, detection_channel=destination)
    results = handle(runtime, message)
    assert message.deletes == 1
    assert fetches == []
    assert [result.reason for result in results] == ["blocked_filename"]
    assert len(destination.sent) == 1
    sent = destination.sent[0]
    assert sent["embed"].title == FILENAME_TITLE
    assert sent["allowed_mentions"].everyone is False and not sent.get("files")
    assert_no_history(runtime)


def test_multiple_attachments_produce_one_action_and_one_notice(tmp_path):
    runtime, fetches = guarded(tmp_path, phrases=("prohibitedword", "blocked phrase"))
    destination = Channel(40)
    message = Message(attachment("prohibitedword.png", PNG, "image/png"),
                      attachment("holiday.png", PNG, "image/png"),
                      attachment("blocked_phrase.mov", PNG, "video/quicktime"),
                      detection_channel=destination)
    handle(runtime, message)
    handle(runtime, message)
    asyncio.run(runtime.discord.handle_message(message, 99, embed_only=True))
    assert message.deletes == 1 and fetches == [] and len(destination.sent) == 1
    files = next(field.value for field in destination.sent[0]["embed"].fields if field.name == "Files")
    assert "prohibitedword.png — matched: prohibitedword (Contains)" in files
    assert "blocked\\_phrase.mov — matched: blocked phrase (Contains)" in files
    assert "holiday" not in files


def test_forwarded_attachment_filename_is_detected(tmp_path):
    runtime, fetches = guarded(tmp_path)
    destination = Channel(40)
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=destination,
                      forward=True)
    handle(runtime, message)
    assert message.deletes == 1 and fetches == []
    source = next(field.value for field in destination.sent[0]["embed"].fields if field.name == "Source")
    assert source == "Forwarded attachment filename"


def test_missing_forward_metadata_never_invents_a_match(tmp_path):
    runtime, _ = guarded(tmp_path)
    destination = Channel(40)
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=destination,
                      forward=True)
    message.message_snapshots = []
    results = handle(runtime, message)
    assert message.deletes == 0 and destination.sent == []
    assert all(result.reason != "blocked_filename" for result in results)


def test_disabled_feature_does_no_filename_work(tmp_path, monkeypatch):
    runtime, _ = guarded(tmp_path, feature=False)
    monkeypatch.setattr(runtime.database, "filename_rules",
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("queried")))
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=Channel(40))
    handle(runtime, message)
    assert message.deletes == 0


def test_enabled_feature_without_active_phrases_does_nothing(tmp_path):
    runtime, _ = guarded(tmp_path)
    rule = runtime.database.filename_rules(1)[0]
    set_filename_phrase_enabled(runtime.database, 1, rule["rule_id"], False)
    destination = Channel(40)
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=destination)
    handle(runtime, message)
    assert message.deletes == 0 and destination.sent == []


def test_audio_format_exclusion_does_not_suppress_filename_detection(tmp_path):
    runtime, fetches = guarded(tmp_path)
    save_audio_formats(runtime.database, runtime.config, 1, ["wav"])
    message = Message(attachment("prohibitedword.mp3", MP3, "audio/mpeg"), detection_channel=Channel(40))
    handle(runtime, message)
    assert message.deletes == 1 and fetches == []


def test_filename_protection_without_embed_phrases_or_matching_audio(tmp_path):
    runtime, _ = guarded(tmp_path)
    assert runtime.database.embed_rules(1) == []
    message = Message(attachment("prohibitedword.txt", b"plain text", "text/plain"), detection_channel=Channel(40))
    handle(runtime, message)
    assert message.deletes == 1


@pytest.mark.parametrize("channel_id, deletes", [(20, 1), (21, 0)])
def test_protected_channel_scope_is_respected(tmp_path, channel_id, deletes):
    runtime, _ = guarded(tmp_path, channels=(20,))
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), channel=Channel(channel_id),
                      detection_channel=Channel(40))
    handle(runtime, message)
    assert message.deletes == deletes


@pytest.mark.parametrize("parent_id, deletes", [(20, 1), (22, 0)])
def test_thread_scope_follows_parent_channel(tmp_path, parent_id, deletes):
    runtime, _ = guarded(tmp_path, channels=(20,))
    thread = Channel(50)
    thread.parent_id = parent_id
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), channel=thread,
                      detection_channel=Channel(40))
    handle(runtime, message)
    assert message.deletes == deletes


def test_exempt_role_is_respected(tmp_path):
    runtime, _ = guarded(tmp_path, exempt=(70,))
    destination = Channel(40)
    exempt = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=destination)
    exempt.author = SimpleNamespace(id=10, roles=[SimpleNamespace(id=70)])
    handle(runtime, exempt)
    regular = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=destination,
                      message_id=31)
    regular.author = SimpleNamespace(id=11, roles=[SimpleNamespace(id=71)])
    handle(runtime, regular)
    assert (exempt.deletes, regular.deletes, len(destination.sent)) == (0, 1, 1)


def test_global_protection_and_own_messages_are_respected(tmp_path):
    runtime, _ = guarded(tmp_path, enabled=False)
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=Channel(40))
    handle(runtime, message)
    assert message.deletes == 0
    runtime.database.save_protection(1, True, [], True, 40, (), "allow", "auto_delete")
    own = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=Channel(40), author_id=99)
    assert handle(runtime, own) == ()
    assert own.deletes == 0


def test_warn_only_reports_without_deleting(tmp_path):
    runtime, _ = guarded(tmp_path, "warn_only")
    destination = Channel(40)
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=destination)
    handle(runtime, message)
    handle(runtime, message)
    assert message.deletes == 0 and len(destination.sent) == 1
    embed = destination.sent[0]["embed"]
    assert embed.title == FILENAME_TITLE and "retained" in embed.description
    assert any(field.value == "Warn / Log Only" for field in embed.fields)


def test_auto_delete_permission_failure_and_disabled_notifications(tmp_path):
    runtime, _ = guarded(tmp_path, notifications=False)
    blocked = Message(attachment("prohibitedword.png", PNG, "image/png"), channel=Channel(20, manage=False))
    handle(runtime, blocked)
    assert blocked.deletes == 0
    assert any(event["code"] == "delete_permission_missing" for event in runtime.activity.recent())
    quiet = Message(attachment("prohibitedword.png", PNG, "image/png"), message_id=31)
    handle(runtime, quiet)
    assert quiet.deletes == 1


def test_notification_failure_follows_existing_handling(tmp_path):
    runtime, _ = guarded(tmp_path)
    destination = Channel(40, fail_send=True)
    message = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=destination)
    handle(runtime, message)
    assert message.deletes == 1
    assert any(event["code"] == "detection_notification_failed" for event in runtime.activity.recent())


def test_filename_match_is_not_reported_as_inconclusive(tmp_path):
    runtime, fetches = guarded(tmp_path, unresolved="report")
    destination = Channel(40)
    message = Message(attachment("prohibitedword.mp4", None, "video/mp4", size=500), detection_channel=destination)
    handle(runtime, message)
    assert message.deletes == 1 and fetches == []
    assert [sent["embed"].title for sent in destination.sent] == [FILENAME_TITLE]


def test_combined_audio_and_embed_violations_delete_and_notify_once(tmp_path):
    runtime, _ = guarded(tmp_path)
    save_phrase(runtime.database, 1, "Embed", "blocked phrase", True)
    destination = Channel(40)
    message = Message(attachment("prohibitedword.mp3", MP3, "audio/mpeg"),
                      attachment("song.mp3", MP3, "audio/mpeg"), detection_channel=destination)
    message.embeds = [discord.Embed(title="blocked phrase")]
    handle(runtime, message)
    asyncio.run(runtime.discord.handle_message(message, 99, embed_only=True))
    assert message.deletes == 1 and len(destination.sent) == 1


def test_audio_still_enforced_when_filename_does_not_match(tmp_path):
    runtime, fetches = guarded(tmp_path)
    destination = Channel(40)
    message = Message(attachment("song.mp3", MP3, "audio/mpeg"), detection_channel=destination)
    handle(runtime, message)
    assert message.deletes == 1 and fetches == ["song.mp3"]
    assert destination.sent[0]["embed"].title == "Audio file blocked"


def notice(filename, phrase="prohibitedword", mode="auto_delete", matches=None):
    message = SimpleNamespace(author=SimpleNamespace(id=10, display_name="@everyone"), channel=SimpleNamespace(id=20),
                              jump_url="https://discord.com/channels/1/20/30")
    result = InspectionResult(Status.MATCH, "blocked_filename", "filename", filename=filename,
                              filename_matches=matches or ((filename, phrase, "contains", "Attachment filename"),))
    return detection_embed(message, result, datetime.now(timezone.utc), mode)


def test_notification_escapes_mentions_and_markdown():
    embed = notice("@everyone <@&123456789012345678> **bold** prohibitedword.png", "@here *phrase*")
    files = next(field.value for field in embed.fields if field.name == "Files")
    assert "@everyone" not in files.replace("@​everyone", "")
    assert "<@&123456789012345678>" not in files
    assert "\\*\\*bold\\*\\*" in files and "@​here" in files
    assert "cdn.discordapp.com" not in str(embed.to_dict())
    assert embed.author.icon_url is None


def test_notification_respects_embed_limits():
    long_name = "prohibitedword" + "x" * 3000
    single = notice(long_name)
    many = notice("x", matches=tuple((f"{index}-prohibitedword-" + "y" * 200, "prohibitedword", "contains",
                                      "Attachment filename") for index in range(10)))
    for embed in (single, many):
        assert len(embed) <= 6000
        assert all(len(field.value) <= 1024 for field in embed.fields)
    files = next(field.value for field in many.fields if field.name == "Files")
    assert files.endswith("more")


@pytest.fixture
def api(tmp_path):
    from test_dashboard import runtime
    app = runtime(tmp_path)
    return app, TestClient(create_app(app))


def toggle(client, enabled, guild_id="1", **headers):
    return client.post("/api/filename-protection", json={"guild_id": guild_id, "enabled": enabled},
                       headers=headers or {"x-mediaguard-action": "save-filename-protection"})


def add_rule(client, phrase, enabled=True, guild_id="1"):
    return client.post("/api/filename-rules", json={"guild_id": guild_id, "phrase": phrase, "enabled": enabled},
                       headers={"x-mediaguard-action": "save-filename-rule"})


def test_api_filename_protection_and_rule_lifecycle(api):
    app, client = api
    assert client.get("/api/protection?guild_id=1").json()["filename_protection_enabled"] is False
    assert toggle(client, True).json()["filename_protection_enabled"] is True
    created = add_rule(client, "prohibitedword").json()
    assert set(created) == {"rule_id", "guild_id", "phrase", "enabled", "match_mode", "created_at", "updated_at"}
    updated = client.put(f"/api/filename-rules/{created['rule_id']}",
                         json={"guild_id": "1", "phrase": "prohibitedword", "enabled": False},
                         headers={"x-mediaguard-action": "save-filename-rule"})
    assert updated.json()["enabled"] is False
    assert client.get("/api/filename-rules?guild_id=1").json()[0]["enabled"] is False
    deleted = client.delete(f"/api/filename-rules/{created['rule_id']}?guild_id=1",
                            headers={"x-mediaguard-action": "delete-filename-rule"})
    assert deleted.json() == {"deleted": True}
    assert client.get("/api/filename-rules?guild_id=1").json() == []
    assert app.database.embed_rules(1) == []


def test_api_rejects_invalid_filename_requests(api):
    _, client = api
    assert toggle(client, True, **{"x-mediaguard-action": "save-protection"}).status_code == 403
    assert toggle(client, "true").status_code == 422
    assert toggle(client, True, guild_id="999").status_code == 404
    assert client.post("/api/filename-protection", json={"guild_id": "1", "enabled": True, "extra": 1},
                       headers={"x-mediaguard-action": "save-filename-protection"}).status_code == 422
    assert add_rule(client, "   ").status_code == 422
    assert add_rule(client, "prohibitedword", enabled="yes").status_code == 422
    assert add_rule(client, "blocked phrase").status_code == 200
    assert add_rule(client, "Blocked_Phrase").status_code == 422
    assert client.put("/api/filename-rules/nothex", json={"guild_id": "1", "phrase": "x", "enabled": True},
                      headers={"x-mediaguard-action": "save-filename-rule"}).status_code == 422
    assert client.put("/api/filename-rules/" + "a" * 32, json={"guild_id": "1", "phrase": "x", "enabled": True},
                      headers={"x-mediaguard-action": "save-filename-rule"}).status_code == 404
    assert client.delete("/api/filename-rules/" + "a" * 32 + "?guild_id=1").status_code == 403
    assert client.post("/api/filename-rules", content=b"{}",
                       headers={"x-mediaguard-action": "save-filename-rule"}).status_code == 415


def test_existing_protection_api_is_compatible_and_keeps_filename_state(api):
    _, client = api
    toggle(client, True)
    response = save(client, payload(moderation_mode="auto_delete"))
    assert response.status_code == 200
    assert response.json()["filename_protection_enabled"] is True


def test_filename_commands_require_manage_guild_and_server(command_app):
    app, client, guild = command_app
    for group, command, options in (("filename-protection", "enable", {}),
                                    ("blocked-filename", "add", {"phrase": "prohibitedword"})):
        denied = Interaction(guild, permitted=False)
        invoke(client, group, command, denied, **options)
        assert "Manage Server" in denied.response.messages[-1][0]
        direct = Interaction(None)
        invoke(client, group, command, direct, **options)
        assert "only be used in a server" in direct.response.messages[-1][0]
    assert settings(app)["filename_protection_enabled"] is False
    assert app.database.filename_rules(1) == []
    for group in ("filename-protection", "blocked-filename"):
        command_group = client.tree.get_command(group)
        assert command_group.guild_only and command_group.default_permissions.manage_guild


def test_filename_commands_share_state_with_api(command_app):
    app, client, guild = command_app
    http = TestClient(create_app(app))

    def run(group, command, **options):
        interaction = Interaction(guild)
        invoke(client, group, command, interaction, **options)
        return interaction.response.messages[-1][0]

    assert "Disabled" in run("filename-protection", "status")
    assert run("filename-protection", "enable") == "Filename protection enabled."
    assert http.get("/api/protection?guild_id=1").json()["filename_protection_enabled"] is True
    assert "no active filename phrases" in run("filename-protection", "status")
    assert run("blocked-filename", "add", phrase="prohibitedword") == "Filename phrase added with Contains matching."
    assert "already exists" in run("blocked-filename", "add", phrase="PROHIBITEDWORD")
    add_rule(http, "blocked phrase")
    listing = run("blocked-filename", "list")
    assert "prohibitedword (enabled, Contains)" in listing and "blocked phrase (enabled, Contains)" in listing
    assert run("blocked-filename", "disable", phrase="Blocked_Phrase") == "Filename phrase disabled."
    assert http.get("/api/filename-rules?guild_id=1").json()[1]["enabled"] is False
    assert "1 active phrase" in run("filename-protection", "status")
    assert "Filename protection: Enabled (1 active phrase)" in run("protection", "status")
    assert run("blocked-filename", "enable", phrase="blocked phrase") == "Filename phrase enabled."
    assert run("blocked-filename", "remove", phrase="prohibitedword") == "Filename phrase removed."
    assert run("blocked-filename", "remove", phrase="prohibitedword") == "Rule unavailable"
    assert run("filename-protection", "disable") == "Filename protection disabled."
    assert "Filename protection: Disabled" in run("protection", "status")
    assert app.database.embed_rules(1) == []


def test_historical_cleanup_ignores_prohibited_non_audio_filenames(tmp_path):
    async def run():
        channel = HistoryChannel(10)
        guild = Guild([channel])
        files = {1: PNG, 2: MP3}
        image = attachment("prohibitedword.png", PNG, "image/png")
        image.id = 1
        audio = attachment("prohibitedword.mp3", MP3, "audio/mpeg")
        audio.id = 2
        channel.messages = [history_message(guild, channel, 100, image),
                            history_message(guild, channel, 101, audio)]

        async def fetch(item, start=0):
            return files[item.id][start:start + 4096]

        op = operation(guild)
        await scan_audio(op, fetch, no_progress)
        assert op.targets == ((10, 101),)
    asyncio.run(run())
