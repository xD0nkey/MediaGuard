import asyncio
import logging
import secrets
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum

import discord

from .attachments import Status, inspect_attachment
from .configuration import AUDIO_FORMATS


logger = logging.getLogger(__name__)


class CleanupState(StrEnum):
    SCANNING = "scanning"
    REVIEW = "review"
    CONFIRM_1 = "confirm_1"
    CONFIRM_2 = "confirm_2"
    FINAL_CONFIRM = "final_confirm"
    DELETING = "deleting"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"


NEXT_STATE = {
    CleanupState.REVIEW: CleanupState.CONFIRM_1,
    CleanupState.CONFIRM_1: CleanupState.CONFIRM_2,
    CleanupState.CONFIRM_2: CleanupState.FINAL_CONFIRM,
    CleanupState.FINAL_CONFIRM: CleanupState.DELETING,
}
PRE_DELETE = {
    CleanupState.SCANNING, CleanupState.REVIEW, CleanupState.CONFIRM_1,
    CleanupState.CONFIRM_2, CleanupState.FINAL_CONFIRM,
}
UNAVAILABLE_REASONS = {
    "size_unavailable", "download_failed", "incomplete_download",
    "media_evidence_unresolved", "inspection_error",
}


@dataclass
class CleanupOperation:
    guild_id: int
    user_id: int
    guild: object
    interaction: object
    registry: dict
    results: dict
    operation_id: str = field(default_factory=lambda: "MG-" + secrets.token_hex(3).upper())
    state: CleanupState = CleanupState.SCANNING
    targets: tuple[tuple[int, int], ...] = ()
    matched_count: int = 0
    channels_scanned: int = 0
    channels_skipped: int = 0
    channels_failed: int = 0
    text_channels_scanned: int = 0
    active_threads_scanned: int = 0
    archived_threads_scanned: int = 0
    enumeration_failed: int = 0
    messages_inspected: int = 0
    attachments_encountered: int = 0
    attachments_inspected: int = 0
    attachments_unavailable: int = 0
    scan_matched_messages: int = 0
    audio_files: int = 0
    protected_audio_files: int = 0
    enabled_formats: tuple[str, ...] = field(default_factory=lambda: tuple(AUDIO_FORMATS))
    deleted: int = 0
    failed: int = 0
    already_gone: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    view: object | None = None
    scan_task: asyncio.Task | None = None
    review_timeout_task: asyncio.Task | None = None
    delete_worker_started: bool = False

    @property
    def matched_messages(self):
        return self.matched_count

    def active(self):
        return self.registry.get(self.guild_id) is self

    async def advance(self, expected, interaction):
        async with self.lock:
            if (not self.active() or self.state is not expected
                    or interaction.guild_id != self.guild_id or interaction.guild is None
                    or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id
                    or not getattr(interaction.permissions, "manage_guild", False)):
                return False
            following = NEXT_STATE.get(expected)
            if following is None:
                return False
            if expected is CleanupState.REVIEW and (self.attachments_unavailable or self.channels_failed
                                                    or self.enumeration_failed):
                return False
            self.state = following
            if expected is CleanupState.REVIEW and self.review_timeout_task:
                self.review_timeout_task.cancel()
                self.review_timeout_task = None
            return True

    async def end(self, state):
        async with self.lock:
            if state not in {CleanupState.COMPLETED, CleanupState.CANCELLED,
                             CleanupState.EXPIRED, CleanupState.FAILED}:
                return False
            if not self.active() or self.state in {CleanupState.COMPLETED, CleanupState.CANCELLED,
                                                     CleanupState.EXPIRED, CleanupState.FAILED}:
                return False
            if state in {CleanupState.CANCELLED, CleanupState.EXPIRED} and self.state not in PRE_DELETE:
                return False
            if state is CleanupState.COMPLETED and self.state is not CleanupState.DELETING:
                return False
            self.state = state
            self.targets = ()
            self.registry.pop(self.guild_id, None)
            self.results[self.guild_id] = {
                "user_id": self.user_id, "operation_id": self.operation_id, "state": state,
                "channels_scanned": self.channels_scanned, "channels_skipped": self.channels_skipped,
                "channels_failed": self.channels_failed,
                "text_channels_scanned": self.text_channels_scanned,
                "active_threads_scanned": self.active_threads_scanned,
                "archived_threads_scanned": self.archived_threads_scanned,
                "enumeration_failed": self.enumeration_failed,
                "messages_inspected": self.messages_inspected, "matched_messages": self.matched_count,
                "attachments_encountered": self.attachments_encountered,
                "attachments_inspected": self.attachments_inspected,
                "attachments_unavailable": self.attachments_unavailable,
                "audio_files": self.audio_files, "deleted": self.deleted, "failed": self.failed,
                "protected_audio_files": self.protected_audio_files,
                "already_gone": self.already_gone,
            }
            if self.scan_task and self.scan_task is not asyncio.current_task():
                self.scan_task.cancel()
            self.scan_task = None
            if self.review_timeout_task and self.review_timeout_task is not asyncio.current_task():
                self.review_timeout_task.cancel()
            self.review_timeout_task = None
            return True

    async def finish_scan(self, targets):
        async with self.lock:
            if not self.active() or self.state is not CleanupState.SCANNING:
                return False
            self.targets = tuple(sorted(targets))
            self.matched_count = len(self.targets)
            self.state = CleanupState.REVIEW
            self.scan_task = None
            self.refresh_review_timeout()
            return True

    def refresh_review_timeout(self):
        if self.review_timeout_task:
            self.review_timeout_task.cancel()

        async def expire():
            await asyncio.sleep(900)
            if self.state is CleanupState.REVIEW:
                await self.end(CleanupState.EXPIRED)

        self.review_timeout_task = asyncio.create_task(expire())

    async def claim_delete_worker(self):
        async with self.lock:
            if not self.active() or self.state is not CleanupState.DELETING or self.delete_worker_started:
                return False
            self.delete_worker_started = True
            return True


def start_cleanup(registry, results, interaction, enabled_formats=None):
    guild_id = interaction.guild_id
    if guild_id in registry:
        return None
    operation = CleanupOperation(guild_id, interaction.user.id, interaction.guild, interaction, registry, results)
    if enabled_formats is not None:
        operation.enabled_formats = tuple(enabled_formats)
    registry[guild_id] = operation
    results.pop(guild_id, None)
    return operation


def scan_channels(guild):
    text_channels = tuple(guild.text_channels)
    parent_ids = {channel.id for channel in (*text_channels, *guild.forums)}
    active_threads = tuple(thread for thread in guild.threads
                           if thread.parent_id in parent_ids and not thread.archived)
    return (*text_channels, *active_threads)


def _log_channel(operation, channel, counts, status, skip_reason=None):
    reasons = ",".join(f"{reason}:{count}" for reason, count in sorted(counts["reasons"].items())) or "none"
    channel_type = getattr(getattr(channel, "type", None), "name", type(channel).__name__)
    logger.info(
        "historical_cleanup_channel_scan guild_id=%s channel_id=%s parent_id=%s channel_type=%s "
        "messages_inspected=%s attachments_encountered=%s attachments_inspected=%s "
        "attachments_unavailable=%s audio_matches=%s status=%s skip_reason=%s "
        "unavailable_reasons=%s",
        operation.guild_id, channel.id, getattr(channel, "parent_id", None), channel_type,
        counts["messages"], counts["encountered"], counts["inspected"],
        counts["unavailable"], counts["matches"], status, skip_reason or "none", reasons,
    )


async def scan_audio(operation, fetch_prefix, progress):
    targets = set()
    seen = set()
    try:
        channels = scan_channels(operation.guild)
        member = operation.guild.me
        for channel in channels:
            if operation.state is not CleanupState.SCANNING:
                return
            if channel.id in seen:
                continue
            seen.add(channel.id)
            await _scan_channel(operation, channel, member, fetch_prefix, progress, targets)

        for parent in (*operation.guild.text_channels, *operation.guild.forums):
            if operation.state is not CleanupState.SCANNING:
                return
            try:
                permissions = parent.permissions_for(member) if member else None
            except Exception:
                operation.enumeration_failed += 1
                _log_enumeration_failure(operation, parent, "permission_error")
                continue
            if not permissions or not permissions.view_channel or not permissions.read_message_history:
                _log_enumeration_failure(operation, parent, "parent_inaccessible", status="skipped")
                continue
            if isinstance(parent, discord.ForumChannel) or parent in operation.guild.forums:
                modes = (("forum_archived", {}),)
            else:
                modes = [("public_archived", {"private": False}),
                         ("joined_private_archived", {"private": True, "joined": True})]
                if getattr(permissions, "manage_threads", False):
                    modes.append(("private_archived", {"private": True}))
            for mode, kwargs in modes:
                try:
                    async for thread in parent.archived_threads(limit=None, **kwargs):
                        if operation.state is not CleanupState.SCANNING:
                            return
                        if thread.guild.id != operation.guild_id or thread.parent_id != parent.id:
                            continue
                        if thread.id in seen:
                            continue
                        seen.add(thread.id)
                        await _scan_channel(operation, thread, member, fetch_prefix, progress, targets)
                except Exception:
                    operation.enumeration_failed += 1
                    _log_enumeration_failure(operation, parent, mode)
        if await operation.finish_scan(targets):
            await progress(force=True)
    except asyncio.CancelledError:
        await operation.end(CleanupState.FAILED)
        raise
    except Exception as error:
        await operation.end(CleanupState.FAILED)
        logger.error("historical_cleanup_scan_failed guild_id=%s exception=%s",
                     operation.guild_id, type(error).__name__)
        await progress(force=True)


def _log_enumeration_failure(operation, parent, reason, *, status="failed"):
    logger.warning("historical_cleanup_archive_enumeration guild_id=%s parent_id=%s "
                   "parent_type=%s status=%s reason=%s", operation.guild_id, parent.id,
                   getattr(getattr(parent, "type", None), "name", type(parent).__name__),
                   status, reason)


async def _scan_channel(operation, channel, member, fetch_prefix, progress, targets):
    counts = {"messages": 0, "encountered": 0, "inspected": 0,
              "unavailable": 0, "matches": 0, "reasons": Counter()}
    try:
        permissions = channel.permissions_for(member) if member else None
        if not permissions or not permissions.view_channel or not permissions.read_message_history:
            operation.channels_skipped += 1
            reason = ("missing_bot_member" if not member else "missing_view_channel"
                      if not permissions or not permissions.view_channel
                      else "missing_read_message_history")
            _log_channel(operation, channel, counts, "skipped", reason)
            return
        channel_targets = set()
        channel_audio_files = 0
        channel_protected_files = 0
        async for message in channel.history(limit=None, oldest_first=True):
            if operation.state is not CleanupState.SCANNING:
                return
            if message.guild is None or message.guild.id != operation.guild_id or message.channel.id != channel.id:
                continue
            operation.messages_inspected += 1
            counts["messages"] += 1
            matches = 0
            protected_matches = 0
            for attachment in message.attachments:
                operation.attachments_encountered += 1
                counts["encountered"] += 1
                try:
                    result = await inspect_attachment(attachment, fetch_prefix, "direct")
                except Exception:
                    result = None
                if operation.state is not CleanupState.SCANNING:
                    return
                if result is None or result.status is Status.UNAVAILABLE:
                    reason = result.reason if result is not None else "inspection_error"
                    if reason not in UNAVAILABLE_REASONS:
                        reason = "inspection_error"
                    operation.attachments_unavailable += 1
                    counts["unavailable"] += 1
                    counts["reasons"][reason] += 1
                else:
                    operation.attachments_inspected += 1
                    counts["inspected"] += 1
                if result is not None and result.status is Status.MATCH:
                    matches += 1
                    counts["matches"] += 1
                    if result.media_type in operation.enabled_formats:
                        protected_matches += 1
            if protected_matches:
                channel_targets.add((channel.id, message.id))
            channel_audio_files += matches
            channel_protected_files += protected_matches
            await progress()
        if operation.state is not CleanupState.SCANNING:
            return
        targets.update(channel_targets)
        operation.scan_matched_messages += len(channel_targets)
        operation.audio_files += channel_audio_files
        operation.protected_audio_files += channel_protected_files
        operation.channels_scanned += 1
        if getattr(channel, "parent_id", None) is None:
            operation.text_channels_scanned += 1
        elif channel.archived:
            operation.archived_threads_scanned += 1
        else:
            operation.active_threads_scanned += 1
        _log_channel(operation, channel, counts, "scanned")
        await progress()
    except Exception:
        operation.channels_skipped += 1
        operation.channels_failed += 1
        _log_channel(operation, channel, counts, "failed", "channel_error")


async def delete_audio(operation, progress):
    if not await operation.claim_delete_worker():
        return
    targets = operation.targets
    try:
        for channel_id, message_id in targets:
            if operation.state is not CleanupState.DELETING:
                return
            channel = None
            permissions = None
            stage = "channel_resolution"
            try:
                channel = operation.guild.get_channel_or_thread(channel_id)
                if channel is None and hasattr(operation.guild, "fetch_channel"):
                    try:
                        channel = await operation.guild.fetch_channel(channel_id)
                    except discord.HTTPException as error:
                        operation.failed += 1
                        _log_delete_failure(operation, channel_id, None, permissions, stage,
                                            "channel_fetch_failed", error)
                        continue
                if (channel is None or channel.id != channel_id or channel.guild is None
                        or channel.guild.id != operation.guild_id):
                    operation.failed += 1
                    _log_delete_failure(operation, channel_id, channel, permissions,
                                        stage, "channel_unavailable")
                    continue
                stage = "permission_check"
                member = operation.guild.me
                permissions = channel.permissions_for(member) if member else None
                if not permissions or not permissions.view_channel or not permissions.manage_messages:
                    operation.failed += 1
                    reason = ("bot_member_unavailable" if not member else "view_channel_denied"
                              if permissions and not permissions.view_channel else "manage_messages_denied"
                              if permissions else "permissions_unavailable")
                    _log_delete_failure(operation, channel_id, channel, permissions, stage, reason)
                    continue
                stage = "message_resolution"
                partial_message = channel.get_partial_message(message_id)
                stage = "delete"
                await partial_message.delete()
                operation.deleted += 1
            except discord.NotFound:
                operation.already_gone += 1
            except discord.HTTPException as error:
                operation.failed += 1
                _log_delete_failure(operation, channel_id, channel, permissions, stage,
                                    "discord_http_error", error)
            except Exception as error:
                operation.failed += 1
                _log_delete_failure(operation, channel_id, channel, permissions, stage,
                                    "unexpected_error", error)
            finally:
                await progress()
        await operation.end(CleanupState.COMPLETED)
        await progress(force=True)
    except asyncio.CancelledError:
        await operation.end(CleanupState.FAILED)
        raise
    except Exception as error:
        await operation.end(CleanupState.FAILED)
        logger.error("historical_cleanup_worker_failed guild_id=%s exception=%s",
                     operation.guild_id, type(error).__name__)
        await progress(force=True)


def _log_delete_failure(operation, channel_id, channel, permissions, stage, reason, error=None):
    channel_type = getattr(getattr(channel, "type", None), "name", type(channel).__name__)
    logger.warning(
        "historical_cleanup_delete_failed operation_id=%s guild_id=%s channel_id=%s "
        "channel_type=%s effective_view_channel=%s effective_manage_messages=%s "
        "effective_read_message_history=%s stage=%s exception=%s status=%s code=%s reason=%s",
        operation.operation_id, operation.guild_id, channel_id, channel_type,
        getattr(permissions, "view_channel", None), getattr(permissions, "manage_messages", None),
        getattr(permissions, "read_message_history", None), stage,
        type(error).__name__ if error else "none",
        getattr(error, "status", None), getattr(error, "code", None), reason,
    )
