import asyncio
import threading
from types import SimpleNamespace

import aiohttp
import discord
import pytest
from discord import ComponentType, MessageReferenceType
from fastapi.testclient import TestClient

from mediaguard.api import create_app
from mediaguard.configuration import (ConfigurationError, save_audio_formats, save_filename_phrase,
                                      save_filename_protection, save_phrase, set_filename_phrase_enabled,
                                      set_filename_phrase_match)
from mediaguard.database import Database
from mediaguard.discord_service import make_client
from mediaguard.embed_phrases import match_embeds, match_filenames
from mediaguard.filename_sources import attachment_filename, filename_candidates, references_attachment

from test_discord_commands import Interaction, command_app, invoke
from test_enforcement import Channel, Message, handle
from test_filename_protection import FILENAME_TITLE, PNG, api, database, guarded, named, rules
from test_inspection import MP3, attachment

CDN = "https://cdn.discordapp.com/attachments/123456789012345678/234567890123456789/"
SIGNED = "?ex=65f1a2b3&is=65f05133&hm=0123456789abcdef"


def mode_match(filename, phrase, mode):
    message = SimpleNamespace(attachments=[named(filename)])
    return match_filenames(filename_candidates(message), rules(phrase, mode=mode)) is not None


@pytest.mark.parametrize("filename, contains, whole_word", [
    ("prohibitedword.png", True, True),
    ("PROHIBITEDWORD.png", True, True),
    ("ProhibitedWord.mp4", True, True),
    ("prohibitedwords.png", True, False),
    ("notprohibitedword.png", True, False),
    ("123prohibitedword456.png", True, False),
    ("prefix_prohibitedword.png", True, True),
    ("SPOILER_prohibitedword.jpg", True, True),
    ("prohibitedword", True, True),
    ("ｐｒｏｈｉｂｉｔｅｄｗｏｒｄｓ.png", True, False),
    ("prohibited​words.png", True, False),
    ("holiday.png", False, False),
])
def test_single_word_modes(filename, contains, whole_word):
    assert mode_match(filename, "prohibitedword", "contains") is contains
    assert mode_match(filename, "prohibitedword", "whole_word") is whole_word


@pytest.mark.parametrize("filename, contains, whole_word", [
    ("blocked phrase.png", True, True),
    ("blocked_phrase.png", True, True),
    ("blocked-phrase.mp4", True, True),
    ("BLOCKED_PHRASE.jpg", True, True),
    ("blocked.phrase.png", True, True),
    ("prefixblocked_phrase123.png", True, False),
    ("blockedphrase.png", False, False),
])
def test_multi_word_modes(filename, contains, whole_word):
    assert mode_match(filename, "blocked phrase", "contains") is contains
    assert mode_match(filename, "blocked phrase", "whole_word") is whole_word


def test_contains_drops_word_boundaries_only_for_that_rule():
    assert mode_match("category.png", "cat", "contains")
    assert not mode_match("category.png", "cat", "whole_word")
    mixed = rules("cat", mode="whole_word") + rules("prohibitedword", mode="contains")
    result = match_filenames([("category-notprohibitedword.png", "Attachment filename", False)], mixed)
    assert result.filename_matches[0][1:3] == ("prohibitedword", "contains")


def test_rule_without_mode_keeps_whole_word_semantics():
    rule = rules("prohibitedword")[0]
    del rule["match_mode"]
    assert match_filenames([("prohibitedwords.png", "Attachment filename", False)], [rule]) is None


def test_embed_phrase_matching_is_unchanged_by_contains_rules():
    embed_rules = [{"rule_id": "a" * 32, "name": "Embed", "normalized_phrase": "prohibitedword"}]
    assert match_embeds([discord.Embed(title="prohibitedwords")], [], embed_rules) is None
    assert match_embeds([discord.Embed(title="a prohibitedword b")], [], embed_rules) is not None


def legacy_database(tmp_path):
    db = database(tmp_path)
    with db.connect() as connection:
        connection.execute("DELETE FROM schema_migrations WHERE version=14")
        connection.execute("ALTER TABLE blocked_filename_phrases DROP COLUMN match_mode")
        connection.execute(
            "INSERT INTO blocked_filename_phrases VALUES ('a', '1', 'prohibitedword', 'prohibitedword', 1, 't', 't')")
        connection.execute(
            "INSERT INTO blocked_filename_phrases VALUES ('b', '1', 'blocked phrase', 'blocked phrase', 0, 't', 't')")
    return db


def test_existing_rules_migrate_to_whole_word_and_keep_state(tmp_path):
    db = legacy_database(tmp_path)
    db.save_protection(1, True, [11], True, 13, (70,), "report", "warn_only")
    save_filename_protection(db, SimpleNamespace(protection_enabled=False, protected_channel_ids=(),
                                                 notifications_enabled=False, detection_channel_id=None,
                                                 moderation_mode="auto_delete"), 1, True)
    before = db.protection_for(1, None)
    db.migrate()
    db.migrate()
    migrated = {rule["rule_id"]: rule for rule in db.filename_rules(1)}
    assert {key: (rule["match_mode"], rule["enabled"]) for key, rule in migrated.items()} == {
        "a": ("whole_word", 1), "b": ("whole_word", 0)}
    assert db.protection_for(1, None) == before


def test_repair_adds_missing_column_when_version_is_recorded(tmp_path):
    db = database(tmp_path)
    with db.connect() as connection:
        connection.execute("ALTER TABLE blocked_filename_phrases DROP COLUMN match_mode")
    db.migrate()
    assert save_filename_phrase(db, 1, "prohibitedword", True)["match_mode"] == "contains"


def test_new_rule_defaults_and_explicit_whole_word(tmp_path):
    db = database(tmp_path)
    assert save_filename_phrase(db, 1, "prohibitedword", True)["match_mode"] == "contains"
    assert save_filename_phrase(db, 1, "blocked phrase", True, match_mode="whole_word")["match_mode"] == "whole_word"


def test_mode_change_preserves_identity_state_and_survives_restart(tmp_path):
    db = database(tmp_path)
    rule = save_filename_phrase(db, 1, "Blocked_Phrase", False, match_mode="whole_word")
    changed = set_filename_phrase_match(db, 1, rule["rule_id"], "contains")
    for key in ("rule_id", "guild_id", "phrase", "normalized_phrase", "enabled", "created_at"):
        assert changed[key] == rule[key]
    assert changed["match_mode"] == "contains"
    toggled = set_filename_phrase_enabled(db, 1, rule["rule_id"], True)
    assert (toggled["match_mode"], toggled["enabled"]) == ("contains", 1)
    edited = save_filename_phrase(db, 1, "blocked phrase", True, rule["rule_id"])
    assert edited["match_mode"] == "contains"
    assert Database(db.path).filename_rules(1)[0]["match_mode"] == "contains"


@pytest.mark.parametrize("mode", ["", "Contains", "whole-word", "regex", 1, True, ["contains"]])
def test_unsupported_modes_are_rejected(tmp_path, mode):
    db = database(tmp_path)
    with pytest.raises(ConfigurationError, match="Invalid match mode"):
        save_filename_phrase(db, 1, "prohibitedword", True, match_mode=mode)
    rule = save_filename_phrase(db, 1, "prohibitedword", True)
    with pytest.raises(ConfigurationError, match="Invalid match mode"):
        set_filename_phrase_match(db, 1, rule["rule_id"], mode)
    assert db.filename_rules(1)[0]["match_mode"] == "contains"


def test_normalized_duplicates_are_rejected_across_modes(tmp_path):
    db = database(tmp_path)
    save_filename_phrase(db, 1, "blocked phrase", True, match_mode="whole_word")
    with pytest.raises(ConfigurationError, match="already exists"):
        save_filename_phrase(db, 1, "BLOCKED-PHRASE", True, match_mode="contains")


def test_concurrent_mode_and_setting_changes_preserve_each_other(tmp_path):
    db = database(tmp_path)
    config = SimpleNamespace(protection_enabled=True, protected_channel_ids=(), notifications_enabled=False,
                             detection_channel_id=None, moderation_mode="auto_delete")
    rule = save_filename_phrase(db, 1, "prohibitedword", True)
    save_phrase(db, 1, "Embed", "blocked phrase", True)
    errors = []

    def worker(action):
        try:
            for index in range(15):
                action(index)
        except Exception as error:
            errors.append(error)

    actions = [
        lambda index: set_filename_phrase_match(db, 1, rule["rule_id"], ("contains", "whole_word")[index % 2]),
        lambda index: set_filename_phrase_enabled(db, 1, rule["rule_id"], index % 2 == 0),
        lambda index: save_filename_protection(db, config, 1, True),
        lambda index: save_audio_formats(db, config, 1, ["wav"]),
    ]
    threads = [threading.Thread(target=worker, args=(action,)) for action in actions]
    for item in threads:
        item.start()
    for item in threads:
        item.join()
    assert errors == []
    final = db.filename_rules(1)[0]
    assert (final["rule_id"], final["match_mode"], final["enabled"]) == (rule["rule_id"], "contains", 1)
    settings = db.protection_for(1, config)
    assert settings["filename_protection_enabled"] is True
    assert "wav" not in settings["excluded_audio_formats"]
    assert len(db.embed_rules(1)) == 1


@pytest.mark.parametrize("url, expected", [
    (CDN + "prohibitedword.png" + SIGNED, "prohibitedword.png"),
    (CDN.replace("cdn.discordapp.com", "media.discordapp.net") + "a.png", "a.png"),
    (CDN.replace("cdn.discordapp.com", "cdn.discord.com") + "a.png", "a.png"),
    (CDN.replace("cdn.discordapp.com", "CDN.DISCORDAPP.COM") + "a.png", "a.png"),
    (CDN.replace("cdn.discordapp.com", "cdn.discordapp.com:443") + "a.png", "a.png"),
    (CDN + "my%20prohibitedword.png", "my prohibitedword.png"),
    (CDN + "double%2520encoded.png", "double%20encoded.png"),
    (CDN + "file.png#prohibitedword", "file.png"),
    (CDN + "file.png?name=prohibitedword", "file.png"),
    (CDN.replace("https", "http") + "a.png", None),
    (CDN.replace("cdn.discordapp.com", "cdn.discordapp.com.example.org") + "a.png", None),
    (CDN.replace("cdn.discordapp.com", "evil-cdn.discordapp.com") + "a.png", None),
    (CDN.replace("cdn.discordapp.com", "cdn.discordapp.co") + "a.png", None),
    (CDN.replace("cdn.discordapp.com", "user@cdn.discordapp.com") + "a.png", None),
    (CDN.replace("cdn.discordapp.com", "cdn.discordapp.com@example.org") + "a.png", None),
    (CDN.replace("cdn.discordapp.com", "cdn.discordapp.com:8443") + "a.png", None),
    (CDN.replace("cdn.discordapp.com", "cdn.discordapp.com:notaport") + "a.png", None),
    ("https://cdn.discordapp.com/avatars/1/2/prohibitedword.png", None),
    ("https://cdn.discordapp.com/attachments/1/prohibitedword.png", None),
    ("https://cdn.discordapp.com/attachments/a/2/prohibitedword.png", None),
    ("https://cdn.discordapp.com/attachments/1/2/3/prohibitedword.png", None),
    ("https://cdn.discordapp.com/attachments/1/2/", None),
    ("https://cdn.discordapp.com/attachments/1/2/%FF%FE.png", None),
    ("https://[::1/attachments/1/2/a.png", None),
    ("https://example.org/prohibitedword.png", None),
    (None, None),
    (123, None),
    ("https://cdn.discordapp.com/attachments/1/2/" + "a" * 3000, None),
])
def test_attachment_url_recognition(url, expected):
    assert attachment_filename(url) == expected


def cdn(name):
    return CDN + name + SIGNED


def surface(**fields):
    return SimpleNamespace(**{"attachments": [], "embeds": [], "components": [], "content": "", **fields})


def candidates(**fields):
    return [(text, label) for text, label, _ in filename_candidates(surface(**fields))]


def test_attachment_references_in_content_and_link_labels():
    found = candidates(content=f"see {cdn('prohibitedword.png')} and [prohibitedword.gif]({cdn('x.gif')})")
    assert ("prohibitedword.png", "Discord attachment reference") in found
    assert ("prohibitedword.gif", "Attachment link label") in found
    assert ("x.gif", "Discord attachment reference") in found
    assert all(SIGNED not in text and "cdn.discordapp.com" not in text for text, _ in found)


@pytest.mark.parametrize("content", [
    "This is prohibitedword",
    "prohibitedword.png",
    "https://example.org/prohibitedword.png",
    "[prohibitedword.png](https://example.org/file.png)",
    "[prohibitedword](https://cdn.discordapp.com/avatars/1/2/a.png)",
    "https://cdn.discordapp.com.example.org/attachments/1/2/prohibitedword.png",
    "`/attachments/` prohibitedword",
    "x" * 7000 + cdn("prohibitedword.png"),
])
def test_ordinary_text_and_unrecognized_links_produce_no_candidates(content):
    assert candidates(content=content) == []


def test_file_embeds_are_recognized_and_plain_embeds_are_not():
    plain = discord.Embed(title="prohibitedword.png", description="prohibitedword", url="https://example.org/x")
    plain.set_image(url="https://example.org/prohibitedword.png")
    plain.set_author(name="prohibitedword")
    plain.set_footer(text="prohibitedword")
    plain.add_field(name="prohibitedword", value="prohibitedword.png")
    assert candidates(embeds=[plain]) == []
    linked = discord.Embed(title="prohibitedword report", url=cdn("doc.pdf"))
    image = discord.Embed()
    image.set_image(url=cdn("prohibitedword.png"))
    image.set_thumbnail(url=cdn("thumb.png"))
    video = SimpleNamespace(url=None, title=None, image=None, thumbnail=None,
                            video=SimpleNamespace(url=cdn("clip.mp4"), proxy_url=None))
    found = candidates(embeds=[linked, image, video])
    assert ("doc.pdf", "File embed") in found and ("prohibitedword report", "File embed") in found
    assert ("prohibitedword.png", "File embed") in found and ("thumb.png", "File embed") in found
    assert ("clip.mp4", "File embed") in found


def file_component(name, url):
    return SimpleNamespace(type=ComponentType.file, name=name, media=SimpleNamespace(url=url))


def test_file_components_including_containers():
    gallery = SimpleNamespace(type=ComponentType.media_gallery,
                              items=[SimpleNamespace(media=SimpleNamespace(url=cdn("gallery.png"))),
                                     SimpleNamespace(media=SimpleNamespace(url="https://example.org/x.png"))])
    container = SimpleNamespace(type=ComponentType.container,
                                children=[file_component("nested.zip", "attachment://nested.zip")])
    text = SimpleNamespace(type=ComponentType.text_display, content="prohibitedword.png")
    found = candidates(components=[file_component("prohibitedword.txt", cdn("upload.txt")), gallery, container, text])
    assert found == [("prohibitedword.txt", "File component"), ("upload.txt", "File component"),
                     ("gallery.png", "File component"), ("nested.zip", "File component")]


def forwarded(*snapshots, attachments=()):
    return SimpleNamespace(attachments=list(attachments), embeds=[], components=[], content="",
                           reference=SimpleNamespace(type=MessageReferenceType.forward),
                           message_snapshots=list(snapshots))


def test_forwarded_surfaces_use_forwarded_labels_and_ignore_plain_text():
    image = discord.Embed()
    image.set_image(url=cdn("embedded.png"))
    snapshot = surface(attachments=[named("attached.png")], embeds=[image],
                       content=f"prohibitedword sentence {cdn('linked.png')}")
    found = [(text, label, flag) for text, label, flag in filename_candidates(forwarded(snapshot))]
    assert found == [("attached.png", "Forwarded attachment filename", True),
                     ("embedded.png", "Forwarded file embed", True),
                     ("linked.png", "Forwarded Discord attachment reference", True)]
    assert filename_candidates(forwarded()) == []
    reply = forwarded(snapshot)
    reply.reference = SimpleNamespace(type=MessageReferenceType.reply)
    assert filename_candidates(reply) == []


def test_candidates_are_bounded_and_survive_malformed_input():
    files = [named(f"f{index}.png", f"t{index}") for index in range(40)]
    assert len(filename_candidates(surface(attachments=files, content=cdn("extra.png")))) == 50
    many = " ".join(cdn(f"f{index}.png") for index in range(40))
    assert len(filename_candidates(surface(content=many))) == 40
    broken = SimpleNamespace(attachments=None, embeds=[object()], components=[object(), None], content=b"x",
                             reference=SimpleNamespace(type=MessageReferenceType.forward),
                             message_snapshots=[object(), None])
    assert filename_candidates(broken) == []
    assert references_attachment(None) is False


def test_equivalent_representations_are_deduplicated():
    image = discord.Embed()
    image.set_image(url=cdn("prohibitedword.png"))
    message = surface(attachments=[named("prohibitedword.png", "prohibitedword.png")], embeds=[image],
                      content=cdn("PROHIBITEDWORD.png"))
    result = match_filenames(filename_candidates(message), rules("prohibitedword", mode="contains"))
    assert result.filename_matches == (("prohibitedword.png", "prohibitedword", "contains", "Attachment filename"),)


def reference_message(content="", embeds=(), message_id=30, destination=None, **kwargs):
    message = Message(detection_channel=destination or Channel(40), message_id=message_id, content=content, **kwargs)
    message.embeds = list(embeds)
    return message


def test_pipeline_detects_unavailable_reference_without_network(tmp_path, monkeypatch):
    def no_session(*args, **kwargs):
        raise AssertionError("network session opened")
    monkeypatch.setattr(aiohttp, "ClientSession", no_session)
    runtime, fetches = guarded(tmp_path)
    destination = Channel(40)
    message = reference_message(f"look {cdn('123prohibitedword456.png')}", destination=destination)
    handle(runtime, message)
    assert message.deletes == 1 and fetches == []
    embed = destination.sent[0]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert embed.title == FILENAME_TITLE
    assert "123prohibitedword456.png — matched: prohibitedword (Contains)" in fields["Files"]
    assert fields["Source"] == "Discord attachment reference"
    assert "cdn.discordapp.com" not in str(embed.to_dict()) and "hm=" not in str(embed.to_dict())


@pytest.mark.parametrize("content", [
    "This is prohibitedword", "prohibitedword.png", "https://example.org/prohibitedword.png",
    "[prohibitedword.png](https://example.org/a.png)",
])
def test_pipeline_ignores_ordinary_text(tmp_path, content):
    runtime, _ = guarded(tmp_path)
    destination = Channel(40)
    message = reference_message(content, destination=destination)
    handle(runtime, message)
    assert message.deletes == 0 and destination.sent == []


def test_pipeline_ignores_unrelated_embed_text_but_embed_phrases_still_work(tmp_path):
    runtime, _ = guarded(tmp_path)
    destination = Channel(40)
    plain = reference_message(embeds=[discord.Embed(title="prohibitedword", description="prohibitedword.png")],
                              destination=destination)
    handle(runtime, plain)
    assert plain.deletes == 0 and destination.sent == []
    save_phrase(runtime.database, 1, "Embed", "prohibitedword", True)
    handle(runtime, plain)
    assert plain.deletes == 1
    assert destination.sent[-1]["embed"].title == "Blocked embed phrase"


def test_pipeline_ignores_ordinary_forwarded_text(tmp_path):
    runtime, _ = guarded(tmp_path)
    message = Message(attachment("holiday.png", PNG, "image/png"), forward=True, detection_channel=Channel(40))
    message.message_snapshots[0].content = "prohibitedword prohibitedword.png"
    handle(runtime, message)
    assert message.deletes == 0


def test_pipeline_detects_forwarded_file_embed_in_warn_only(tmp_path):
    runtime, fetches = guarded(tmp_path, "warn_only")
    destination = Channel(40)
    image = discord.Embed()
    image.set_image(url=cdn("notprohibitedword.png"))
    message = Message(forward=True, detection_channel=destination)
    message.message_snapshots = [SimpleNamespace(attachments=[], embeds=[image], content="")]
    handle(runtime, message)
    assert message.deletes == 0 and len(destination.sent) == 1 and fetches == []
    fields = {field.name: field.value for field in destination.sent[0]["embed"].fields}
    assert fields["Source"] == "Forwarded file embed"


def test_whole_word_rule_in_pipeline_and_mode_in_notice(tmp_path):
    runtime, _ = guarded(tmp_path, phrases=())
    save_filename_phrase(runtime.database, 1, "prohibitedword", True, match_mode="whole_word")
    destination = Channel(40)
    loose = Message(attachment("prohibitedwords.png", PNG, "image/png"), detection_channel=destination)
    handle(runtime, loose)
    exact = Message(attachment("prohibitedword.png", PNG, "image/png"), detection_channel=destination,
                    message_id=31)
    handle(runtime, exact)
    assert (loose.deletes, exact.deletes, len(destination.sent)) == (0, 1, 1)
    files = next(field.value for field in destination.sent[0]["embed"].fields if field.name == "Files")
    assert files.endswith("(Whole Word)")


def test_multiple_representations_cause_one_action(tmp_path):
    runtime, fetches = guarded(tmp_path)
    destination = Channel(40)
    image = discord.Embed()
    image.set_image(url=cdn("prohibitedword.png"))
    message = reference_message(f"{cdn('prohibitedword.png')} [prohibitedword.png]({cdn('other.png')})",
                                embeds=[image], destination=destination)
    message.attachments = [attachment("prohibitedword.png", MP3, "audio/mpeg")]
    handle(runtime, message)
    handle(runtime, message)
    assert message.deletes == 1 and len(destination.sent) == 1 and fetches == []
    files = next(field.value for field in destination.sent[0]["embed"].fields if field.name == "Files")
    assert files.count("prohibitedword.png") == 1


def test_exempt_and_unprotected_references_are_not_moderated(tmp_path):
    runtime, _ = guarded(tmp_path, exempt=(70,), channels=(20,))
    exempt = reference_message(cdn("prohibitedword.png"))
    exempt.author = SimpleNamespace(id=10, roles=[SimpleNamespace(id=70)])
    handle(runtime, exempt)
    outside = reference_message(cdn("prohibitedword.png"), channel=Channel(21), message_id=31)
    handle(runtime, outside)
    assert (exempt.deletes, outside.deletes) == (0, 0)


def test_disabled_feature_never_extracts_candidates(tmp_path, monkeypatch):
    import mediaguard.discord_service as service_module
    monkeypatch.setattr(service_module, "filename_candidates",
                        lambda message: (_ for _ in ()).throw(AssertionError("extracted")))
    runtime, _ = guarded(tmp_path, feature=False)
    message = reference_message(cdn("prohibitedword.png"))
    handle(runtime, message)
    rule = save_filename_phrase(runtime.database, 1, "unrelated", True)
    save_filename_protection(runtime.database, runtime.config, 1, True)
    for item in runtime.database.filename_rules(1):
        set_filename_phrase_enabled(runtime.database, 1, item["rule_id"], False)
    handle(runtime, reference_message(cdn("prohibitedword.png"), message_id=31))
    assert message.deletes == 0 and rule


def edit(runtime, before, after):
    async def run():
        client = make_client(runtime.discord)
        client._connection.user = SimpleNamespace(id=99)
        try:
            await client.on_message_edit(before, after)
        finally:
            await client.close()
    asyncio.run(run())


def test_late_embed_and_content_reference_edits_are_inspected(tmp_path):
    runtime, _ = guarded(tmp_path)
    destination = Channel(40)
    original = reference_message("hello", destination=destination)
    handle(runtime, original)
    assert original.deletes == 0
    image = discord.Embed()
    image.set_image(url=cdn("prohibitedword.png"))
    late = reference_message("hello", embeds=[image], destination=destination)
    edit(runtime, original, late)
    assert late.deletes == 1 and len(destination.sent) == 1
    before = reference_message("plain", message_id=31, destination=destination)
    after = reference_message(f"plain {cdn('prohibitedword.png')}", message_id=31, destination=destination)
    edit(runtime, before, after)
    assert after.deletes == 1 and len(destination.sent) == 2


def test_edits_without_file_references_are_ignored(tmp_path):
    runtime, _ = guarded(tmp_path)
    calls = []
    original = runtime.discord.handle_message

    async def tracked(*args, **kwargs):
        calls.append(args)
        return await original(*args, **kwargs)

    runtime.discord.handle_message = tracked
    before = reference_message("plain")
    edit(runtime, before, reference_message("prohibitedword.png now"))
    edit(runtime, before, reference_message("plain"))
    unchanged = reference_message(cdn("prohibitedword.png"))
    edit(runtime, unchanged, reference_message(cdn("prohibitedword.png")))
    assert calls == []


def test_partial_edit_metadata_is_not_a_violation(tmp_path):
    runtime, _ = guarded(tmp_path)
    destination = Channel(40)
    after = reference_message("x", embeds=[SimpleNamespace(url=None, title="prohibitedword.png", image=None,
                                                          thumbnail=None, video=None)], destination=destination)
    after.attachments = [SimpleNamespace(filename=None, title=None, content_type=None, size=None, url=None)]
    edit(runtime, reference_message("x"), after)
    assert after.deletes == 0 and destination.sent == []


def run_command(client, guild, group, command, *, permitted=True, **options):
    interaction = Interaction(guild, permitted=permitted)
    invoke(client, group, command, interaction, **options)
    return interaction.response.messages[-1]


def choice(value):
    return SimpleNamespace(value=value)


def test_add_and_set_match_commands(command_app):
    app, client, guild = command_app
    http = TestClient(create_app(app))
    content, kwargs = run_command(client, guild, "blocked-filename", "add", phrase="prohibitedword")
    assert content == "Filename phrase added with Contains matching." and kwargs["ephemeral"] is True
    assert run_command(client, guild, "blocked-filename", "add", phrase="blocked phrase",
                       match=choice("whole_word"))[0] == "Filename phrase added with Whole Word matching."
    assert run_command(client, guild, "blocked-filename", "add", phrase="third",
                       match=choice("contains"))[0] == "Filename phrase added with Contains matching."
    assert run_command(client, guild, "blocked-filename", "set-match", phrase="PROHIBITEDWORD",
                       match=choice("whole_word"))[0] == "Filename phrase now uses Whole Word matching."
    listing = run_command(client, guild, "blocked-filename", "list")[0]
    assert "1. prohibitedword (enabled, Whole Word)" in listing
    assert "2. blocked phrase (enabled, Whole Word)" in listing and "3. third (enabled, Contains)" in listing
    modes = {rule["phrase"]: rule["match_mode"] for rule in http.get("/api/filename-rules?guild_id=1").json()}
    assert modes == {"prohibitedword": "whole_word", "blocked phrase": "whole_word", "third": "contains"}
    rule = http.get("/api/filename-rules?guild_id=1").json()[0]
    http.put(f"/api/filename-rules/{rule['rule_id']}", json={"guild_id": "1", "phrase": rule["phrase"],
                                                               "enabled": True, "match_mode": "contains"},
             headers={"x-mediaguard-action": "save-filename-rule"})
    assert "1. prohibitedword (enabled, Contains)" in run_command(client, guild, "blocked-filename", "list")[0]
    assert run_command(client, guild, "blocked-filename", "set-match", phrase="missing",
                       match=choice("contains"))[0] == "Rule unavailable"


def test_set_match_requires_authorization_and_server(command_app):
    app, client, guild = command_app
    save_filename_phrase(app.database, 1, "prohibitedword", True)
    denied = run_command(client, guild, "blocked-filename", "set-match", permitted=False,
                         phrase="prohibitedword", match=choice("whole_word"))
    assert "Manage Server" in denied[0]
    direct = Interaction(None)
    invoke(client, "blocked-filename", "set-match", direct, phrase="prohibitedword", match=choice("whole_word"))
    assert "only be used in a server" in direct.response.messages[-1][0]
    assert app.database.filename_rules(1)[0]["match_mode"] == "contains"
    group = client.tree.get_command("blocked-filename")
    assert group.guild_only and group.default_permissions.manage_guild
    add = group.get_command("add").to_dict(client.tree)
    match_option = next(option for option in add["options"] if option["name"] == "match")
    assert match_option["required"] is False
    assert [item["name"] for item in match_option["choices"]] == ["Contains", "Whole Word"]
    set_match = group.get_command("set-match").to_dict(client.tree)
    assert next(option for option in set_match["options"] if option["name"] == "match")["required"] is True


def rule_request(client, method, path, body, action="save-filename-rule"):
    return client.request(method, path, json=body, headers={"x-mediaguard-action": action})


def test_api_match_mode_create_update_and_validation(api):
    _, client = api
    default = rule_request(client, "POST", "/api/filename-rules",
                           {"guild_id": "1", "phrase": "prohibitedword", "enabled": True}).json()
    assert default["match_mode"] == "contains"
    whole = rule_request(client, "POST", "/api/filename-rules",
                         {"guild_id": "1", "phrase": "blocked phrase", "enabled": True,
                          "match_mode": "whole_word"}).json()
    assert whole["match_mode"] == "whole_word"
    toggled = rule_request(client, "PUT", f"/api/filename-rules/{whole['rule_id']}",
                           {"guild_id": "1", "phrase": "blocked phrase", "enabled": False}).json()
    assert (toggled["match_mode"], toggled["enabled"], toggled["rule_id"]) == ("whole_word", False, whole["rule_id"])
    changed = rule_request(client, "PUT", f"/api/filename-rules/{whole['rule_id']}",
                           {"guild_id": "1", "phrase": "blocked phrase", "enabled": False,
                            "match_mode": "contains"}).json()
    assert (changed["match_mode"], changed["enabled"]) == ("contains", False)
    for mode in ("", "regex", None, 1, "Whole Word"):
        assert rule_request(client, "POST", "/api/filename-rules",
                            {"guild_id": "1", "phrase": "new", "enabled": True,
                             "match_mode": mode}).status_code == 422
        assert rule_request(client, "PUT", f"/api/filename-rules/{whole['rule_id']}",
                            {"guild_id": "1", "phrase": "blocked phrase", "enabled": True,
                             "match_mode": mode}).status_code == 422
    assert rule_request(client, "POST", "/api/filename-rules",
                        {"guild_id": "1", "phrase": "x", "enabled": True, "mode": "contains"}).status_code == 422
    assert client.get("/api/filename-rules?guild_id=1").json()[1]["match_mode"] == "contains"
