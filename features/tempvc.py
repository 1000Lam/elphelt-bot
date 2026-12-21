"""/tempvc: temporary voice channels."""
import asyncio
import time
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import tasks

from core import ALLOWED_SERVER_IDS, CATEGORY_IDS, UTC_PLUS_7, bot, error_embed, load_json, save_json, send_error

DATA_FILE = "temp_vc_data.json"
PERSISTENT_VC_NAME = "╰-₊˚ʚ-♡"
TEMPVC_MIN = 2
TEMPVC_MAX = 99
PANEL_TIMEOUT = 600  # Seconds without a click. Discord's limit is 15 minutes
TEMPVC_SIZES = [
    (2, "🪑", "Just the two of us"),
    (4, "🪑", "Small private group"),
    (6, "🎉", "Party"),
    (10, "🎉", "Big party"),
    (25, "👔", "Venue"),
    (50, "👔", "Large venue"),
    (99, "👔", "Everyone's invited"),
]

temp_vcs = load_json(DATA_FILE)


def save_vc_data(data):
    save_json(DATA_FILE, data)


def default_vc_name(limit):
    if limit <= 4:
        return "︰🪑 | 𝐏𝐫𝐢𝐯𝐚𝐭𝐞"
    if limit <= 10:
        return "︰🎉 | 𝐏𝐚𝐫𝐭𝐲"
    return "︰👔 | 𝐕𝐞𝐧𝐮𝐞"


def find_owned_vc(guild, user_id):
    """The user's newest temp VC, or None."""
    for vc_id, data in reversed(list(temp_vcs.items())):
        if data.get("owner_id") == user_id and data["guild_id"] == guild.id:
            channel = guild.get_channel(int(vc_id))
            if channel:
                return channel
    return None


async def refresh_persistent_vc(guild, category):
    """Recreate the decorative VC, so it stays at the bottom."""
    for channel in category.voice_channels:
        if channel.name == PERSISTENT_VC_NAME:
            await channel.delete()
            break

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True,
            connect=False
        )
    }
    await guild.create_voice_channel(PERSISTENT_VC_NAME, category=category, overwrites=overwrites)


async def create_temp_vc(guild, owner, name, limit):
    category = discord.utils.find(lambda c: c.id in CATEGORY_IDS, guild.categories)
    if not category:
        raise ValueError("No voice category is set up for this server. Please tell an admin to add it to the bot's `CATEGORY_ID`.")

    channel = await guild.create_voice_channel(name, category=category, user_limit=limit)

    # Save first, so cleanup finds it if a later step fails
    temp_vcs[str(channel.id)] = {
        "created_at": datetime.now(UTC_PLUS_7).isoformat(),
        "guild_id": guild.id,
        "owner_id": owner.id,
        "locked": False,
    }
    save_vc_data(temp_vcs)

    try:
        await refresh_persistent_vc(guild, category)
    except discord.HTTPException as e:
        print(f"Could not refresh the persistent VC: {e}")
    return channel


async def edit_vc(channel, **changes):
    # discord.py waits out rate limits, which can take minutes
    return await asyncio.wait_for(channel.edit(**changes), timeout=10) or channel


async def report_panel_error(interaction, error):
    if isinstance(error, ValueError):
        text = str(error)
    elif isinstance(error, discord.Forbidden):
        text = "I don't have permission to do that. I need Manage Channels, Manage Roles and Connect."
    elif isinstance(error, discord.NotFound):
        text = "That voice channel no longer exists. Run `/tempvc` to make a new one."
    elif isinstance(error, asyncio.TimeoutError):
        text = "Discord is rate limiting me. Please try again in a few minutes."
    else:
        print(f"/tempvc error: {error!r}")
        text = "Something went wrong. Please try again."

    await send_error(interaction, text)


class TempVCPanel(discord.ui.View):
    """Shared by the setup and control panels."""

    def __init__(self):
        super().__init__(timeout=PANEL_TIMEOUT)
        self.last_interaction = None  # Edits the message on timeout

    async def interaction_check(self, interaction):
        self.last_interaction = interaction
        return True

    async def on_error(self, interaction, error, item):
        await report_panel_error(interaction, error)

    async def on_timeout(self):
        embed = discord.Embed(
            title="⌛ Panel expired",
            description="Run `/tempvc` again to open a new one. Your voice channel is not affected.",
            color=discord.Color.greyple()
        )
        try:
            await self.last_interaction.edit_original_response(embed=embed, view=None)
        except discord.HTTPException:
            pass  # Already dismissed


class RoomModal(discord.ui.Modal):
    """Asks for a name and limit."""

    def __init__(self, panel, title, name, limit):
        super().__init__(title=title, timeout=PANEL_TIMEOUT)
        self.panel = panel
        self.name_input = discord.ui.TextInput(
            label="Channel name", default=name, min_length=1, max_length=100
        )
        self.limit_input = discord.ui.TextInput(
            label=f"User limit ({TEMPVC_MIN}-{TEMPVC_MAX})", default=str(limit), max_length=2
        )
        self.add_item(self.name_input)
        self.add_item(self.limit_input)

    async def on_submit(self, interaction):
        if self.panel.is_finished():
            raise ValueError("This panel has expired. Run `/tempvc` again.")

        name = self.name_input.value.strip()
        limit = self.limit_input.value.strip()
        if not name:
            raise ValueError("The channel name can't be empty.")
        if not limit.isdecimal() or not TEMPVC_MIN <= int(limit) <= TEMPVC_MAX:
            raise ValueError(f"The user limit must be a number between {TEMPVC_MIN} and {TEMPVC_MAX}.")

        self.panel.last_interaction = interaction
        await self.panel.apply_details(interaction, name, int(limit))

    async def on_error(self, interaction, error):
        await report_panel_error(interaction, error)


class TempVCSetupView(TempVCPanel):
    """Creates a VC."""

    def __init__(self, limit=4):
        super().__init__()
        self.limit = limit
        self.custom_name = None
        self.creating = False
        self.update_select()

    @property
    def name(self):
        return self.custom_name or default_vc_name(self.limit)

    def update_select(self):
        self.size_select.placeholder = f"Custom size: {self.limit} people"
        self.size_select.options = [
            discord.SelectOption(
                label=f"{size} people", value=str(size), emoji=emoji,
                description=description, default=size == self.limit
            )
            for size, emoji, description in TEMPVC_SIZES
        ]

    def build_embed(self):
        embed = discord.Embed(
            title="🎤 Create a temporary voice channel",
            description="Pick a size, customize it if you like, then press **Create**.",
            color=discord.Color.blurple()
        )
        embed.add_field(name="Name", value=discord.utils.escape_markdown(self.name), inline=True)
        embed.add_field(name="User limit", value=f"👥 {self.limit}", inline=True)
        embed.set_footer(text="Empty channels are deleted automatically after 5 minutes.")
        return embed

    async def apply_details(self, interaction, name, limit):
        # Keep the automatic name if only the limit changed
        if name != self.name:
            self.custom_name = name
        self.limit = limit
        self.update_select()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(options=[discord.SelectOption(label="Loading")], row=0)
    async def size_select(self, interaction, select):
        self.limit = int(select.values[0])
        self.update_select()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Create", emoji="✅", style=discord.ButtonStyle.success, row=1)
    async def create_button(self, interaction, button):
        await interaction.response.defer()
        if self.creating:  # Ignore double clicks
            return
        self.creating = True
        try:
            channel = await create_temp_vc(interaction.guild, interaction.user, self.name, self.limit)
        except Exception:
            self.creating = False
            raise

        self.stop()
        view = TempVCControlView(channel)
        view.last_interaction = interaction
        await interaction.edit_original_response(embed=view.build_embed(channel), view=view)

    @discord.ui.button(label="Customize", emoji="✏️", style=discord.ButtonStyle.secondary, row=1)
    async def customize_button(self, interaction, button):
        await interaction.response.send_modal(
            RoomModal(self, "Customize your channel", self.name, self.limit)
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
    async def cancel_button(self, interaction, button):
        self.stop()
        embed = discord.Embed(title="Cancelled", description="No channel was created.", color=discord.Color.greyple())
        await interaction.response.edit_message(embed=embed, view=None)


class TempVCControlView(TempVCPanel):
    """Manages an existing VC."""

    def __init__(self, channel):
        super().__init__()
        self.channel_id = channel.id
        self.add_item(discord.ui.Button(label="Open channel", emoji="🔊", url=channel.jump_url, row=0))
        self.update_lock_button()

    @property
    def locked(self):
        return temp_vcs.get(str(self.channel_id), {}).get("locked", False)

    def update_lock_button(self):
        self.lock_button.label = "Unlock" if self.locked else "Lock"
        self.lock_button.emoji = "🔓" if self.locked else "🔒"

    def get_channel(self, interaction):
        channel = interaction.guild.get_channel(self.channel_id)
        if not channel or str(self.channel_id) not in temp_vcs:
            raise ValueError("That voice channel no longer exists. Run `/tempvc` to make a new one.")
        return channel

    def build_embed(self, channel):
        embed = discord.Embed(
            title="🎤 Your voice channel is ready",
            description=f"Join here: {channel.mention}",
            color=discord.Color.orange() if self.locked else discord.Color.green()
        )
        embed.add_field(name="Name", value=discord.utils.escape_markdown(channel.name), inline=True)
        embed.add_field(name="User limit", value=f"👥 {channel.user_limit}", inline=True)
        embed.add_field(name="Access", value="🔒 Locked" if self.locked else "🔓 Open", inline=True)
        embed.set_footer(
            text="Run /tempvc any time to get this panel back.\n"
                 "Empty channels are deleted automatically after 5 minutes."
        )
        return embed

    async def apply_details(self, interaction, name, limit):
        channel = self.get_channel(interaction)
        await interaction.response.defer()

        # Separate edits, so a slow rename doesn't block the limit
        if limit != channel.user_limit:
            channel = await edit_vc(channel, user_limit=limit)
        if name != channel.name:
            try:
                channel = await edit_vc(channel, name=name)
            except asyncio.TimeoutError:
                await interaction.followup.send(
                    embed=error_embed("Discord only allows 2 renames every 10 minutes. Please try again later."),
                    ephemeral=True
                )
        await interaction.edit_original_response(embed=self.build_embed(channel), view=self)

    @discord.ui.button(label="Edit", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def edit_button(self, interaction, button):
        channel = self.get_channel(interaction)
        await interaction.response.send_modal(
            RoomModal(self, "Edit your channel", channel.name, channel.user_limit)
        )

    @discord.ui.button(label="Lock", emoji="🔒", style=discord.ButtonStyle.secondary, row=0)
    async def lock_button(self, interaction, button):
        channel = self.get_channel(interaction)
        await interaction.response.defer()
        lock = not self.locked

        if lock:
            overwrites = dict(channel.overwrites)
            # The category's allowed roles would bypass the lock
            for target, overwrite in overwrites.items():
                if overwrite.connect:
                    overwrite.connect = False
            overwrites.setdefault(interaction.guild.default_role, discord.PermissionOverwrite()).connect = False
            # The bot needs Connect; people inside may rejoin
            for member in {interaction.guild.me, interaction.user, *channel.members}:
                overwrites.setdefault(member, discord.PermissionOverwrite()).connect = True
            channel = await edit_vc(channel, overwrites=overwrites)
        else:
            channel = await edit_vc(channel, sync_permissions=True)  # Back to the category's

        if str(channel.id) in temp_vcs:
            temp_vcs[str(channel.id)]["locked"] = lock
            save_vc_data(temp_vcs)
        self.update_lock_button()
        await interaction.edit_original_response(embed=self.build_embed(channel), view=self)

    @discord.ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, row=0)
    async def delete_button(self, interaction, button):
        channel = self.get_channel(interaction)
        await interaction.response.defer()
        await channel.delete()
        temp_vcs.pop(str(channel.id), None)
        save_vc_data(temp_vcs)

        self.stop()
        embed = discord.Embed(
            title="🗑️ Channel deleted",
            description="Run `/tempvc` to make a new one.",
            color=discord.Color.greyple()
        )
        await interaction.edit_original_response(embed=embed, view=None)

    @discord.ui.button(label="Create another", emoji="➕", style=discord.ButtonStyle.secondary, row=1)
    async def another_button(self, interaction, button):
        self.stop()
        view = TempVCSetupView()
        view.last_interaction = interaction
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


@bot.tree.command(name="tempvc", description="Create or manage your temporary voice channel🎤")
@app_commands.guild_only()
@app_commands.describe(limit="Optional: start with this user limit (2-99)")
async def vc(interaction: discord.Interaction, limit: app_commands.Range[int, TEMPVC_MIN, TEMPVC_MAX] = None):
    if interaction.guild_id not in ALLOWED_SERVER_IDS:
        await send_error(interaction, "This command can only be used in the allowed servers.")
        return

    # Show their VC, unless they asked for a new one with a limit
    channel = find_owned_vc(interaction.guild, interaction.user.id) if limit is None else None
    if channel:
        view = TempVCControlView(channel)
        embed = view.build_embed(channel)
    else:
        view = TempVCSetupView(limit or 4)
        embed = view.build_embed()

    view.last_interaction = interaction
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


EMPTY_LIMIT = 300  # Seconds empty before deletion
empty_since = {}  # VC ID -> when it became empty


@tasks.loop(minutes=1)
async def cleanup_task():
    for vc_id, data in list(temp_vcs.items()):
        guild = bot.get_guild(data["guild_id"])
        if not guild or guild.unavailable:
            continue

        channel = guild.get_channel(int(vc_id))
        if channel and channel.members:
            empty_since.pop(vc_id, None)
            continue

        if channel:
            if time.monotonic() - empty_since.setdefault(vc_id, time.monotonic()) < EMPTY_LIMIT:
                continue
            try:
                await channel.delete()
            except discord.NotFound:
                pass  # Already deleted
            except discord.HTTPException as e:
                print(f"Could not delete temp VC {vc_id}: {e}")
                continue  # Try again later

        empty_since.pop(vc_id, None)
        temp_vcs.pop(vc_id, None)
        save_vc_data(temp_vcs)
