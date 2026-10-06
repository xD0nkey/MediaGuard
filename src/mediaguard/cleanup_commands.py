import asyncio

import discord

from .historical_cleanup import (CleanupState, PRE_DELETE, delete_audio, scan_audio,
                                 start_cleanup)
from .configuration import enabled_audio_formats


def _result_label(state, deleted, failed, already_gone):
    if state is CleanupState.FAILED:
        return "Failed"
    if state is not CleanupState.COMPLETED:
        return state.value.title()
    if failed and not (deleted or already_gone):
        return "Failed"
    if failed:
        return "Completed with failures"
    return "Completed"


def _message_count(count):
    return f"{count:,} message{'s' if count != 1 else ''}"


def _coverage(operation):
    threads = operation.active_threads_scanned + operation.archived_threads_scanned
    channels = operation.text_channels_scanned
    detail = (f"{channels:,} channel{'s' if channels != 1 else ''} · "
              f"{threads:,} thread{'s' if threads != 1 else ''}")
    if operation.archived_threads_scanned:
        detail += f" ({operation.archived_threads_scanned:,} archived)"
    return detail


def _screen(operation):
    state = operation.state
    incomplete = operation.attachments_unavailable or operation.channels_failed or operation.enumeration_failed
    colors = {
        CleanupState.SCANNING: 0x5865F2, CleanupState.REVIEW: 0x5865F2,
        CleanupState.CONFIRM_1: 0xFAA61A, CleanupState.CONFIRM_2: 0xED4245,
        CleanupState.FINAL_CONFIRM: 0xED4245, CleanupState.DELETING: 0x5865F2,
        CleanupState.COMPLETED: 0x57F287, CleanupState.FAILED: 0xED4245,
    }
    if state is CleanupState.REVIEW and incomplete:
        color = 0xFAA61A
    elif state is CleanupState.COMPLETED and operation.failed:
        color = 0xED4245 if not (operation.deleted or operation.already_gone) else 0xFAA61A
    else:
        color = colors.get(state, 0x747F8D)
    embed = discord.Embed(title="Historical Audio Cleanup", color=color)
    embed.set_footer(text=f"Cleanup ID: {operation.operation_id}")

    if state is CleanupState.SCANNING:
        embed.description = "🔎 **Scanning server history…**"
        embed.add_field(name="Messages scanned", value=f"{operation.messages_inspected:,}")
        embed.add_field(name="Protected audio messages found", value=f"{operation.scan_matched_messages:,}")
        embed.add_field(name="Coverage", value=_coverage(operation), inline=False)
        if operation.attachments_unavailable:
            embed.add_field(name="Attachments unavailable", value=str(operation.attachments_unavailable))
        if operation.channels_failed:
            embed.add_field(name="Channels failed", value=str(operation.channels_failed))
        if operation.enumeration_failed:
            embed.add_field(name="Archive enumeration failed", value=str(operation.enumeration_failed))
    elif state is CleanupState.REVIEW:
        if incomplete:
            embed.description = "⚠️ **Scan incomplete**\nNo cleanup can be started from this scan. Resolve the issue and run a new scan."
            if operation.attachments_unavailable:
                embed.add_field(name="Attachments unavailable", value=str(operation.attachments_unavailable))
            if operation.channels_failed:
                embed.add_field(name="Channels failed", value=str(operation.channels_failed))
            if operation.enumeration_failed:
                embed.add_field(name="Archive enumeration failed", value=str(operation.enumeration_failed))
            embed.add_field(name="Protected audio messages found", value=str(operation.matched_messages))
        elif operation.matched_messages:
            embed.description = (f"🔎 **{_message_count(operation.matched_messages)} containing protected audio found**\n"
                                 f"{_message_count(operation.matched_messages)} are eligible for cleanup. "
                                 "Nothing has been deleted yet.")
        else:
            embed.description = "✅ **No protected audio messages found**\nNo cleanup is required."
        embed.add_field(name="Coverage", value=(f"{operation.messages_inspected:,} messages scanned · "
                                                f"{_coverage(operation)}\n"
                                                f"{operation.attachments_inspected:,} attachments inspected."),
                        inline=False)
        if operation.protected_audio_files != operation.matched_messages and operation.protected_audio_files:
            embed.add_field(name="Protected audio files", value=str(operation.protected_audio_files))
        if operation.channels_skipped:
            embed.add_field(name="Channels skipped", value=str(operation.channels_skipped))
    elif state is CleanupState.CONFIRM_1:
        embed.description = ("**Are you sure?**\n"
                             f"MediaGuard is ready to permanently delete **{_message_count(operation.matched_messages)}** "
                             "containing detected audio.\nNothing has been deleted yet.")
    elif state is CleanupState.CONFIRM_2:
        embed.description = ("⚠️ **Are you really sure?**\n"
                             f"**{_message_count(operation.matched_messages)}** will be permanently deleted.\n"
                             "This cannot be undone by MediaGuard. Nothing has been deleted yet.")
    elif state is CleanupState.FINAL_CONFIRM:
        embed.description = ("**FINAL CONFIRMATION**\n"
                             f"🗑️ **{_message_count(operation.matched_messages)} will be permanently deleted.**\n"
                             "Pressing the button below starts cleanup immediately. This cannot be undone.")
    elif state is CleanupState.DELETING:
        embed.description = "🗑️ **Cleanup in progress**"
        embed.add_field(name="Deleted", value=f"{operation.deleted:,} / {operation.matched_messages:,}")
        if operation.failed:
            embed.add_field(name="Failed", value=str(operation.failed))
        if operation.already_gone:
            embed.add_field(name="Already gone", value=str(operation.already_gone))
    elif state in (CleanupState.COMPLETED, CleanupState.FAILED):
        label = _result_label(state, operation.deleted, operation.failed, operation.already_gone)
        if state is CleanupState.FAILED:
            embed.description = "❌ **Cleanup failed**\nThe cleanup stopped before it could finish. Check operator logs."
        elif label == "Failed":
            embed.description = (f"❌ **Cleanup failed**\nNone of the {operation.matched_messages:,} matched "
                                 "messages could be removed. Check effective channel permissions and operator logs.")
        elif label == "Completed with failures":
            removed = operation.deleted + operation.already_gone
            embed.description = (f"⚠️ **Cleanup completed with failures**\n{removed:,} of "
                                 f"{operation.matched_messages:,} matched messages were removed or already gone. "
                                 "Check operator logs for failed deletions.")
        else:
            embed.description = f"✅ **Cleanup completed**\n{operation.deleted:,} protected audio messages deleted."
        if operation.deleted:
            embed.add_field(name="Deleted", value=str(operation.deleted))
        if operation.failed:
            embed.add_field(name="Failed", value=str(operation.failed))
        if operation.already_gone:
            embed.add_field(name="Already gone", value=str(operation.already_gone))
        embed.add_field(name="Coverage", value=(f"{operation.messages_inspected:,} messages scanned · "
                                                f"{_coverage(operation)}"), inline=False)
        if operation.channels_skipped:
            embed.add_field(name="Channels skipped", value=str(operation.channels_skipped))
        if operation.channels_failed:
            embed.add_field(name="Channels failed", value=str(operation.channels_failed))
        if operation.attachments_unavailable:
            embed.add_field(name="Attachments unavailable", value=str(operation.attachments_unavailable))
        if operation.enumeration_failed:
            embed.add_field(name="Archive enumeration failed", value=str(operation.enumeration_failed))
    else:
        embed.description = f"**{state.value.title()}**\nNo further cleanup will run."
    return embed


def _saved_summary(result):
    class SavedCleanup:
        pass

    operation = SavedCleanup()
    operation.__dict__.update({"text_channels_scanned": 0, "active_threads_scanned": 0,
                               "archived_threads_scanned": 0, "enumeration_failed": 0,
                               "protected_audio_files": result.get("audio_files", 0)} | result)
    return _screen(operation)


async def _private(interaction, content):
    payload = {"ephemeral": True, "allowed_mentions": discord.AllowedMentions.none()}
    if isinstance(content, discord.Embed):
        payload["embed"] = content
    else:
        payload["content"] = content
    await interaction.response.send_message(**payload)


class CleanupView(discord.ui.View):
    def __init__(self, operation):
        super().__init__(timeout=None if operation.state is CleanupState.SCANNING else 900)
        self.operation = operation
        self.stage = operation.state
        if self.stage is CleanupState.SCANNING:
            self._button("Cancel scan", discord.ButtonStyle.secondary, self.cancel)
        elif self.stage in PRE_DELETE:
            labels = {
                CleanupState.REVIEW: "Continue",
                CleanupState.CONFIRM_1: "Continue",
                CleanupState.CONFIRM_2: "I understand",
                CleanupState.FINAL_CONFIRM: f"Delete {_message_count(operation.matched_messages)}",
            }
            can_advance = (self.stage is not CleanupState.REVIEW
                           or (operation.matched_messages > 0 and not operation.attachments_unavailable
                               and not operation.channels_failed and not operation.enumeration_failed))
            if can_advance:
                self._button(labels[self.stage], discord.ButtonStyle.danger if self.stage is CleanupState.FINAL_CONFIRM
                             else discord.ButtonStyle.primary, self.advance)
            self._button("Close" if self.stage is CleanupState.REVIEW and not can_advance else "Cancel",
                         discord.ButtonStyle.secondary, self.cancel)

    def _button(self, label, style, callback):
        button = discord.ui.Button(label=label, style=style)
        button.callback = callback
        self.add_item(button)

    async def interaction_check(self, interaction):
        operation = self.operation
        if (interaction.guild_id != operation.guild_id or interaction.guild is None
                or interaction.guild.id != operation.guild_id):
            await _private(interaction, "This cleanup belongs to another server.")
            return False
        if interaction.user.id != operation.user_id:
            await _private(interaction, "Only the moderator who started this cleanup can continue it.")
            return False
        if not getattr(interaction.permissions, "manage_guild", False):
            await _private(interaction, "You need Manage Server permission to continue this cleanup.")
            return False
        if not operation.active() or operation.state is not self.stage:
            await _private(interaction, "This cleanup action is no longer active.")
            return False
        return True

    async def advance(self, interaction):
        operation = self.operation
        if not await operation.advance(self.stage, interaction):
            await _private(interaction, "This cleanup action is no longer active.")
            return
        if operation.state is CleanupState.DELETING:
            try:
                await interaction.response.edit_message(content=None, embed=_screen(operation), view=None)
            except Exception:
                await operation.end(CleanupState.FAILED)
                return
            self.stop()
            operation.interaction = interaction
            asyncio.create_task(delete_audio(operation, CleanupProgress(operation)))
            return
        next_view = CleanupView(operation)
        try:
            await interaction.response.edit_message(content=None, embed=_screen(operation), view=next_view)
        except Exception:
            await operation.end(CleanupState.FAILED)
            return
        self.stop()
        operation.view = next_view

    async def cancel(self, interaction):
        if not await self.interaction_check(interaction):
            return
        operation = self.operation
        if not await operation.end(CleanupState.CANCELLED):
            await _private(interaction, "This cleanup can no longer be cancelled.")
            return
        self.stop()
        try:
            await interaction.response.edit_message(content=None, embed=_screen(operation), view=None)
        except Exception:
            pass

    async def on_timeout(self):
        operation = self.operation
        if operation.state is not self.stage or not await operation.end(CleanupState.EXPIRED):
            return
        try:
            await operation.interaction.edit_original_response(content=None, embed=_screen(operation), view=None)
        except Exception:
            pass


class CleanupProgress:
    def __init__(self, operation):
        self.operation = operation
        self.last_update = 0.0

    async def __call__(self, *, force=False):
        now = asyncio.get_running_loop().time()
        if not force and now - self.last_update < 5:
            return
        self.last_update = now
        operation = self.operation
        if operation.state is CleanupState.REVIEW:
            view = CleanupView(operation)
            try:
                await operation.interaction.edit_original_response(content=None, embed=_screen(operation), view=view)
            except Exception:
                if operation.view:
                    operation.view.stop()
                operation.view = None
                return
            if operation.view:
                operation.view.stop()
            operation.view = view
            return
        view = operation.view if operation.state is CleanupState.SCANNING else None
        try:
            await operation.interaction.edit_original_response(content=None, embed=_screen(operation), view=view)
        except Exception:
            pass


def register_cleanup_commands(group, service):
    @group.command(name="scan", description="Review historical audio before confirmed cleanup")
    async def cleanup_scan(interaction: discord.Interaction):
        if interaction.guild is None or interaction.guild_id != interaction.guild.id:
            await _private(interaction, "Historical cleanup is available only in a server.")
            return
        if not getattr(interaction.permissions, "manage_guild", False):
            await _private(interaction, "You need Manage Server permission to scan historical audio.")
            return
        try:
            settings = service.database.protection_for(interaction.guild_id, service.config)
        except Exception:
            await _private(interaction, "Could not load MediaGuard audio settings.")
            return
        operation = start_cleanup(service._historical_cleanups, service._historical_cleanup_results,
                                  interaction, enabled_audio_formats(settings))
        if operation is None:
            await _private(interaction, "A historical audio cleanup is already active in this server.")
            return
        view = CleanupView(operation)
        operation.view = view
        try:
            await interaction.response.send_message(embed=_screen(operation), ephemeral=True, view=view,
                                                    allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            await operation.end(CleanupState.FAILED)
            return
        operation.scan_task = asyncio.create_task(scan_audio(operation, service.fetch_prefix,
                                                             CleanupProgress(operation)))

    @group.command(name="status", description="Show or reopen your historical audio cleanup")
    async def cleanup_status(interaction: discord.Interaction):
        if interaction.guild is None or interaction.guild_id != interaction.guild.id:
            await _private(interaction, "Historical cleanup is available only in a server.")
            return
        if not getattr(interaction.permissions, "manage_guild", False):
            await _private(interaction, "You need Manage Server permission to view historical cleanup.")
            return
        operation = service._historical_cleanups.get(interaction.guild_id)
        if operation:
            if operation.user_id != interaction.user.id:
                await _private(interaction, "Only the moderator who started this cleanup can view it.")
                return
            view = CleanupView(operation) if operation.state in PRE_DELETE else None
            try:
                await interaction.response.send_message(embed=_screen(operation), ephemeral=True, view=view,
                                                        allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                return
            if operation.view:
                operation.view.stop()
            operation.view = view
            operation.interaction = interaction
            if operation.state is CleanupState.REVIEW:
                operation.refresh_review_timeout()
            return
        result = service._historical_cleanup_results.get(interaction.guild_id)
        if result and result["user_id"] == interaction.user.id:
            await _private(interaction, _saved_summary(result))
        else:
            await _private(interaction, "No historical audio cleanup is available for you in this server.")
