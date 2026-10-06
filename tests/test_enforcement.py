import asyncio
import json
from types import SimpleNamespace

import pytest
import discord
from fastapi.testclient import TestClient

from mediaguard.api import create_app
from mediaguard.attachments import Status
from mediaguard.config import Config, load
from mediaguard.configuration import save_audio_formats
from mediaguard.detection_notice import blocked_audio_embed
from mediaguard.runtime import Runtime
from mediaguard.discord_service import make_client

from test_inspection import MP3, OPUS, WAV, attachment


@pytest.mark.parametrize("mode", ["warn_only", "auto_delete"])
def test_disabled_detected_format_does_not_enforce_or_notify(tmp_path, mode):
    destination = Channel(40)
    runtime = setup(tmp_path, notifications=True, detection_channel_id=40)
    runtime.database.save_protection(1, True, [], True, 40, (), "allow", mode)
    save_audio_formats(runtime.database, runtime.config, 1, ["mp3"])
    disabled = Message(attachment("misleading.mp3", OPUS), detection_channel=destination)
    result, = handle(runtime, disabled)
    assert (result.status, result.media_type) == (Status.MATCH, "opus")
    assert disabled.deletes == 0
    assert destination.sent == []
    enabled = Message(attachment("misleading.ogg", MP3), detection_channel=destination, message_id=31)
    result, = handle(runtime, enabled)
    assert (result.status, result.media_type) == (Status.MATCH, "mp3")
    assert enabled.deletes == (1 if mode == "auto_delete" else 0)
    assert len(destination.sent) == 1


def test_disabled_audio_keeps_unresolved_and_phrase_behavior(tmp_path):
    destination = Channel(40)
    runtime = setup(tmp_path, notifications=True, detection_channel_id=40)
    runtime.database.save_protection(1, True, [], True, 40, (), "report")
    save_audio_formats(runtime.database, runtime.config, 1, ["mp3"])
    unresolved = Message(attachment("song.opus", None, size=100), detection_channel=destination)
    assert handle(runtime, unresolved)[0].status is Status.UNAVAILABLE
    assert len(destination.sent) == 1
    runtime.database.create_embed_rule(1, "a" * 32, "Block", "blocked phrase", "blocked phrase", True)
    phrase = Message(attachment("song.opus", OPUS), detection_channel=destination, message_id=32)
    phrase.embeds = [discord.Embed(title="blocked phrase")]
    handle(runtime, phrase)
    assert phrase.deletes == 1
    assert len(destination.sent) == 2
    assert destination.sent[-1]["embed"].title == "Blocked embed phrase"


class Channel:
    def __init__(self, channel_id, *, manage=True, send=True, visible=True, fail_send=False):
        self.id = channel_id
        self.permissions = SimpleNamespace(manage_messages=manage, send_messages=send, view_channel=visible)
        self.sent = []
        self.fail_send = fail_send

    def permissions_for(self, _member):
        return self.permissions

    async def send(self, **kwargs):
        if self.fail_send:
            raise OSError("private send failure")
        self.sent.append(kwargs)


class Message:
    def __init__(self, *items, channel=None, detection_channel=None, forward=False, fail_delete=False,
                 author_id=10, guild=True, message_id=30, content="private body"):
        self.id = message_id
        self.channel = channel or Channel(20)
        self.author = SimpleNamespace(id=author_id)
        self.guild = SimpleNamespace(id=1, me=object(), get_channel=lambda key: detection_channel if detection_channel and key == detection_channel.id else None) if guild else None
        self.attachments = list(items)
        self.reference = SimpleNamespace(type=__import__("discord").MessageReferenceType.forward) if forward else None
        self.message_snapshots = [SimpleNamespace(attachments=list(items), embeds=[])] if forward else []
        if forward:
            self.attachments = []
        self.content = content
        self.fail_delete = fail_delete
        self.deletes = 0
        self.jump_url = f"https://discord.com/channels/1/{self.channel.id}/{message_id}"

    async def delete(self):
        self.deletes += 1
        if self.fail_delete:
            raise OSError("private delete failure")


def setup(tmp_path, *, enabled=True, channels=(), notifications=False, detection_channel_id=None):
    config = Config(protection_enabled=enabled, protected_channel_ids=channels,
                    notifications_enabled=notifications, detection_channel_id=detection_channel_id)
    runtime = Runtime(config, tmp_path)
    runtime.start()

    async def fetch(item):
        if item.content is None:
            raise OSError("private download failure")
        return item.content

    runtime.discord.fetch_prefix = fetch
    return runtime


def handle(runtime, message, bot_id=99):
    return asyncio.run(runtime.discord.handle_message(message, bot_id))


def assert_no_history(runtime):
    with runtime.database.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='enforcement_events'"
        ).fetchone() is None


def test_duplicate_guard_is_bounded_and_expires(tmp_path, monkeypatch):
    app = setup(tmp_path)
    clock = [100.0]
    monkeypatch.setattr("mediaguard.discord_service.time.monotonic", lambda: clock[0])
    for message_id in range(4097):
        assert app.discord._reserve_attempt(message_id)
    assert len(app.discord._attempted_messages) == 4096
    assert not app.discord._reserve_attempt(4096)
    clock[0] += 301
    assert app.discord._reserve_attempt(4096)
    assert len(app.discord._attempted_messages) == 1


@pytest.mark.parametrize("items,expected,deletes", [
    ((attachment(),), [Status.SAFE], 0),
    ((attachment("song.mp3", MP3),), [Status.MATCH], 1),
    ((attachment("one.mp3", MP3), attachment("two.wav", WAV)), [Status.MATCH, Status.MATCH], 1),
    ((attachment(), attachment("song.mp3", MP3)), [Status.SAFE, Status.MATCH], 1),
    ((attachment(), attachment("song.mp3", None, size=100)), [Status.SAFE, Status.UNAVAILABLE], 0),
    ((attachment("song.mp3", MP3), attachment("bad.mp3", None, size=100)), [Status.MATCH, Status.UNAVAILABLE], 1),
])
def test_precedence_and_single_delete(tmp_path, items, expected, deletes):
    runtime = setup(tmp_path)
    message = Message(*items)
    assert [item.status for item in handle(runtime, message)] == expected
    assert message.deletes == deletes
    assert_no_history(runtime)


def test_forward_and_duplicate_within_runtime(tmp_path):
    runtime = setup(tmp_path)
    message = Message(attachment("song.mp3", MP3), forward=True)
    assert handle(runtime, message)[0].source == "forward"
    assert message.deletes == 1
    handle(runtime, message)
    assert message.deletes == 1
    assert_no_history(runtime)


def test_discord_hook_enforces_without_network(tmp_path):
    runtime = setup(tmp_path)
    message = Message(attachment("song.mp3", MP3))

    async def run():
        client = make_client(runtime.discord)
        try:
            await client.on_message(message)
        finally:
            await client.close()

    asyncio.run(run())
    assert message.deletes == 1


def test_forward_notification_and_multiple_matches(tmp_path):
    channel = Channel(40)
    runtime = setup(tmp_path, notifications=True, detection_channel_id=40)
    message = Message(attachment("first.mp3", MP3), attachment("second.wav", WAV),
                      forward=True, detection_channel=channel)
    handle(runtime, message)
    assert message.deletes == 1
    assert len(channel.sent) == 1
    embed = channel.sent[0]["embed"]
    assert embed.fields[4].value == "Forwarded message"
    assert embed.fields[5].value == "Message deleted"
    assert embed.fields[0].value == "<@10>"
    assert embed.fields[6].value.startswith("<t:")
    assert embed.fields[6].value.endswith(":F>")
    assert channel.sent[0]["allowed_mentions"].users is False
    assert "second.wav" not in str(embed.to_dict())


def test_notification_without_filename_avatar_or_emoji(tmp_path):
    channel = Channel(40)
    runtime = setup(tmp_path, notifications=True, detection_channel_id=40)
    message = Message(attachment("song.mp3", MP3), detection_channel=channel)
    message.author.display_name = "Listener 🎵"
    message.author.display_avatar = None
    runtime.discord.fetch_prefix = lambda _: asyncio.sleep(0, result=MP3)
    message.attachments[0].filename = None
    message.attachments[0].content_type = "audio/mpeg"
    message.attachments[0].size = len(MP3)
    handle(runtime, message)
    embed = channel.sent[0]["embed"]
    assert embed.author.name == "Listener"
    assert embed.author.icon_url is None
    assert all(field.name != "File" for field in embed.fields)
    rendered = str(embed.to_dict())
    assert "🎵" not in rendered
    assert "https://cdn.discordapp.com" not in rendered
    assert "private body" not in rendered
    assert not channel.sent[0].get("file")
    audit = b"".join(path.read_bytes() for path in (tmp_path / "runtime").glob("mediaguard.sqlite3*"))
    assert MP3 not in audit
    assert b"cdn.discordapp.com" not in audit
    assert b"base64" not in audit
    assert b"private body" not in audit
    assert b"AppData" not in audit
    assert all(path.name.startswith("mediaguard.sqlite3") for path in (tmp_path / "runtime").iterdir())


def test_embed_bounds_long_names_and_uses_known_avatar():
    from datetime import datetime, timezone
    from mediaguard.attachments import InspectionResult

    message = Message()
    message.author.display_name = "A" * 500 + "🎵"
    message.author.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/avatars/synthetic.png")
    result = InspectionResult(Status.MATCH, "audio_signature", "direct", filename="B" * 500 + "🎵.mp3", media_type="mp3")
    embed = blocked_audio_embed(message, result, datetime(2026, 9, 28, 20, 47, 31, tzinfo=timezone.utc))
    assert len(embed.author.name) <= 200
    assert len(embed.fields[2].value) <= 200
    assert embed.author.icon_url.endswith("synthetic.png")
    assert embed.fields[6].value == "<t:1790628451:F>"
    assert " UTC" not in embed.fields[6].value
    assert "🎵" not in str(embed.to_dict())
    emoji_filename = InspectionResult(Status.MATCH, "audio_signature", "direct", filename="song🎵.mp3", media_type="mp3")
    assert "🎵" not in str(blocked_audio_embed(message, emoji_filename,
                                               datetime(2026, 9, 28, tzinfo=timezone.utc)).to_dict())


def test_disabled_notifications_and_unavailable_never_send(tmp_path):
    channel = Channel(40)
    runtime = setup(tmp_path, detection_channel_id=40)
    handle(runtime, Message(attachment("song.mp3", MP3), detection_channel=channel))
    assert channel.sent == []
    assert_no_history(runtime)
    enabled = setup(tmp_path / "enabled", notifications=True, detection_channel_id=40)
    uncertain = Message(attachment("song.mp3", None, size=100), detection_channel=channel)
    assert handle(enabled, uncertain)[0].status is Status.UNAVAILABLE
    assert uncertain.deletes == 0
    assert channel.sent == []


def test_detection_notification_success_and_failure(tmp_path):
    detection_channel = Channel(40)
    runtime = setup(tmp_path, notifications=True, detection_channel_id=40)
    message = Message(attachment("secret-song.mp3", MP3), detection_channel=detection_channel,
                      author_id=123456789012345678)
    message.author.display_name = "Fixture Listener"
    handle(runtime, message)
    assert_no_history(runtime)
    assert len(detection_channel.sent) == 1
    assert "private body" not in str(detection_channel.sent)
    embed = detection_channel.sent[0]["embed"]
    assert embed.color.value == 0xD94A4A
    assert embed.title == "Audio file blocked"
    assert embed.fields[2].name == "File"
    assert embed.fields[2].value == "secret-song.mp3"
    assert embed.fields[4].value == "Direct attachment"
    assert embed.fields[0].value == "<@123456789012345678>"
    assert "Fixture Listener" not in embed.fields[0].value
    assert embed.fields[1].value == "<#20>"
    assert embed.fields[6].name == "Deleted at"
    assert embed.timestamp.utcoffset().total_seconds() == 0
    assert embed.fields[6].value == f"<t:{int(embed.timestamp.timestamp())}:F>"
    assert " UTC" not in embed.fields[6].value
    allowed = detection_channel.sent[0]["allowed_mentions"]
    assert allowed.users is False
    assert allowed.everyone is False
    assert allowed.roles is False

    detection_channel.fail_send = True
    second = Message(attachment("song.mp3", MP3), detection_channel=detection_channel, message_id=31)
    handle(runtime, second)
    assert second.deletes == 1
    assert "detection_notification_failed" in str(runtime.activity.recent())
    assert_no_history(runtime)


def test_failed_delete_and_missing_permissions(tmp_path):
    detection_channel = Channel(40)
    runtime = setup(tmp_path, notifications=True, detection_channel_id=40)
    failed = Message(attachment("song.mp3", MP3), fail_delete=True, detection_channel=detection_channel)
    handle(runtime, failed)
    assert "delete_failed" in str(runtime.activity.recent())
    assert detection_channel.sent == []
    handle(runtime, failed)
    assert failed.deletes == 1
    denied = Message(attachment("song.mp3", MP3), channel=Channel(20, manage=False), message_id=31)
    handle(runtime, denied)
    assert denied.deletes == 0
    assert "delete_permission_missing" in str(runtime.activity.recent())
    assert_no_history(runtime)


@pytest.mark.parametrize("detection_channel,detection_channel_id", [(None, None), (Channel(40, send=False), 40)])
def test_notification_preflight(tmp_path, detection_channel, detection_channel_id):
    runtime = setup(tmp_path, notifications=True, detection_channel_id=detection_channel_id)
    message = Message(attachment("song.mp3", MP3), detection_channel=detection_channel)
    handle(runtime, message)
    assert message.deletes == 1
    assert "detection_notification_unavailable" in str(runtime.activity.recent())
    assert_no_history(runtime)


def test_filter_disabled_own_dm_and_privacy(tmp_path):
    runtime = setup(tmp_path, channels=(21,))
    outside = Message(attachment("song.mp3", MP3))
    assert handle(runtime, outside) == ()
    own = Message(attachment("song.mp3", MP3), channel=Channel(21), author_id=99)
    dm = Message(attachment("song.mp3", MP3), channel=Channel(21), guild=False)
    assert handle(runtime, own) == ()
    assert handle(runtime, dm) == ()
    assert_no_history(runtime)
    enabled = Message(attachment("private-name.mp3", MP3), channel=Channel(21), content="private body")
    handle(runtime, enabled)
    data = b"".join(path.read_bytes() for path in (tmp_path / "runtime").glob("mediaguard.sqlite3*"))
    assert b"private body" not in data
    assert b"private-name.mp3" not in data
    assert b"cdn.discordapp.com" not in data
    assert MP3 not in data
    disabled = setup(tmp_path / "disabled", enabled=False)
    message = Message(attachment("song.mp3", MP3))
    handle(disabled, message)
    assert message.deletes == 0


def thread(thread_id, parent_id):
    channel = Channel(thread_id)
    channel.parent_id = parent_id
    return channel


def test_thread_under_protected_channel_is_handled(tmp_path):
    runtime = setup(tmp_path, channels=(21,))
    message = Message(attachment("song.mp3", MP3), channel=thread(50, 21))
    assert handle(runtime, message)[0].status is Status.MATCH
    assert message.deletes == 1


def test_thread_under_unprotected_channel_is_ignored(tmp_path):
    runtime = setup(tmp_path, channels=(21,))
    message = Message(attachment("song.mp3", MP3), channel=thread(50, 22))
    assert handle(runtime, message) == ()
    assert message.deletes == 0


def test_forum_post_under_protected_forum_is_handled(tmp_path):
    runtime = setup(tmp_path, channels=(60,))
    message = Message(attachment("song.mp3", MP3), channel=thread(61, 60))
    assert handle(runtime, message)[0].status is Status.MATCH
    assert message.deletes == 1


def test_thread_delete_permission_uses_thread(tmp_path):
    runtime = setup(tmp_path, channels=(21,))
    denied = thread(50, 21)
    denied.permissions.manage_messages = False
    message = Message(attachment("song.mp3", MP3), channel=denied)
    handle(runtime, message)
    assert message.deletes == 0
    assert "delete_permission_missing" in str(runtime.activity.recent())


def exempt_setup(tmp_path):
    runtime = setup(tmp_path)
    runtime.database.save_protection(1, True, [], False, None, [70])
    fetched = []

    async def fetch(item, start=0):
        fetched.append(item)
        return item.content

    runtime.discord.fetch_prefix = fetch
    return runtime, fetched


def with_roles(message, *role_ids):
    message.author.roles = [SimpleNamespace(id=role_id) for role_id in role_ids]
    return message


def test_exempt_author_audio_is_not_fetched_or_deleted(tmp_path):
    runtime, fetched = exempt_setup(tmp_path)
    direct = with_roles(Message(attachment("song.mp3", MP3)), 5, 70)
    forwarded = with_roles(Message(attachment("song.mp3", MP3), forward=True, message_id=31), 70)
    assert handle(runtime, direct) == ()
    assert handle(runtime, forwarded) == ()
    assert direct.deletes == forwarded.deletes == 0
    assert fetched == []


def test_non_exempt_author_audio_is_still_deleted(tmp_path):
    runtime, fetched = exempt_setup(tmp_path)
    member = with_roles(Message(attachment("song.mp3", MP3)), 5)
    webhook = Message(attachment("song.mp3", MP3), message_id=31)
    handle(runtime, member)
    handle(runtime, webhook)
    assert member.deletes == webhook.deletes == 1
    assert len(fetched) == 2


def test_config_and_read_only_api(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"protection": {"enabled": True, "channel_ids": [20], "notifications_enabled": True, "detection_channel_id": 40}}), encoding="utf-8")
    config = load(tmp_path)
    assert load(tmp_path) == config
    runtime = Runtime(config, tmp_path)
    runtime.start()
    with TestClient(create_app(runtime)) as client:
        assert client.get("/api/protection").json()["channel_ids"] == ["20"]
        assert client.get("/api/detections").status_code == 404
    path.write_text(json.dumps({"protection": {"notifications_enabled": "INVALID"}}), encoding="utf-8")
    with pytest.raises(ValueError):
        load(tmp_path)


def test_inspection_never_writes_media_files(tmp_path):
    cases = (
        ("safe", attachment(), False, False),
        ("match", attachment("song.mp3", MP3), False, False),
        ("delete-failed", attachment("song.mp3", MP3), True, False),
        ("notify-failed", attachment("song.mp3", MP3), False, True),
    )
    for name, item, fail_delete, fail_send in cases:
        root = tmp_path / name
        destination = Channel(40, fail_send=fail_send)
        app = setup(root, notifications=True, detection_channel_id=40)
        source = Message(item, detection_channel=destination, fail_delete=fail_delete)
        handle(app, source)
        assert_no_history(app)
        assert all(path.name.startswith("mediaguard.sqlite3") for path in (root / "runtime").iterdir())

    root = tmp_path / "exception"
    app = setup(root)

    async def broken_fetch(_):
        raise RuntimeError("inspection failed")

    app.discord.fetch_prefix = broken_fetch
    with pytest.raises(RuntimeError):
        handle(app, Message(attachment("song.mp3", MP3)))
    assert_no_history(app)
    assert all(path.name.startswith("mediaguard.sqlite3") for path in (root / "runtime").iterdir())


def report_setup(tmp_path, *, notifications=True, action="report"):
    runtime = setup(tmp_path)
    runtime.database.save_protection(1, True, [], notifications, 40, (), action)
    return runtime


def assert_unresolved_notice(sent, message_id, reason_text):
    assert len(sent) == 1
    embed = sent[0]["embed"]
    rendered = str(embed.to_dict()).lower()
    for word in ("blocked", "detected", "matched", "removed"):
        assert word not in rendered
    assert "not deleted" in rendered
    assert "could not conclusively determine" in rendered
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Action"] == "Message not deleted"
    assert reason_text in fields["Reason"]
    assert fields["Message"] == f"[Jump to message](https://discord.com/channels/1/20/{message_id})"
    assert sent[0]["allowed_mentions"].users is False


@pytest.mark.parametrize(("item", "reason_text"), [
    (attachment("song.mp3", None, size=100), "could not be downloaded or the download timed out"),
    (attachment("song.mp3", b"not an mp3", "audio/mpeg"), "format could not be confirmed"),
    (attachment("clip.mp4", b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00", "video/mp4"), "format could not be confirmed"),
    (attachment("song.mp3", b"", size=100), "Only part of the attachment"),
])
def test_report_mode_posts_unresolved_notice_without_deleting(tmp_path, item, reason_text):
    channel = Channel(40)
    runtime = report_setup(tmp_path)
    message = Message(item, detection_channel=channel)
    assert handle(runtime, message)[0].status is Status.UNAVAILABLE
    assert message.deletes == 0
    assert_unresolved_notice(channel.sent, 30, reason_text)
    assert_no_history(runtime)


def test_allow_mode_and_disabled_notifications_do_not_report(tmp_path):
    channel = Channel(40)
    allowed = report_setup(tmp_path / "allow", action="allow")
    silent = report_setup(tmp_path / "silent", notifications=False)
    for runtime in (allowed, silent):
        message = Message(attachment("song.mp3", None, size=100), detection_channel=channel)
        handle(runtime, message)
        assert message.deletes == 0
    assert channel.sent == []


def test_report_mode_does_not_report_safe_messages(tmp_path):
    channel = Channel(40)
    runtime = report_setup(tmp_path)
    handle(runtime, Message(attachment(), detection_channel=channel))
    assert channel.sent == []


def test_unresolved_then_repeated_unresolved_reports_once(tmp_path):
    channel = Channel(40)
    runtime = report_setup(tmp_path)
    message = Message(attachment("song.mp3", None, size=100), detection_channel=channel)
    handle(runtime, message)
    handle(runtime, message)
    asyncio.run(runtime.discord.handle_message(message, 99, embed_only=True))
    assert message.deletes == 0
    assert len(channel.sent) == 1


def test_unresolved_then_later_match_still_deletes_and_notifies(tmp_path):
    channel = Channel(40)
    runtime = report_setup(tmp_path)
    item = attachment("song.mp3", None, size=len(MP3))
    message = Message(item, detection_channel=channel)
    handle(runtime, message)
    assert message.deletes == 0
    assert channel.sent[0]["embed"].title == "Inspection inconclusive"
    item.content = MP3
    assert handle(runtime, message)[0].status is Status.MATCH
    assert message.deletes == 1
    assert len(channel.sent) == 2
    confirmed = channel.sent[1]["embed"]
    assert confirmed.title == "Audio file blocked"
    assert confirmed.fields[5].value == "Message deleted"


def test_mixed_unavailable_and_match_deletes_without_unresolved_notice(tmp_path):
    channel = Channel(40)
    runtime = report_setup(tmp_path)
    message = Message(attachment("bad.mp3", None, size=100), attachment("song.mp3", MP3),
                      detection_channel=channel)
    assert [item.status for item in handle(runtime, message)] == [Status.UNAVAILABLE, Status.MATCH]
    assert message.deletes == 1
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"].title == "Audio file blocked"


def test_unresolved_notice_unavailable_or_failed_records_code(tmp_path):
    runtime = report_setup(tmp_path)
    handle(runtime, Message(attachment("song.mp3", None, size=100), detection_channel=Channel(40, send=False)))
    assert "unresolved_notification_unavailable" in str(runtime.activity.recent())
    failing = Channel(40, fail_send=True)
    handle(runtime, Message(attachment("song.mp3", None, size=100), detection_channel=failing, message_id=31))
    assert "unresolved_notification_failed" in str(runtime.activity.recent())
    assert "private" not in str(runtime.activity.recent())


def test_exempt_forward_without_snapshot_does_not_report_skipped_audio(tmp_path):
    channel = Channel(40)
    runtime = report_setup(tmp_path)
    runtime.database.save_protection(1, True, [], True, 40, (70,), "report")
    fetched = []

    async def fetch(item):
        fetched.append(item)
        return item.content

    runtime.discord.fetch_prefix = fetch
    message = with_roles(Message(attachment("song.mp3", MP3), forward=True, detection_channel=channel), 70)
    message.message_snapshots = []
    assert handle(runtime, message) == ()
    assert fetched == []
    assert message.deletes == 0
    assert channel.sent == []


def test_exempt_forward_without_snapshot_reports_unchecked_phrase(tmp_path):
    channel = Channel(40)
    runtime = report_setup(tmp_path)
    runtime.database.save_protection(1, True, [], True, 40, (70,), "report")
    runtime.database.create_embed_rule(1, "rule", "Blocked", "blocked phrase", "blocked phrase", True)
    fetched = []

    async def fetch(item):
        fetched.append(item)
        return item.content

    runtime.discord.fetch_prefix = fetch
    message = with_roles(Message(attachment("song.mp3", MP3), forward=True, detection_channel=channel), 70)
    message.message_snapshots = []
    message.embeds = []
    result, = handle(runtime, message)
    assert (result.status, result.reason) == (Status.UNAVAILABLE, "forward_snapshot_unavailable")
    assert fetched == []
    assert message.deletes == 0
    assert_unresolved_notice(channel.sent, message.id, "forwarded message content was not available")


def mode_setup(tmp_path, mode, *, unresolved_action="allow", exempt_roles=()):
    runtime = setup(tmp_path)
    runtime.database.save_protection(1, True, [], True, 40, exempt_roles, unresolved_action, mode)
    return runtime


@pytest.mark.parametrize("forward", [False, True])
def test_warn_only_and_auto_delete_have_identical_audio_detection(tmp_path, forward):
    results = []
    for mode in ("warn_only", "auto_delete"):
        channel = Channel(40)
        runtime = mode_setup(tmp_path / mode, mode)
        message = Message(attachment("song.mp3", MP3), forward=forward, detection_channel=channel)
        original_attachment = message.message_snapshots[0].attachments[0] if forward else message.attachments[0]
        results.append(handle(runtime, message))
        assert message.deletes == (0 if mode == "warn_only" else 1)
        assert len(channel.sent) == 1
        if mode == "warn_only":
            assert original_attachment.content == MP3
            assert message.content == "private body"
            notice = channel.sent[0]["embed"]
            fields = {field.name: field.value for field in notice.fields}
            assert notice.title == "Audio file detected"
            assert fields["Mode"] == "Warn / Log Only"
            assert fields["Action"] == "No automatic deletion"
            assert fields["Message"] == f"[Jump to message]({message.jump_url})"
            assert "Deleted at" not in fields
            assert "deleted" not in notice.description.lower()
            assert channel.sent[0]["allowed_mentions"].users is False
            assert_no_history(runtime)
            stored = b"".join(path.read_bytes() for path in (tmp_path / mode / "runtime").glob("mediaguard.sqlite3*"))
            assert MP3 not in stored
            assert b"private body" not in stored
            assert b"cdn.discordapp.com" not in stored
            assert all(path.name.startswith("mediaguard.sqlite3") for path in (tmp_path / mode / "runtime").iterdir())
        else:
            assert channel.sent[0]["embed"].title == "Audio file blocked"
    assert results[0] == results[1]
    assert results[0][0].status is Status.MATCH


def test_warn_only_blocked_phrase_and_mixed_results_never_delete(tmp_path):
    channel = Channel(40)
    runtime = mode_setup(tmp_path, "warn_only")
    runtime.database.create_embed_rule(1, "rule", "Blocked", "blocked phrase", "blocked phrase", True)
    message = Message(attachment("bad.mp3", None, size=100), detection_channel=channel)
    message.embeds = [discord.Embed(title="blocked phrase")]
    results = handle(runtime, message)
    assert [result.status for result in results] == [Status.UNAVAILABLE, Status.MATCH]
    assert results[1].reason == "blocked_embed_phrase"
    assert message.deletes == 0
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"].title == "Embed phrase detected"
    assert "No automatic deletion" in str(channel.sent[0]["embed"].to_dict())


def test_warn_only_exempt_audio_still_reports_blocked_phrase(tmp_path):
    channel = Channel(40)
    runtime = mode_setup(tmp_path, "warn_only", exempt_roles=(70,))
    runtime.database.create_embed_rule(1, "rule", "Blocked", "blocked phrase", "blocked phrase", True)
    fetched = []

    async def fetch(item):
        fetched.append(item)
        return item.content

    runtime.discord.fetch_prefix = fetch
    message = with_roles(Message(attachment("song.mp3", MP3), detection_channel=channel), 70)
    message.embeds = [discord.Embed(title="blocked phrase")]
    result, = handle(runtime, message)
    assert result.reason == "blocked_embed_phrase"
    assert fetched == []
    assert message.deletes == 0
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"].title == "Embed phrase detected"


def test_warn_only_does_not_need_delete_permission_and_dedupes(tmp_path):
    channel = Channel(40)
    runtime = mode_setup(tmp_path, "warn_only")
    message = Message(attachment("song.mp3", MP3), channel=Channel(20, manage=False),
                      detection_channel=channel)
    first = handle(runtime, message)
    assert handle(runtime, message) == first
    assert message.deletes == 0
    assert len(channel.sent) == 1
    assert "delete_permission_missing" not in str(runtime.activity.recent())


def test_mode_change_during_fetch_applies_at_enforcement_decision(tmp_path):
    channel = Channel(40)
    runtime = mode_setup(tmp_path, "auto_delete")

    async def fetch(item):
        runtime.database.save_protection(1, True, [], True, 40, (), "allow", "warn_only")
        return item.content

    runtime.discord.fetch_prefix = fetch
    message = Message(attachment("song.mp3", MP3), detection_channel=channel)
    assert handle(runtime, message)[0].status is Status.MATCH
    assert message.deletes == 0
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"].title == "Audio file detected"


def test_auto_delete_failure_retains_existing_no_notice_behavior(tmp_path):
    channel = Channel(40)
    runtime = mode_setup(tmp_path, "auto_delete")
    message = Message(attachment("song.mp3", MP3), fail_delete=True, detection_channel=channel)
    assert handle(runtime, message)[0].status is Status.MATCH
    assert message.deletes == 1
    assert channel.sent == []
    assert "delete_failed" in str(runtime.activity.recent())


@pytest.mark.parametrize("mode", ["warn_only", "auto_delete"])
@pytest.mark.parametrize("action,expected_notices", [("allow", 0), ("report", 1)])
def test_unresolved_action_unchanged_by_moderation_mode(tmp_path, mode, action, expected_notices):
    channel = Channel(40)
    runtime = mode_setup(tmp_path, mode, unresolved_action=action)
    message = Message(attachment("song.mp3", None, size=100), detection_channel=channel)
    assert handle(runtime, message)[0].status is Status.UNAVAILABLE
    assert message.deletes == 0
    assert len(channel.sent) == expected_notices
    if expected_notices:
        assert channel.sent[0]["embed"].title == "Inspection inconclusive"


@pytest.mark.parametrize("mode", ["warn_only", "auto_delete"])
def test_audio_exemption_unchanged_by_moderation_mode(tmp_path, mode):
    channel = Channel(40)
    runtime = mode_setup(tmp_path, mode, exempt_roles=(70,))
    fetched = []

    async def fetch(item):
        fetched.append(item)
        return item.content

    runtime.discord.fetch_prefix = fetch
    message = with_roles(Message(attachment("song.mp3", MP3), forward=True, detection_channel=channel), 70)
    message.message_snapshots = []
    assert handle(runtime, message) == ()
    assert fetched == []
    assert message.deletes == 0
    assert channel.sent == []
