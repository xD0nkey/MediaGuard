import discord

from .configuration import AUDIO_FORMATS, ConfigurationError, enabled_audio_formats, save_audio_formats


def _formats_embed(enabled, *, heading="Protected audio formats"):
    protected = " · ".join(AUDIO_FORMATS[item] for item in AUDIO_FORMATS if item in enabled)
    excluded = " · ".join(AUDIO_FORMATS[item] for item in AUDIO_FORMATS if item not in enabled)
    embed = discord.Embed(title="MediaGuard · Audio Protection", color=0x5865F2)
    embed.description = heading
    embed.add_field(name="Protected", value=protected or "None", inline=False)
    embed.add_field(name="Excluded", value=excluded or "None", inline=False)
    embed.set_footer(text="Applies to live protection and future Historical Audio Cleanup scans")
    return embed


async def _reply(interaction, content=None, *, embed=None, view=None):
    await interaction.response.send_message(content, embed=embed, view=view, ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())


async def _authorized(interaction):
    if interaction.guild is None or interaction.guild_id != interaction.guild.id:
        await _reply(interaction, "Audio format settings are available only in a server.")
        return False
    if not getattr(interaction.permissions, "manage_guild", False):
        await _reply(interaction, "You need Manage Server permission to configure audio formats.")
        return False
    return True


class AudioFormatView(discord.ui.View):
    def __init__(self, service, interaction, enabled):
        super().__init__(timeout=180)
        self.service = service
        self.initial_interaction = interaction
        self.guild_id = interaction.guild_id
        self.user_id = interaction.user.id
        self.saved = tuple(enabled)
        self.pending = tuple(enabled)
        selector = discord.ui.Select(
            placeholder="Select protected formats", min_values=0, max_values=len(AUDIO_FORMATS),
            options=[discord.SelectOption(label=label, value=key, default=key in enabled)
                     for key, label in AUDIO_FORMATS.items()],
        )
        selector.callback = self.select_formats
        self.add_item(selector)
        self.selector = selector
        save = discord.ui.Button(label="Save changes", style=discord.ButtonStyle.primary)
        save.callback = self.save
        self.add_item(save)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel.callback = self.cancel
        self.add_item(cancel)

    async def interaction_check(self, interaction):
        if interaction.guild is None or interaction.guild_id != self.guild_id or interaction.guild.id != self.guild_id:
            await _reply(interaction, "This format configurator belongs to another server.")
            return False
        if interaction.user.id != self.user_id:
            await _reply(interaction, "Only the moderator who opened this configurator can use it.")
            return False
        if not getattr(interaction.permissions, "manage_guild", False):
            await _reply(interaction, "You need Manage Server permission to configure audio formats.")
            return False
        return True

    async def select_formats(self, interaction):
        if not await self.interaction_check(interaction):
            return
        self.pending = tuple(self.selector.values)
        for option in self.selector.options:
            option.default = option.value in self.pending
        await interaction.response.edit_message(embed=_formats_embed(self.pending, heading="Pending selection · Save to apply"),
                                                view=self)

    async def save(self, interaction):
        if not await self.interaction_check(interaction):
            return
        if not self.pending:
            await _reply(interaction, "At least one audio format must remain protected. Disable audio protection instead if you want to turn the feature off.")
            return
        try:
            settings = save_audio_formats(self.service.database, self.service.config,
                                          self.guild_id, self.pending)
        except ConfigurationError as error:
            await _reply(interaction, str(error))
            return
        except Exception:
            self.service.activity.record("Error", "discord_command_failed")
            await _reply(interaction, "Could not save audio format settings.")
            return
        self.service.activity.record("Discord", "audio_format_configuration_saved")
        self.stop()
        await interaction.response.edit_message(embed=_formats_embed(enabled_audio_formats(settings),
                                                                     heading="✅ Audio format protection updated"),
                                                view=None)

    async def cancel(self, interaction):
        if not await self.interaction_check(interaction):
            return
        self.stop()
        await interaction.response.edit_message(embed=_formats_embed(self.saved, heading="Changes cancelled"),
                                                view=None)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        try:
            await self.initial_interaction.edit_original_response(view=self)
        except Exception:
            pass


def register_audio_format_commands(group, service):
    @group.command(name="configure", description="Choose which detected audio formats are protected")
    async def configure(interaction: discord.Interaction):
        if not await _authorized(interaction):
            return
        try:
            settings = service.database.protection_for(interaction.guild_id, service.config)
        except Exception:
            await _reply(interaction, "Could not load audio format settings.")
            return
        enabled = enabled_audio_formats(settings)
        await _reply(interaction, embed=_formats_embed(enabled, heading="Choose protected formats · Save to apply"),
                     view=AudioFormatView(service, interaction, enabled))

    @group.command(name="status", description="Show protected audio formats")
    async def status(interaction: discord.Interaction):
        if not await _authorized(interaction):
            return
        try:
            settings = service.database.protection_for(interaction.guild_id, service.config)
        except Exception:
            await _reply(interaction, "Could not load audio format settings.")
            return
        await _reply(interaction, embed=_formats_embed(enabled_audio_formats(settings)))
