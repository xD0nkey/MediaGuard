import asyncio
from types import SimpleNamespace

import discord
import pytest

from mediaguard.activity import Activity
from mediaguard.cleanup_commands import CleanupProgress, CleanupView, register_cleanup_commands
from mediaguard.cleanup_commands import _result_label, _saved_summary, _screen
from mediaguard.config import Config
from mediaguard.configuration import enabled_audio_formats, save_audio_formats
from mediaguard.database import Database
from mediaguard.discord_service import DiscordService
from mediaguard.historical_cleanup import (CleanupState, delete_audio, scan_audio,
                                           start_cleanup)
from test_inspection import MP3, OPUS, WAV, attachment


class Response:
    def __init__(self):
        self.messages = []
        self.edits = []

    async def send_message(self, content=None, **kwargs):
        self.messages.append((content, kwargs))

    async def edit_message(self, **kwargs):
        self.edits.append(kwargs)


class Interaction:
    def __init__(self, guild, *, user_id=7, permitted=True):
        self.guild = guild
        self.guild_id = guild.id if guild else None
        self.user = SimpleNamespace(id=user_id)
        self.permissions = SimpleNamespace(manage_guild=permitted)
        self.response = Response()
        self.original_edits = []

    async def edit_original_response(self, **kwargs):
        self.original_edits.append(kwargs)


class Channel:
    def __init__(self, channel_id, messages=(), *, view=True, history=True, manage=True,
                 parent_id=None, archived=False, history_error=None, deletions=None,
                 manage_threads=False):
        self.id = channel_id
        self.parent_id = parent_id
        self.archived = archived
        self.messages = list(messages)
        self.permissions = SimpleNamespace(view_channel=view, read_message_history=history,
                                           manage_messages=manage, manage_threads=manage_threads)
        self.history_error = history_error
        self.deletions = deletions if deletions is not None else []
        self.delete_errors = {}
        self.resolve_error = None
        self.message_resolutions = 0
        self.archived_by_mode = {}
        self.archive_errors = {}
        self.archive_calls = []
        self.guild = None
        self.history_calls = 0

    def permissions_for(self, _member):
        return self.permissions

    async def history(self, *, limit, oldest_first):
        assert limit is None and oldest_first is True
        self.history_calls += 1
        for message in self.messages:
            yield message
        if self.history_error:
            raise self.history_error

    async def archived_threads(self, *, limit, private=False, joined=False):
        assert limit is None
        mode = (private, joined)
        self.archive_calls.append(mode)
        for thread in self.archived_by_mode.get(mode, ()):
            yield thread
        if mode in self.archive_errors:
            raise self.archive_errors[mode]

    def get_partial_message(self, message_id):
        self.message_resolutions += 1
        if self.resolve_error:
            raise self.resolve_error
        async def delete():
            error = self.delete_errors.get(message_id)
            if error:
                raise error
            self.deletions.append((self.id, message_id))
        return SimpleNamespace(delete=delete)


class Guild:
    def __init__(self, channels=(), threads=(), forums=(), guild_id=1):
        self.id = guild_id
        self.me = object()
        self.text_channels = list(channels)
        self.threads = list(threads)
        self.forums = list(forums)
        self.lookup = {channel.id: channel for channel in (*channels, *threads, *forums)}
        self.fetch_lookup = self.lookup.copy()
        self.fetch_calls = []
        for channel in self.lookup.values():
            channel.guild = self

    def get_channel_or_thread(self, channel_id):
        return self.lookup.get(channel_id)

    async def fetch_channel(self, channel_id):
        self.fetch_calls.append(channel_id)
        return self.fetch_lookup.get(channel_id)


def message(guild, channel, message_id, *attachments):
    return SimpleNamespace(guild=guild, channel=channel, id=message_id,
                           attachments=list(attachments), content="PRIVATE MESSAGE BODY")


async def fetch(item, start=0):
    return item.content[start:start + 4096]


async def no_progress(*, force=False):
    return None


def operation(guild):
    registry = {}
    interaction = Interaction(guild)
    return start_cleanup(registry, {}, interaction)


def embed_text(embed):
    return "\n".join([embed.title or "", embed.description or "",
                      *(f"{field.name}: {field.value}" for field in embed.fields),
                      embed.footer.text or ""])


async def press(view, interaction, label):
    if await view.interaction_check(interaction):
        button = next(item for item in view.children if item.label == label)
        await button.callback(interaction)


def discord_error(error_type, code):
    response = SimpleNamespace(status=404 if error_type is discord.NotFound else 403, reason="synthetic")
    return error_type(response, {"message": "synthetic", "code": code})


def real_attachment(attachment_id, size, filename="PRIVATE-FILE.mp3"):
    return discord.Attachment(
        data={"id": str(attachment_id), "size": size, "filename": filename,
              "url": f"https://cdn.discordapp.com/attachments/1/2/{filename}",
              "proxy_url": f"https://media.discordapp.net/attachments/1/2/{filename}",
              "content_type": "audio/mpeg" if filename.endswith(".mp3") else "text/plain"},
        state=SimpleNamespace(http=object()),
    )


def test_real_attachments_accounting_and_privacy(caplog):
    async def run():
        channel = Channel(10)
        channel.name = "PRIVATE CHANNEL NAME"
        guild = Guild([channel])
        files = {1: MP3, 2: MP3, 3: b"plain text"}
        channel.messages = [
            message(guild, channel, 100, real_attachment(1, len(MP3)),
                    real_attachment(2, len(MP3))),
            message(guild, channel, 101, real_attachment(3, len(files[3]), "PRIVATE-NON-AUDIO.txt")),
        ]

        async def bytes_fetch(item, start=0):
            return files[item.id][start:start + 4096]

        with caplog.at_level("INFO", logger="mediaguard.historical_cleanup"):
            op = operation(guild)
            await scan_audio(op, bytes_fetch, no_progress)
        assert (op.attachments_encountered, op.attachments_inspected,
                op.attachments_unavailable) == (3, 3, 0)
        assert (op.audio_files, op.matched_messages) == (2, 1)
        assert op.targets == ((10, 100),)
        assert "status=scanned" in caplog.text
        assert "attachments_encountered=3" in caplog.text
        for secret in ("PRIVATE CHANNEL NAME", "PRIVATE-FILE", "PRIVATE-NON-AUDIO",
                       "cdn.discordapp.com", "PRIVATE MESSAGE BODY"):
            assert secret not in caplog.text
    asyncio.run(run())


@pytest.mark.parametrize("include_match", [False, True])
def test_unavailable_scan_blocks_continue_even_with_match(include_match, caplog):
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        files = {1: MP3}
        attachments = [real_attachment(2, len(MP3))]
        if include_match:
            attachments.insert(0, real_attachment(1, len(MP3)))
        channel.messages = [message(guild, channel, 100, *attachments)]

        async def bytes_fetch(item, start=0):
            if item.id == 2:
                raise OSError("PRIVATE CDN URL")
            return files[item.id][start:start + 4096]

        with caplog.at_level("INFO", logger="mediaguard.historical_cleanup"):
            op = operation(guild)
            await scan_audio(op, bytes_fetch, no_progress)
        assert op.attachments_unavailable == 1
        assert op.attachments_inspected == int(include_match)
        assert op.targets == (((10, 100),) if include_match else ())
        assert op.audio_files == int(include_match)
        assert "Scan incomplete" in embed_text(_screen(op))
        assert all(button.label != "Continue" for button in CleanupView(op).children)
        assert not await op.advance(CleanupState.REVIEW, Interaction(guild))
        assert op.state is CleanupState.REVIEW
        assert "unavailable_reasons=download_failed:1" in caplog.text
        assert "PRIVATE CDN URL" not in caplog.text
    asyncio.run(run())


def test_unexpected_attachment_error_is_isolated(caplog):
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        channel.messages = [message(guild, channel, 100,
                                    real_attachment(1, len(MP3)), real_attachment(2, len(MP3)))]

        async def bytes_fetch(item, start=0):
            if item.id == 1:
                raise RuntimeError("PRIVATE INTERNAL DETAIL")
            return MP3[start:start + 4096]

        with caplog.at_level("INFO", logger="mediaguard.historical_cleanup"):
            op = operation(guild)
            await scan_audio(op, bytes_fetch, no_progress)
        assert op.channels_scanned == 1
        assert op.attachments_unavailable == 1
        assert op.attachments_inspected == 1
        assert op.audio_files == 1
        assert op.targets == ((10, 100),)
        assert "unavailable_reasons=inspection_error:1" in caplog.text
        assert "PRIVATE INTERNAL DETAIL" not in caplog.text
    asyncio.run(run())


def test_scan_reuses_signature_inspection_deduplicates_and_freezes_snapshot():
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        channel.messages = [
            message(guild, channel, 100, attachment("fake.mp3", b"plain")),
            message(guild, channel, 101, attachment("wrong.txt", MP3), attachment("other.txt", WAV)),
        ]
        op = operation(guild)
        await scan_audio(op, fetch, no_progress)
        assert op.state is CleanupState.REVIEW
        assert op.targets == ((10, 101),)
        assert op.matched_messages == 1
        assert op.audio_files == 2
        assert op.messages_inspected == 2
        assert channel.deletions == []
        channel.messages.append(message(guild, channel, 102, attachment("late.mp3", MP3)))
        assert op.targets == ((10, 101),)
    asyncio.run(run())


@pytest.mark.parametrize("stage", [CleanupState.REVIEW, CleanupState.CONFIRM_1,
                                    CleanupState.CONFIRM_2])
def test_pre_final_stages_cannot_delete(stage):
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        op = operation(guild)
        await op.finish_scan({(10, 100)})
        interaction = Interaction(guild)
        assert not await op.end(CleanupState.DELETING)
        while op.state is not stage:
            assert await op.advance(op.state, interaction)
        assert not await op.advance(CleanupState.FINAL_CONFIRM, interaction)
        assert op.state is stage
        assert channel.deletions == []
    asyncio.run(run())


def test_only_final_transition_and_double_click_idempotency():
    async def run():
        guild = Guild([Channel(10)])
        op = operation(guild)
        await op.finish_scan({(10, 100)})
        interaction = Interaction(guild)
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1, CleanupState.CONFIRM_2):
            assert await op.advance(stage, interaction)
            assert op.state is not CleanupState.DELETING
        results = await asyncio.gather(op.advance(CleanupState.FINAL_CONFIRM, interaction),
                                       op.advance(CleanupState.FINAL_CONFIRM, interaction))
        assert sorted(results) == [False, True]
        assert op.state is CleanupState.DELETING
        assert not await op.advance(CleanupState.FINAL_CONFIRM, interaction)
    asyncio.run(run())


@pytest.mark.parametrize("terminal", [CleanupState.CANCELLED, CleanupState.EXPIRED])
@pytest.mark.parametrize("stage", [CleanupState.SCANNING, CleanupState.REVIEW,
                                    CleanupState.CONFIRM_1, CleanupState.CONFIRM_2,
                                    CleanupState.FINAL_CONFIRM])
def test_cancel_or_expire_all_pre_delete_stages_clears_targets(terminal, stage):
    async def run():
        guild = Guild([Channel(10)])
        op = operation(guild)
        if stage is not CleanupState.SCANNING:
            await op.finish_scan({(10, 100)})
            interaction = Interaction(guild)
            while op.state is not stage:
                await op.advance(op.state, interaction)
        assert await op.end(terminal)
        assert op.targets == ()
        assert not op.active()
        assert not await op.advance(CleanupState.FINAL_CONFIRM, Interaction(guild))
        assert guild.text_channels[0].deletions == []
    asyncio.run(run())


def test_authorization_binding_and_permission_recheck():
    async def run():
        guild = Guild([Channel(10)])
        op = operation(guild)
        await op.finish_scan({(10, 100)})
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1, CleanupState.CONFIRM_2):
            assert await op.advance(stage, Interaction(guild))
        view = CleanupView(op)
        assert not await view.interaction_check(Interaction(guild, user_id=8))
        assert not await view.interaction_check(Interaction(Guild(guild_id=2)))
        assert not await view.interaction_check(Interaction(guild, permitted=False))
        assert not await op.advance(CleanupState.FINAL_CONFIRM, Interaction(guild, user_id=8))
        assert not await op.advance(CleanupState.FINAL_CONFIRM, Interaction(guild, permitted=False))
        assert op.state is CleanupState.FINAL_CONFIRM
        await view.on_timeout()
        assert not await view.interaction_check(Interaction(guild))
        assert guild.text_channels[0].deletions == []
    asyncio.run(run())


@pytest.mark.parametrize("stage", [CleanupState.SCANNING, CleanupState.REVIEW,
                                    CleanupState.CONFIRM_1, CleanupState.CONFIRM_2,
                                    CleanupState.FINAL_CONFIRM])
def test_cancel_button_clears_snapshot_at_each_stage(stage):
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        op = operation(guild)
        if stage is not CleanupState.SCANNING:
            await op.finish_scan({(10, 100)})
            while op.state is not stage:
                await op.advance(op.state, Interaction(guild))
        view = CleanupView(op)
        await press(view, Interaction(guild), "Cancel scan" if stage is CleanupState.SCANNING else "Cancel")
        assert op.state is CleanupState.CANCELLED
        assert op.targets == ()
        assert not op.active()
        assert channel.deletions == []
    asyncio.run(run())


def test_other_moderator_cannot_cancel_initiators_operation():
    async def run():
        guild = Guild([Channel(10)])
        op = operation(guild)
        view = CleanupView(op)
        other = Interaction(guild, user_id=8)
        await view.cancel(other)
        assert op.active()
        assert op.state is CleanupState.SCANNING
        assert "Only the moderator" in other.response.messages[-1][0]
    asyncio.run(run())


def test_second_operation_blocked_until_first_ends():
    async def run():
        guild = Guild([Channel(10)])
        registry = {}
        results = {}
        first = start_cleanup(registry, results, Interaction(guild))
        assert start_cleanup(registry, results, Interaction(guild, user_id=8)) is None
        await first.end(CleanupState.CANCELLED)
        assert start_cleanup(registry, results, Interaction(guild, user_id=8)) is not None
    asyncio.run(run())


def test_inaccessible_channels_skipped_and_forum_posts_scanned():
    async def run():
        denied = Channel(10, view=False)
        no_history = Channel(11, history=False)
        good = Channel(12)
        thread = Channel(13, parent_id=12)
        forum_thread = Channel(14, parent_id=99)
        archived = Channel(15, parent_id=12, archived=True)
        forum = Channel(99)
        guild = Guild([denied, no_history, good], [thread, forum_thread, archived], [forum])
        good.messages = [message(guild, good, 100, attachment("x.mp3", MP3))]
        thread.messages = [message(guild, thread, 101, attachment("x.mp3", MP3))]
        forum_thread.messages = [message(guild, forum_thread, 102, attachment("x.mp3", MP3))]
        archived.messages = [message(guild, archived, 103, attachment("x.mp3", MP3))]
        op = operation(guild)
        await scan_audio(op, fetch, no_progress)
        assert op.targets == ((12, 100), (13, 101), (14, 102))
        assert op.channels_scanned == 3
        assert op.channels_skipped == 2
        assert denied.history_calls == no_history.history_calls == archived.history_calls == 0
    asyncio.run(run())


def test_active_and_archived_threads_forum_posts_and_deduplication():
    async def run():
        text = Channel(10, manage_threads=True)
        forum = Channel(20)
        active_public = Channel(11, parent_id=10)
        active_private = Channel(12, parent_id=10)
        active_post = Channel(21, parent_id=20)
        archived_public = Channel(13, parent_id=10, archived=True)
        archived_private = Channel(14, parent_id=10, archived=True)
        archived_post = Channel(22, parent_id=20, archived=True)
        guild = Guild([text], [active_public, active_private, active_post, archived_public], [forum])
        for thread in (archived_private, archived_post):
            thread.guild = guild
            guild.fetch_lookup[thread.id] = thread
        text.archived_by_mode[(False, False)] = [active_public, archived_public]
        text.archived_by_mode[(True, True)] = [archived_private]
        text.archived_by_mode[(True, False)] = [archived_private]
        forum.archived_by_mode[(False, False)] = [archived_post]
        for thread in (active_public, active_private, active_post, archived_public,
                       archived_private, archived_post):
            thread.messages = [message(guild, thread, thread.id + 100, attachment("audio.mp3", MP3))]
        op = operation(guild)
        await scan_audio(op, fetch, no_progress)
        assert op.state is CleanupState.REVIEW
        assert op.text_channels_scanned == 1
        assert op.active_threads_scanned == 3
        assert op.archived_threads_scanned == 3
        assert op.channels_scanned == 7
        assert op.matched_messages == op.audio_files == 6
        assert op.targets == tuple(sorted((thread.id, thread.id + 100) for thread in
                                          (active_public, active_private, active_post, archived_public,
                                           archived_private, archived_post)))
        assert archived_private.history_calls == 1
        assert text.archive_calls == [(False, False), (True, True), (True, False)]
        assert forum.archive_calls == [(False, False)]
        shown = embed_text(_screen(op))
        assert "1 channel · 6 threads (3 archived)" in shown
        assert "Archived threads and forum posts were not included" not in shown
        assert _screen(op).footer.text == f"Cleanup ID: {op.operation_id}"
    asyncio.run(run())


def test_format_policy_qualifies_threads_and_frozen_targets_survive_policy_change(tmp_path):
    async def run():
        database = Database(tmp_path / "settings.sqlite3")
        database.migrate()
        config = Config()
        save_audio_formats(database, config, 1, ["mp3"])
        parent = Channel(10)
        thread = Channel(11, parent_id=10, archived=True)
        guild = Guild([parent])
        thread.guild = guild
        parent.archived_by_mode[(False, False)] = [thread]
        thread.messages = [
            message(guild, thread, 101, attachment("misleading.mp3", OPUS)),
            message(guild, thread, 102, attachment("misleading.ogg", MP3)),
            message(guild, thread, 103, attachment("one.opus", OPUS), attachment("two.mp3", MP3)),
        ]
        first = start_cleanup({}, {}, Interaction(guild),
                              enabled_audio_formats(database.protection_for(1, config)))
        await scan_audio(first, fetch, no_progress)
        assert first.targets == ((11, 102), (11, 103))
        assert first.matched_messages == 2
        assert first.audio_files == 4
        assert first.protected_audio_files == 2
        assert first.attachments_inspected == 4
        save_audio_formats(database, config, 1, ["opus"])
        assert first.targets == ((11, 102), (11, 103))
        second = start_cleanup({}, {}, Interaction(guild),
                               enabled_audio_formats(database.protection_for(1, config)))
        await scan_audio(second, fetch, no_progress)
        assert second.targets == ((11, 101), (11, 103))
        assert parent.deletions == thread.deletions == []
    asyncio.run(run())


def test_archived_iterator_consumes_all_items_and_failure_blocks_confirmation(caplog):
    async def run():
        text = Channel(10)
        guild = Guild([text])
        archived = [Channel(1000 + number, parent_id=10, archived=True) for number in range(205)]
        for thread in archived:
            thread.guild = guild
        text.archived_by_mode[(False, False)] = archived
        text.archive_errors[(True, True)] = discord_error(discord.Forbidden, 50013)
        op = operation(guild)
        with caplog.at_level("WARNING", logger="mediaguard.historical_cleanup"):
            await scan_audio(op, fetch, no_progress)
        assert op.archived_threads_scanned == 205
        assert op.enumeration_failed == 1
        assert "reason=joined_private_archived" in caplog.text
        assert "Archive enumeration failed: 1" in embed_text(_screen(op))
        assert all(button.label != "Continue" for button in CleanupView(op).children)
        assert not await op.advance(CleanupState.REVIEW, Interaction(guild))
    asyncio.run(run())


def test_inaccessible_private_thread_does_not_stop_other_threads():
    async def run():
        text = Channel(10)
        private = Channel(11, parent_id=10, archived=True, view=False)
        public = Channel(12, parent_id=10, archived=True)
        guild = Guild([text])
        private.guild = public.guild = guild
        text.archived_by_mode[(True, True)] = [private]
        text.archived_by_mode[(False, False)] = [public]
        public.messages = [message(guild, public, 112, attachment("audio.mp3", MP3))]
        op = operation(guild)
        await scan_audio(op, fetch, no_progress)
        assert op.targets == ((12, 112),)
        assert op.channels_skipped == 1
        assert private.history_calls == 0
        assert public.history_calls == 1
    asyncio.run(run())


def test_archived_thread_unavailable_is_inconclusive_and_filename_is_not_evidence():
    async def run():
        text = Channel(10)
        thread = Channel(11, parent_id=10, archived=True)
        guild = Guild([text])
        thread.guild = guild
        text.archived_by_mode[(False, False)] = [thread]
        thread.messages = [message(guild, thread, 101,
                                   attachment("fake.mp3", b"plain"),
                                   real_attachment(2, len(MP3)))]

        async def bytes_fetch(item, start=0):
            if isinstance(item, discord.Attachment):
                raise OSError("PRIVATE URL")
            return await fetch(item, start)

        op = operation(guild)
        await scan_audio(op, bytes_fetch, no_progress)
        assert op.targets == ()
        assert op.attachments_unavailable == 2
        assert op.audio_files == 0
        assert not await op.advance(CleanupState.REVIEW, Interaction(guild))
    asyncio.run(run())


def test_thread_diagnostic_contains_ids_and_aggregate_counts_only(caplog):
    async def run():
        parent = Channel(10)
        thread = Channel(11, parent_id=10, archived=True)
        thread.name = "PRIVATE THREAD TITLE"
        guild = Guild([parent])
        thread.guild = guild
        parent.archived_by_mode[(False, False)] = [thread]
        thread.messages = [message(guild, thread, 101, attachment("PRIVATE FILE.mp3", MP3))]
        with caplog.at_level("INFO", logger="mediaguard.historical_cleanup"):
            await scan_audio(operation(guild), fetch, no_progress)
        assert "channel_id=11 parent_id=10" in caplog.text
        assert "audio_matches=1 status=scanned" in caplog.text
        for private in ("PRIVATE THREAD TITLE", "PRIVATE FILE", "PRIVATE MESSAGE BODY",
                        "cdn.discordapp.com"):
            assert private not in caplog.text
    asyncio.run(run())


def test_cancel_during_archived_enumeration_stops_scan():
    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        class SlowChannel(Channel):
            async def archived_threads(self, *, limit, private=False, joined=False):
                assert limit is None
                entered.set()
                await release.wait()
                if False:
                    yield None

        parent = SlowChannel(10)
        guild = Guild([parent])
        op = operation(guild)
        task = asyncio.create_task(scan_audio(op, fetch, no_progress))
        op.scan_task = task
        await entered.wait()
        assert await op.end(CleanupState.CANCELLED)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert op.targets == ()
        assert op.state is CleanupState.CANCELLED
    asyncio.run(run())


@pytest.mark.parametrize(("archived", "forum"), [(False, False), (True, False), (True, True)])
def test_thread_delete_resolves_exact_thread_and_never_substitutes_parent(archived, forum):
    async def run():
        parent = Channel(10)
        thread = Channel(11, parent_id=10, archived=archived)
        guild = Guild([], [thread], [parent]) if forum else Guild([parent], [thread])
        if archived:
            guild.lookup.pop(11)
        op = operation(guild)
        await op.finish_scan({(11, 101)})
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1,
                      CleanupState.CONFIRM_2, CleanupState.FINAL_CONFIRM):
            assert await op.advance(stage, Interaction(guild))
        await delete_audio(op, no_progress)
        assert op.deleted == 1
        assert guild.fetch_calls == ([11] if archived else [])
        assert thread.deletions == [(11, 101)]
        assert parent.deletions == []
    asyncio.run(run())


def test_missing_archived_thread_fails_only_its_target():
    async def run():
        parent = Channel(10)
        guild = Guild([parent])
        op = operation(guild)
        await op.finish_scan({(9, 101), (10, 102)})
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1,
                      CleanupState.CONFIRM_2, CleanupState.FINAL_CONFIRM):
            assert await op.advance(stage, Interaction(guild))
        await delete_audio(op, no_progress)
        assert (op.failed, op.deleted) == (1, 1)
        assert guild.fetch_calls == [9]
        assert parent.deletions == [(10, 102)]
    asyncio.run(run())


def test_partial_channel_history_failure_drops_its_targets(caplog):
    async def run():
        channel = Channel(10, history_error=discord_error(discord.Forbidden, 50013))
        guild = Guild([channel])
        channel.messages = [message(guild, channel, 100, attachment("x.mp3", MP3))]
        op = operation(guild)
        with caplog.at_level("INFO", logger="mediaguard.historical_cleanup"):
            await scan_audio(op, fetch, no_progress)
        assert op.targets == ()
        assert op.channels_skipped == 1
        assert op.channels_failed == 1
        assert "status=failed skip_reason=channel_error" in caplog.text
        assert "audio_matches=1" in caplog.text
        assert all(button.label != "Continue" for button in CleanupView(op).children)
        assert not await op.advance(CleanupState.REVIEW, Interaction(guild))
        assert channel.deletions == []
    asyncio.run(run())


def test_cancel_during_inspection_never_freezes_or_deletes_targets():
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        channel.messages = [message(guild, channel, 100, attachment("x.mp3", MP3))]
        op = operation(guild)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_fetch(item, start=0):
            entered.set()
            await release.wait()
            return await fetch(item, start)

        task = asyncio.create_task(scan_audio(op, slow_fetch, no_progress))
        op.scan_task = task
        await entered.wait()
        assert await op.end(CleanupState.CANCELLED)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert op.state is CleanupState.CANCELLED
        assert op.targets == ()
        assert channel.deletions == []
    asyncio.run(run())


def test_cross_guild_messages_never_enter_snapshot():
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        other = Guild(guild_id=2)
        channel.messages = [message(other, channel, 100, attachment("x.mp3", MP3))]
        op = operation(guild)
        await scan_audio(op, fetch, no_progress)
        assert op.targets == ()
        assert op.messages_inspected == 0
    asyncio.run(run())


def test_final_deletes_only_snapshot_sequentially_and_handles_failures(caplog):
    async def run():
        deletions = []
        channel = Channel(10, deletions=deletions)
        guild = Guild([channel])
        op = operation(guild)
        await op.finish_scan({(10, 101), (10, 102), (10, 103), (10, 104)})
        interaction = Interaction(guild)
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1,
                      CleanupState.CONFIRM_2, CleanupState.FINAL_CONFIRM):
            assert await op.advance(stage, interaction)
        channel.delete_errors[102] = discord_error(discord.NotFound, 10008)
        channel.delete_errors[103] = discord_error(discord.Forbidden, 50013)
        await delete_audio(op, no_progress)
        assert deletions == [(10, 101), (10, 104)]
        assert (op.deleted, op.already_gone, op.failed) == (2, 1, 1)
        assert op.state is CleanupState.COMPLETED
        assert op.targets == ()
        assert not op.active()
        assert "PRIVATE MESSAGE BODY" not in caplog.text
        assert "cdn.discordapp.com" not in caplog.text
    asyncio.run(run())


def test_changed_delete_permission_counts_failure_without_request():
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        op = operation(guild)
        await op.finish_scan({(10, 101)})
        interaction = Interaction(guild)
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1,
                      CleanupState.CONFIRM_2, CleanupState.FINAL_CONFIRM):
            await op.advance(stage, interaction)
        channel.permissions.manage_messages = False
        await delete_audio(op, no_progress)
        assert op.failed == 1
        assert channel.deletions == []
        assert channel.message_resolutions == 0
    asyncio.run(run())


@pytest.mark.parametrize(
    ("failure", "expected_stage", "expected_detail"),
    [
        ("permission", "permission_check", "effective_manage_messages=False"),
        ("forbidden", "delete", "exception=Forbidden status=403 code=50013"),
        ("http", "delete", "exception=HTTPException status=500 code=0"),
        ("channel", "channel_resolution", "reason=channel_unavailable"),
        ("message", "message_resolution", "exception=RuntimeError"),
    ],
)
def test_delete_failure_diagnostics_are_safe_and_isolated(failure, expected_stage,
                                                           expected_detail, caplog):
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        op = operation(guild)
        await op.finish_scan({(10, 101), (10, 102)})
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1,
                      CleanupState.CONFIRM_2, CleanupState.FINAL_CONFIRM):
            assert await op.advance(stage, Interaction(guild))
        if failure == "permission":
            channel.permissions.manage_messages = False
        elif failure == "forbidden":
            channel.delete_errors[101] = discord_error(discord.Forbidden, 50013)
        elif failure == "http":
            response = SimpleNamespace(status=500, reason="PRIVATE RESPONSE")
            channel.delete_errors[101] = discord.HTTPException(response, "PRIVATE MESSAGE")
        elif failure == "channel":
            guild.lookup.pop(10)
            guild.fetch_lookup.pop(10)
        else:
            channel.resolve_error = RuntimeError("PRIVATE MESSAGE")

        with caplog.at_level("WARNING", logger="mediaguard.historical_cleanup"):
            await delete_audio(op, no_progress)
        assert op.failed >= 1
        assert f"stage={expected_stage}" in caplog.text
        assert expected_detail in caplog.text
        assert "operation_id=" in caplog.text
        for private in ("PRIVATE MESSAGE", "PRIVATE RESPONSE", "PRIVATE-FILE",
                        "cdn.discordapp.com"):
            assert private not in caplog.text
        if failure in ("forbidden", "http"):
            assert op.deleted == 1
            assert channel.deletions == [(10, 102)]
        if failure == "permission":
            assert channel.message_resolutions == 0
    asyncio.run(run())


@pytest.mark.parametrize(
    ("deleted", "failed", "already_gone", "expected"),
    [
        (6, 0, 0, "Completed"),
        (5, 1, 0, "Completed with failures"),
        (0, 6, 0, "Failed"),
        (0, 0, 6, "Completed"),
        (0, 1, 5, "Completed with failures"),
    ],
)
def test_result_labels_match_aggregate_outcome(deleted, failed, already_gone, expected):
    async def run():
        op = operation(Guild([Channel(10)]))
        op.state = CleanupState.COMPLETED
        op.deleted, op.failed, op.already_gone = deleted, failed, already_gone
        assert _result_label(op.state, deleted, failed, already_gone) == expected
        assert expected.lower() in embed_text(_screen(op)).lower()
        result = dict(user_id=op.user_id, operation_id=op.operation_id, state=op.state,
                      channels_scanned=0, channels_skipped=0, channels_failed=0,
                      messages_inspected=0, attachments_encountered=0,
                      attachments_inspected=0, attachments_unavailable=0,
                      matched_messages=6, audio_files=6, deleted=deleted,
                      failed=failed, already_gone=already_gone)
        assert expected.lower() in embed_text(_saved_summary(result)).lower()
        if expected == "Failed":
            assert "matched messages could be removed" in embed_text(_screen(op))
    asyncio.run(run())


def test_review_embed_prioritizes_messages_and_omits_healthy_zeroes():
    async def run():
        op = operation(Guild([Channel(10)]))
        op.messages_inspected = 3588
        op.channels_scanned = 10
        op.text_channels_scanned = 10
        op.attachments_inspected = 19
        op.audio_files = 8
        op.protected_audio_files = 8
        await op.finish_scan({(10, message_id) for message_id in range(6)})
        shown = embed_text(_screen(op))
        assert "6 messages containing protected audio found" in shown
        assert "Nothing has been deleted yet" in shown
        assert "3,588 messages scanned · 10 channels · 0 threads" in shown
        assert "19 attachments inspected" in shown
        assert "Protected audio files: 8" in shown
        assert "Archived threads and forum posts" not in shown
        for hidden in ("Channels skipped", "Channels failed", "Attachments unavailable", "Failed: 0"):
            assert hidden not in shown
        assert [button.label for button in CleanupView(op).children] == ["Continue", "Cancel"]
    asyncio.run(run())


def test_zero_match_review_has_only_close_action():
    async def run():
        op = operation(Guild([Channel(10)]))
        await op.finish_scan(set())
        assert "No protected audio messages found" in embed_text(_screen(op))
        assert [button.label for button in CleanupView(op).children] == ["Close"]
    asyncio.run(run())


def test_confirmation_embeds_and_final_button_preserve_stage_order():
    async def run():
        op = operation(Guild([Channel(10)]))
        await op.finish_scan({(10, 101), (10, 102)})
        interaction = Interaction(op.guild)
        assert await op.advance(CleanupState.REVIEW, interaction)
        assert "2 messages" in embed_text(_screen(op))
        assert "Nothing has been deleted yet" in embed_text(_screen(op))
        assert await op.advance(CleanupState.CONFIRM_1, interaction)
        assert "cannot be undone" in embed_text(_screen(op))
        assert await op.advance(CleanupState.CONFIRM_2, interaction)
        final = CleanupView(op)
        assert "FINAL CONFIRMATION" in embed_text(_screen(op))
        button = next(item for item in final.children if item.label == "Delete 2 messages")
        assert button.style is discord.ButtonStyle.danger
        assert op.state is CleanupState.FINAL_CONFIRM
    asyncio.run(run())


def test_final_embed_hides_zeroes_and_shows_already_gone():
    async def run():
        op = operation(Guild([Channel(10)]))
        op.state = CleanupState.COMPLETED
        op.deleted = 4
        op.already_gone = 2
        op.matched_count = 6
        shown = embed_text(_screen(op))
        assert "Cleanup completed" in shown
        assert "Deleted: 4" in shown
        assert "Already gone: 2" in shown
        assert "Failed" not in shown
    asyncio.run(run())


def test_two_worker_calls_delete_snapshot_once():
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        op = operation(guild)
        await op.finish_scan({(10, 101)})
        interaction = Interaction(guild)
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1,
                      CleanupState.CONFIRM_2, CleanupState.FINAL_CONFIRM):
            await op.advance(stage, interaction)
        await asyncio.gather(delete_audio(op, no_progress), delete_audio(op, no_progress))
        assert channel.deletions == [(10, 101)]
        assert op.deleted == 1
        assert op.state is CleanupState.COMPLETED
    asyncio.run(run())


def test_deletion_progress_and_final_summary_are_aggregate_only():
    async def run():
        guild = Guild([Channel(10)])
        op = operation(guild)
        await op.finish_scan({(10, 101), (10, 102)})
        interaction = Interaction(guild)
        for stage in (CleanupState.REVIEW, CleanupState.CONFIRM_1,
                      CleanupState.CONFIRM_2, CleanupState.FINAL_CONFIRM):
            await op.advance(stage, interaction)
        op.deleted = 1
        progress = CleanupProgress(op)
        await progress(force=True)
        output = embed_text(op.interaction.original_edits[-1]["embed"])
        assert "Deleted: 1 / 2" in output
        assert "101" not in output and "102" not in output
        await op.end(CleanupState.COMPLETED)
        await progress(force=True)
        assert "Cleanup completed" in embed_text(op.interaction.original_edits[-1]["embed"])
        assert op.targets == ()
    asyncio.run(run())


def test_command_rejects_unauthorized_and_starts_ephemeral_scan():
    async def run():
        guild = Guild([Channel(10)])
        group = discord.app_commands.Group(name="cleanup-audio", description="cleanup")
        service = SimpleNamespace(_historical_cleanups={}, _historical_cleanup_results={},
                                  fetch_prefix=fetch, config=object(),
                                  database=SimpleNamespace(protection_for=lambda *_: {"excluded_audio_formats": ()}))
        register_cleanup_commands(group, service)
        callback = group.get_command("scan").callback
        denied = Interaction(guild, permitted=False)
        await callback(denied)
        assert "Manage Server" in denied.response.messages[-1][0]
        assert service._historical_cleanups == {}
        dm = Interaction(None)
        await callback(dm)
        assert "server" in dm.response.messages[-1][0]
        initial = Interaction(guild)
        await callback(initial)
        assert initial.response.messages[-1][1]["ephemeral"] is True
        for _ in range(20):
            if service._historical_cleanups[1].state is CleanupState.REVIEW:
                break
            await asyncio.sleep(0)
        op = service._historical_cleanups[1]
        assert op.state is CleanupState.REVIEW
        assert guild.text_channels[0].deletions == []
        second = Interaction(guild, user_id=8)
        await callback(second)
        assert "already active" in second.response.messages[-1][0]
        await op.end(CleanupState.CANCELLED)
    asyncio.run(run())


def test_cleanup_command_uses_saved_format_policy(tmp_path):
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        channel.messages = [message(guild, channel, 101, attachment("audio.opus", OPUS)),
                            message(guild, channel, 102, attachment("audio.mp3", MP3))]
        database = Database(tmp_path / "settings.sqlite3")
        database.migrate()
        config = Config()
        save_audio_formats(database, config, 1, ["mp3"])
        service = SimpleNamespace(_historical_cleanups={}, _historical_cleanup_results={},
                                  fetch_prefix=fetch, database=database, config=config)
        group = discord.app_commands.Group(name="cleanup-audio", description="cleanup")
        register_cleanup_commands(group, service)
        await group.get_command("scan").callback(Interaction(guild))
        for _ in range(30):
            op = service._historical_cleanups[1]
            if op.state is CleanupState.REVIEW:
                break
            await asyncio.sleep(0)
        assert op.enabled_formats == ("mp3",)
        assert op.targets == ((10, 102),)
        assert op.audio_files == 2
        assert op.protected_audio_files == 1
        await op.end(CleanupState.CANCELLED)
    asyncio.run(run())


def test_status_reopens_review_after_original_interaction_expires_and_returns_summary():
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        channel.messages = [message(guild, channel, 101, attachment("PRIVATE-FILE.mp3", MP3))]
        group = discord.app_commands.Group(name="cleanup-audio", description="cleanup")
        service = SimpleNamespace(_historical_cleanups={}, _historical_cleanup_results={},
                                  fetch_prefix=fetch, config=object(),
                                  database=SimpleNamespace(protection_for=lambda *_: {"excluded_audio_formats": ()}))
        register_cleanup_commands(group, service)
        start = group.get_command("scan").callback
        status = group.get_command("status").callback
        initial = Interaction(guild)

        async def expired_edit(**_kwargs):
            raise RuntimeError("expired interaction")

        initial.edit_original_response = expired_edit
        await start(initial)
        assert initial.response.messages[-1][1]["view"].timeout is None
        for _ in range(20):
            if service._historical_cleanups[1].state is CleanupState.REVIEW:
                break
            await asyncio.sleep(0)
        op = service._historical_cleanups[1]
        assert op.state is CleanupState.REVIEW
        assert op.targets == ((10, 101),)
        assert channel.deletions == []
        other = Interaction(guild, user_id=8)
        await status(other)
        assert "Only the moderator" in other.response.messages[-1][0]
        reopened = Interaction(guild)
        await status(reopened)
        assert reopened.response.messages[-1][1]["ephemeral"] is True
        view = reopened.response.messages[-1][1]["view"]
        assert view.stage is CleanupState.REVIEW
        for label in ("Continue", "Continue", "I understand"):
            click = Interaction(guild)
            await press(view, click, label)
            view = click.response.edits[-1]["view"]
        await press(view, Interaction(guild), "Delete 1 message")
        for _ in range(20):
            if op.state is CleanupState.COMPLETED:
                break
            await asyncio.sleep(0)
        assert op.state is CleanupState.COMPLETED
        assert channel.deletions == [(10, 101)]
        assert op.targets == ()
        finished = Interaction(guild)
        await status(finished)
        assert "Cleanup completed" in embed_text(finished.response.messages[-1][1]["embed"])
        assert "Deleted: 1" in embed_text(finished.response.messages[-1][1]["embed"])
        other_finished = Interaction(guild, user_id=8)
        await status(other_finished)
        assert "No historical audio cleanup" in other_finished.response.messages[-1][0]
        assert "targets" not in service._historical_cleanup_results[1]
        assert "message_id" not in service._historical_cleanup_results[1]
        assert "PRIVATE-FILE" not in str(service._historical_cleanup_results)
        assert "cdn.discordapp.com" not in str(service._historical_cleanup_results)
    asyncio.run(run())


def test_review_buttons_never_delete_until_final_and_only_one_worker(monkeypatch):
    async def run():
        channel = Channel(10)
        guild = Guild([channel])
        op = operation(guild)
        await op.finish_scan({(10, 101)})
        views = [CleanupView(op)]
        op.view = views[0]
        for label in ("Continue", "Continue", "I understand"):
            interaction = Interaction(guild)
            await press(views[-1], interaction, label)
            assert channel.deletions == []
            views.append(interaction.response.edits[-1]["view"])
        launched = []

        async def fake_delete(operation, _progress):
            launched.append(operation.operation_id)

        monkeypatch.setattr("mediaguard.cleanup_commands.delete_audio", fake_delete)
        final = views[-1]
        click = Interaction(guild)
        await press(final, click, "Delete 1 message")
        await asyncio.sleep(0)
        assert launched == [op.operation_id]
        assert op.state is CleanupState.DELETING
        await press(final, Interaction(guild), "Delete 1 message")
        await asyncio.sleep(0)
        assert launched == [op.operation_id]
        assert channel.deletions == []
    asyncio.run(run())


def test_new_service_has_no_persisted_cleanup_or_startup_switch():
    service = DiscordService(Activity())
    assert service._historical_cleanups == {}
    assert service._historical_cleanup_results == {}
    assert not hasattr(Config(), "historical_audio_cleanup")
