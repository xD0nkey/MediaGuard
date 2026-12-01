import discord
from discord import app_commands

from .configuration import (FILENAME_MATCH_MODES, ConfigurationError, change_protection,
                            delete_filename_phrase, delete_phrase, filename_phrase_by_text, phrase_by_text,
                            save_filename_phrase, save_filename_protection, save_phrase,
                            set_filename_phrase_enabled, set_filename_phrase_match, set_phrase_enabled)
from .cleanup_commands import register_cleanup_commands
from .audio_format_commands import register_audio_format_commands


async def _send(interaction, content, *, view=None):
    await interaction.response.send_message(
        content, ephemeral=True, view=view, allowed_mentions=discord.AllowedMentions.none()
    )


async def _authorized(interaction):
    if interaction.guild is None or interaction.guild_id != interaction.guild.id:
        await _send(interaction, "MediaGuard admin commands can only be used in a server.")
        return False
    if not getattr(interaction.permissions, "manage_guild", False):
        await _send(interaction, "You need Manage Server permission to use MediaGuard admin commands.")
        return False
    return True


def _inventory(service, guild):
    return service.guild_inventory(guild)


async def _change(interaction, service, confirmation, *, transform=None, **changes):
    if not await _authorized(interaction):
        return
    try:
        change_protection(service.database, service.config, _inventory(service, interaction.guild),
                          transform=transform, **changes)
    except ConfigurationError as error:
        await _send(interaction, str(error))
        return
    except Exception:
        service.activity.record("Error", "discord_command_failed")
        await _send(interaction, "Could not update MediaGuard settings.")
        return
    service.activity.record("Discord", "protection_configuration_saved")
    await _send(interaction, confirmation)


async def _settings(interaction, service):
    if not await _authorized(interaction):
        return None
    try:
        return service.database.protection_for(interaction.guild.id, service.config)
    except Exception:
        service.activity.record("Error", "discord_command_failed")
        await _send(interaction, "Could not load MediaGuard settings.")
        return None


def _add_id(data, field, value, label):
    if value in data[field]:
        raise ConfigurationError(f"That {label} is already configured.")
    return {field: [*data[field], value]}


def _remove_id(data, field, value, label):
    if value not in data[field]:
        raise ConfigurationError(f"That {label} is not configured.")
    remaining = [item for item in data[field] if item != value]
    if field == "channel_ids" and not remaining:
        raise ConfigurationError("The last selected channel cannot be removed. Use /protection-channels all instead.")
    return {field: remaining}


def _channel_text(guild, ids):
    if not ids:
        return "All relevant channels"
    channels = [guild.get_channel(int(value)) for value in ids]
    labels = [channel.mention if channel else "Unavailable channel" for channel in channels[:10]]
    if len(channels) > 10:
        labels.append(f"+{len(channels) - 10} more")
    return ", ".join(labels)


def _role_text(guild, ids):
    if not ids:
        return "None"
    roles = [guild.get_role(int(value)) for value in ids]
    labels = [role.mention if role else "Unavailable role" for role in roles[:10]]
    if len(roles) > 10:
        labels.append(f"+{len(roles) - 10} more")
    return ", ".join(labels)


def _filename_status(settings, filename_rules):
    active = sum(1 for rule in filename_rules if rule["enabled"])
    if not settings.get("filename_protection_enabled"):
        return "Disabled"
    if not active:
        return "Enabled, but no active filename phrases"
    state = f"Enabled ({active} active phrase{'s' if active != 1 else ''})"
    return state if settings["enabled"] else f"{state}, inactive while protection is disabled"


def _paged(title, lines, page, budget=1800):
    pages = []
    current = []
    size = 0
    for line in lines or ["None"]:
        line = line[:400]
        if current and size + len(line) + 1 > budget:
            pages.append(current)
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    pages.append(current)
    index = min(max(page or 1, 1), len(pages))
    heading = title if len(pages) == 1 else f"{title[:-1]} (page {index} of {len(pages)}):"
    footer = f"\nUse page:{index + 1} to see more." if index < len(pages) else ""
    return (heading + "\n" + "\n".join(pages[index - 1]) + footer)[:1950]


def _status(guild, settings, rule_count, filename_rules=()):
    detection = guild.get_channel(settings["detection_channel_id"]) if settings["detection_channel_id"] else None
    return "\n".join((
        f"Protection: {'Enabled' if settings['enabled'] else 'Disabled'}",
        f"Protected channels: {_channel_text(guild, settings['channel_ids'])}",
        f"Moderation mode: {'Warn / Log Only' if settings['moderation_mode'] == 'warn_only' else 'Auto Delete'}",
        f"Detection notifications: {'Enabled' if settings['notifications_enabled'] else 'Disabled'}",
        f"Detection channel: {detection.mention if detection else 'Not configured or unavailable'}",
        f"Unconfirmed audio: {settings['unresolved_action'].title()}",
        f"Exempt roles (audio and filenames): {_role_text(guild, settings['exempt_role_ids'])}",
        f"Blocked embed phrases: {rule_count}",
        f"Filename protection: {_filename_status(settings, filename_rules)}",
    ))[:1900]


class AutoDeleteConfirmation(discord.ui.View):
    def __init__(self, service, interaction):
        super().__init__(timeout=60)
        self.service = service
        self.initial_interaction = interaction
        self.user_id = interaction.user.id
        self.guild_id = interaction.guild_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await _send(interaction, "Only the person who requested this change can confirm it.")
            return False
        return True

    @discord.ui.button(label="Enable Auto Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, _button):
        if not await _authorized(interaction):
            return
        if interaction.guild_id != self.guild_id:
            await _send(interaction, "This confirmation belongs to another server.")
            return
        try:
            change_protection(self.service.database, self.service.config,
                              _inventory(self.service, interaction.guild), moderation_mode="auto_delete")
        except ConfigurationError as error:
            await _send(interaction, str(error))
            return
        except Exception:
            self.service.activity.record("Error", "discord_command_failed")
            await _send(interaction, "Could not update MediaGuard settings.")
            return
        self.service.activity.record("Discord", "protection_configuration_saved")
        self.stop()
        await interaction.response.edit_message(content="Moderation mode updated: Auto Delete.", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, _button):
        self.stop()
        await interaction.response.edit_message(content="Auto Delete was not enabled.", view=None)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        try:
            await self.initial_interaction.edit_original_response(view=self)
        except Exception:
            self.service.activity.record("Error", "discord_confirmation_expired")


def register_commands(tree, service):
    permissions = discord.Permissions(manage_guild=True)

    def group(name, description):
        command_group = app_commands.Group(name=name, description=description,
                                           guild_only=True, default_permissions=permissions)
        tree.add_command(command_group)
        return command_group

    register_cleanup_commands(group("cleanup-audio", "Review and confirm historical audio cleanup"), service)
    register_audio_format_commands(group("audio-formats", "Choose protected audio formats"), service)

    protection = group("protection", "Configure MediaGuard message protection")

    @protection.command(name="status", description="Show this server's MediaGuard settings")
    async def protection_status(interaction: discord.Interaction):
        settings = await _settings(interaction, service)
        if settings is None:
            return
        try:
            count = len(service.database.embed_rules(interaction.guild.id))
            filename_rules = service.database.filename_rules(interaction.guild.id)
            await _send(interaction, _status(interaction.guild, settings, count, filename_rules))
        except Exception:
            service.activity.record("Error", "discord_command_failed")
            await _send(interaction, "Could not load MediaGuard settings.")

    @protection.command(name="enable", description="Enable message protection")
    async def protection_enable(interaction: discord.Interaction):
        await _change(interaction, service, "Protection enabled.", enabled=True)

    @protection.command(name="disable", description="Disable message protection")
    async def protection_disable(interaction: discord.Interaction):
        await _change(interaction, service, "Protection disabled.", enabled=False)

    channels = group("protection-channels", "Choose channels MediaGuard protects")

    @channels.command(name="all", description="Protect all relevant channels")
    async def channels_all(interaction: discord.Interaction):
        await _change(interaction, service, "All relevant channels are protected.", channel_ids=[])

    @channels.command(name="add", description="Add a protected text or forum channel")
    async def channels_add(interaction: discord.Interaction, channel: discord.TextChannel | discord.ForumChannel):
        if not await _authorized(interaction):
            return
        if getattr(channel.guild, "id", None) != interaction.guild_id:
            await _send(interaction, "That channel belongs to another server.")
            return
        await _change(interaction, service, "Protected channel added.",
                      transform=lambda data: _add_id(data, "channel_ids", str(channel.id), "channel"))

    @channels.command(name="remove", description="Remove a selected protected channel")
    async def channels_remove(interaction: discord.Interaction, channel: discord.TextChannel | discord.ForumChannel):
        if not await _authorized(interaction):
            return
        if getattr(channel.guild, "id", None) != interaction.guild_id:
            await _send(interaction, "That channel belongs to another server.")
            return
        await _change(interaction, service, "Protected channel removed.",
                      transform=lambda data: _remove_id(data, "channel_ids", str(channel.id), "channel"))

    @channels.command(name="list", description="Show protected channels")
    async def channels_list(interaction: discord.Interaction):
        settings = await _settings(interaction, service)
        if settings is not None:
            await _send(interaction, f"Protected channels: {_channel_text(interaction.guild, settings['channel_ids'])}"[:1900])

    roles = group("exempt-role", "Configure audio exemption roles")

    @roles.command(name="add", description="Exempt a role from audio enforcement")
    async def roles_add(interaction: discord.Interaction, role: discord.Role):
        if not await _authorized(interaction):
            return
        if getattr(role.guild, "id", None) != interaction.guild_id:
            await _send(interaction, "That role belongs to another server.")
            return
        await _change(interaction, service, "Exempt role added.",
                      transform=lambda data: _add_id(data, "exempt_role_ids", str(role.id), "role"))

    @roles.command(name="remove", description="Remove an audio exemption role")
    async def roles_remove(interaction: discord.Interaction, role: discord.Role):
        if not await _authorized(interaction):
            return
        if getattr(role.guild, "id", None) != interaction.guild_id:
            await _send(interaction, "That role belongs to another server.")
            return
        await _change(interaction, service, "Exempt role removed.",
                      transform=lambda data: _remove_id(data, "exempt_role_ids", str(role.id), "role"))

    @roles.command(name="list", description="Show audio exemption roles")
    async def roles_list(interaction: discord.Interaction):
        settings = await _settings(interaction, service)
        if settings is not None:
            await _send(interaction, f"Exempt roles (audio and filenames): {_role_text(interaction.guild, settings['exempt_role_ids'])}"[:1900])

    modes = group("moderation-mode", "Choose how MediaGuard handles matches")

    @modes.command(name="warn-only", description="Report matches without deleting messages")
    async def mode_warn(interaction: discord.Interaction):
        await _change(interaction, service,
                      "Moderation mode updated: Warn / Log Only. Matches will be reported without automatic deletion.",
                      moderation_mode="warn_only")

    @modes.command(name="auto-delete", description="Enable automatic deletion after confirmation")
    async def mode_auto(interaction: discord.Interaction):
        settings = await _settings(interaction, service)
        if settings is None:
            return
        if settings["moderation_mode"] == "auto_delete":
            await _send(interaction, "Auto Delete is already enabled.")
            return
        view = AutoDeleteConfirmation(service, interaction)
        await _send(interaction,
                    "Enable Auto Delete? MediaGuard will automatically delete messages containing media that matches the configured moderation policy.",
                    view=view)

    notifications = group("detection-notifications", "Configure Detection channel reports")

    @notifications.command(name="enable", description="Enable Detection channel reports")
    async def notifications_enable(interaction: discord.Interaction):
        await _change(interaction, service, "Detection notifications enabled.", notifications_enabled=True)

    @notifications.command(name="disable", description="Disable Detection channel reports")
    async def notifications_disable(interaction: discord.Interaction):
        await _change(interaction, service, "Detection notifications disabled.",
                      notifications_enabled=False, detection_channel_id=None)

    detection = group("detection-channel", "Choose the Detection notification channel")

    @detection.command(name="set", description="Set a Detection text channel")
    async def detection_set(interaction: discord.Interaction, channel: discord.TextChannel):
        if not await _authorized(interaction):
            return
        if getattr(channel.guild, "id", None) != interaction.guild_id:
            await _send(interaction, "That channel belongs to another server.")
            return
        await _change(interaction, service, "Detection channel updated.", detection_channel_id=str(channel.id))

    @detection.command(name="clear", description="Clear the Detection channel when notifications are off")
    async def detection_clear(interaction: discord.Interaction):
        await _change(interaction, service, "Detection channel cleared.", detection_channel_id=None)

    unconfirmed = group("unconfirmed", "Choose how inconclusive audio is handled")

    @unconfirmed.command(name="allow", description="Allow inconclusive audio without a report")
    async def unconfirmed_allow(interaction: discord.Interaction):
        await _change(interaction, service, "Unconfirmed audio will be allowed.", unresolved_action="allow")

    @unconfirmed.command(name="report", description="Report inconclusive audio to Detection")
    async def unconfirmed_report(interaction: discord.Interaction):
        await _change(interaction, service, "Unconfirmed audio will be reported.", unresolved_action="report")

    phrases = group("blocked-phrase", "Configure blocked embed phrases")

    async def phrase_action(interaction, action, phrase):
        if not await _authorized(interaction):
            return
        try:
            if action == "add":
                save_phrase(service.database, interaction.guild_id, phrase.strip()[:80], phrase, True)
                confirmation = "Blocked phrase added."
            else:
                with service.database.mutation_lock:
                    rule = phrase_by_text(service.database, interaction.guild_id, phrase)
                    if action == "remove":
                        delete_phrase(service.database, interaction.guild_id, rule["rule_id"])
                        confirmation = "Blocked phrase removed."
                    else:
                        set_phrase_enabled(service.database, interaction.guild_id, rule["rule_id"], action == "enable")
                        confirmation = f"Blocked phrase {'enabled' if action == 'enable' else 'disabled'}."
        except ConfigurationError as error:
            await _send(interaction, str(error))
            return
        except Exception:
            service.activity.record("Error", "discord_command_failed")
            await _send(interaction, "Could not update blocked phrases.")
            return
        service.activity.record("Discord", "embed_rule_saved")
        await _send(interaction, confirmation)

    @phrases.command(name="add", description="Block a phrase in embed text")
    async def phrases_add(interaction: discord.Interaction, phrase: str):
        await phrase_action(interaction, "add", phrase)

    @phrases.command(name="remove", description="Remove a blocked embed phrase")
    async def phrases_remove(interaction: discord.Interaction, phrase: str):
        await phrase_action(interaction, "remove", phrase)

    @phrases.command(name="enable", description="Enable an existing blocked phrase")
    async def phrases_enable(interaction: discord.Interaction, phrase: str):
        await phrase_action(interaction, "enable", phrase)

    @phrases.command(name="disable", description="Disable an existing blocked phrase")
    async def phrases_disable(interaction: discord.Interaction, phrase: str):
        await phrase_action(interaction, "disable", phrase)

    @phrases.command(name="list", description="Show blocked embed phrases")
    @app_commands.describe(page="Page number for long lists")
    async def phrases_list(interaction: discord.Interaction, page: app_commands.Range[int, 1, 500] = 1):
        if not await _authorized(interaction):
            return
        try:
            rules = service.database.embed_rules(interaction.guild_id)
            lines = [f"{index}. {rule['phrase']} ({'enabled' if rule['enabled'] else 'disabled'})"
                     for index, rule in enumerate(rules, 1)]
            await _send(interaction, _paged("Blocked embed phrases:", lines, page))
        except Exception:
            service.activity.record("Error", "discord_command_failed")
            await _send(interaction, "Could not load blocked phrases.")

    register_filename_commands(group, service)


MATCH_CHOICES = [app_commands.Choice(name=label, value=value) for value, label in FILENAME_MATCH_MODES.items()]


def register_filename_commands(group, service):
    filename_protection = group("filename-protection", "Check attachment filenames for prohibited phrases")

    async def set_filename_protection(interaction, enabled):
        if not await _authorized(interaction):
            return
        try:
            save_filename_protection(service.database, service.config, interaction.guild_id, enabled)
        except ConfigurationError as error:
            await _send(interaction, str(error))
            return
        except Exception:
            service.activity.record("Error", "discord_command_failed")
            await _send(interaction, "Could not update MediaGuard settings.")
            return
        service.activity.record("Discord", "filename_protection_saved")
        await _send(interaction, f"Filename protection {'enabled' if enabled else 'disabled'}.")

    @filename_protection.command(name="enable", description="Enable attachment filename protection")
    async def filename_enable(interaction: discord.Interaction):
        await set_filename_protection(interaction, True)

    @filename_protection.command(name="disable", description="Disable attachment filename protection")
    async def filename_disable(interaction: discord.Interaction):
        await set_filename_protection(interaction, False)

    @filename_protection.command(name="status", description="Show attachment filename protection status")
    async def filename_status(interaction: discord.Interaction):
        settings = await _settings(interaction, service)
        if settings is None:
            return
        try:
            rules = service.database.filename_rules(interaction.guild_id)
        except Exception:
            service.activity.record("Error", "discord_command_failed")
            await _send(interaction, "Could not load MediaGuard settings.")
            return
        await _send(interaction, "\n".join((
            f"Filename protection: {_filename_status(settings, rules)}",
            f"Configured filename phrases: {len(rules)}",
            f"Moderation mode: {'Warn / Log Only' if settings['moderation_mode'] == 'warn_only' else 'Auto Delete'}",
            "Applies to all attachment types and checks filenames only; attachments are not downloaded.",
        )))

    phrases = group("blocked-filename", "Configure phrases blocked in attachment filenames")

    async def filename_action(interaction, action, phrase, match_mode=None):
        if not await _authorized(interaction):
            return
        try:
            if action == "add":
                rule = save_filename_phrase(service.database, interaction.guild_id, phrase, True,
                                            match_mode=match_mode or "contains")
                confirmation = f"Filename phrase added with {FILENAME_MATCH_MODES[rule['match_mode']]} matching."
            elif action == "match":
                with service.database.mutation_lock:
                    rule = filename_phrase_by_text(service.database, interaction.guild_id, phrase)
                    set_filename_phrase_match(service.database, interaction.guild_id, rule["rule_id"], match_mode)
                confirmation = f"Filename phrase now uses {FILENAME_MATCH_MODES[match_mode]} matching."
            else:
                with service.database.mutation_lock:
                    rule = filename_phrase_by_text(service.database, interaction.guild_id, phrase)
                    if action == "remove":
                        delete_filename_phrase(service.database, interaction.guild_id, rule["rule_id"])
                        confirmation = "Filename phrase removed."
                    else:
                        set_filename_phrase_enabled(service.database, interaction.guild_id, rule["rule_id"],
                                                    action == "enable")
                        confirmation = f"Filename phrase {'enabled' if action == 'enable' else 'disabled'}."
        except ConfigurationError as error:
            await _send(interaction, str(error))
            return
        except Exception:
            service.activity.record("Error", "discord_command_failed")
            await _send(interaction, "Could not update filename phrases.")
            return
        service.activity.record("Discord", "filename_rule_saved")
        await _send(interaction, confirmation)

    @phrases.command(name="add", description="Block a word or phrase in attachment filenames (default: Contains)")
    @app_commands.describe(match="Contains also matches inside longer words, which can cause false positives")
    @app_commands.choices(match=MATCH_CHOICES)
    async def filename_add(interaction: discord.Interaction, phrase: str,
                           match: app_commands.Choice[str] | None = None):
        await filename_action(interaction, "add", phrase, match.value if match else None)

    @phrases.command(name="set-match", description="Change how an existing filename phrase is matched")
    @app_commands.describe(match="Contains matches inside longer words; Whole Word matches complete words only")
    @app_commands.choices(match=MATCH_CHOICES)
    async def filename_set_match(interaction: discord.Interaction, phrase: str, match: app_commands.Choice[str]):
        await filename_action(interaction, "match", phrase, match.value)

    @phrases.command(name="remove", description="Remove a blocked filename phrase")
    async def filename_remove(interaction: discord.Interaction, phrase: str):
        await filename_action(interaction, "remove", phrase)

    @phrases.command(name="enable", description="Enable an existing blocked filename phrase")
    async def filename_phrase_enable(interaction: discord.Interaction, phrase: str):
        await filename_action(interaction, "enable", phrase)

    @phrases.command(name="disable", description="Disable an existing blocked filename phrase")
    async def filename_phrase_disable(interaction: discord.Interaction, phrase: str):
        await filename_action(interaction, "disable", phrase)

    @phrases.command(name="list", description="Show blocked filename phrases")
    @app_commands.describe(page="Page number for long lists")
    async def filename_list(interaction: discord.Interaction, page: app_commands.Range[int, 1, 500] = 1):
        if not await _authorized(interaction):
            return
        try:
            rules = service.database.filename_rules(interaction.guild_id)
        except Exception:
            service.activity.record("Error", "discord_command_failed")
            await _send(interaction, "Could not load filename phrases.")
            return
        lines = [f"{index}. {discord.utils.escape_markdown(rule['phrase'])} "
                 f"({'enabled' if rule['enabled'] else 'disabled'}, {FILENAME_MATCH_MODES[rule['match_mode']]})"
                 for index, rule in enumerate(rules, 1)]
        await _send(interaction, _paged("Blocked filename phrases:", lines, page))
