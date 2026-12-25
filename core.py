"""Settings, the bot itself and helpers shared by every feature."""
import os
import traceback
from datetime import timedelta, timezone

import discord
from discord.ext import commands
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UTC_PLUS_7 = timezone(timedelta(hours=7))

load_dotenv()


def env_ids(name):
    """Read comma-separated Discord IDs from .env."""
    try:
        ids = {int(part) for part in os.getenv(name, "").split(",") if part.strip()}
    except ValueError:
        ids = set()
    if not ids:
        raise SystemExit(f"❌ {name} is missing or invalid in .env. Use IDs separated by commas, without quotes.")
    return ids


TOKEN = os.getenv("BOT_TOKEN")
CATEGORY_IDS = env_ids("CATEGORY_ID")  # For temp VCs, one per server
ALLOWED_SERVER_IDS = env_ids("ALLOWED_SERVER_ID")  # Servers with /tempvc and levels
ALLOWED_USERS = env_ids("ALLOWED_USERS")  # Can use !say

# Only the events the bot needs
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.typing = False
bot = commands.Bot(command_prefix="!", intents=intents, max_messages=None, help_command=None)


def fmt(num): return f"{num:,}"


def progress_bar(value, goal, length=10):
    filled = max(0, min(length, int(length * value / goal)))
    return "▰" * filled + "▱" * (length - filled)


def progress_text(value, goal, unit=""):
    """Progress bar with the percent and the numbers."""
    percent = min(value * 100 // goal, 100)
    return f"{progress_bar(value, goal)}  **{percent}%**  ·  {fmt(value)} / {fmt(goal)} {unit}".rstrip()


def profit_look(profit):
    """(icon, color) for coins won or lost."""
    if profit > 0:
        return "📈", discord.Color.green()
    if profit < 0:
        return "📉", discord.Color.red()
    return "🪙", discord.Color.gold()


def user_embed(user, title, description=None, color=None):
    """Embed with the user's name and avatar on top."""
    embed = discord.Embed(title=title, description=description, color=color or discord.Color.blurple())
    embed.set_author(name=user.display_name, icon_url=user.display_avatar.url)
    return embed


def add_stats(embed, stats):
    """Add {name: value} as small boxes next to each other, skipping None."""
    for name, value in stats.items():
        if value is not None:
            embed.add_field(name=name, value=value, inline=True)


def error_embed(text):
    return discord.Embed(description=f"❌ {text}", color=discord.Color.red())


async def respond(interaction, **message):
    """Reply to the interaction, or send a follow-up if it already has a reply."""
    if interaction.response.is_done():
        await interaction.followup.send(**message)
    else:
        await interaction.response.send_message(**message)


async def send_error(interaction, text):
    """Show an error only to the user."""
    await respond(interaction, embed=error_embed(text), ephemeral=True)


async def quietly(awaitable):
    """Edit or delete a message that may be gone already, or that is too old to change."""
    try:
        return await awaitable
    except discord.HTTPException:
        return None


def admin_only():
    """For hidden ! commands: everyone else gets no reply at all."""
    return commands.check(lambda ctx: ctx.author.id in ALLOWED_USERS)


async def check_allowed_server(interaction):
    """Whether this is an allowed server. Shows an error if not."""
    if interaction.guild_id in ALLOWED_SERVER_IDS:
        return True
    await send_error(interaction, "This command can only be used in the allowed servers.")
    return False


async def report_error(interaction, error):
    """Show a ValueError's message, and log anything else."""
    if isinstance(error, ValueError):
        await send_error(interaction, str(error))
    else:
        traceback.print_exception(error)
        await send_error(interaction, "Something went wrong. Please try again.")


class BaseView(discord.ui.View):
    """Buttons that show errors to the user."""

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)


class PanelView(BaseView):
    """Buttons that disappear when nobody used them for a while."""

    def __init__(self, timeout, interaction=None):
        super().__init__(timeout=timeout)
        self.interaction = interaction  # The last one that can edit the message

    async def on_timeout(self):
        await quietly(self.interaction.edit_original_response(view=None))


async def find_channel_and_user(channel_id, user_id):
    """Get both from saved IDs. The user is a member if possible, for their server name and avatar."""
    channel = bot.get_channel(channel_id) or bot.get_partial_messageable(channel_id)
    guild = getattr(channel, "guild", None)
    user = guild and guild.get_member(user_id) or bot.get_user(user_id) or await bot.fetch_user(user_id)
    return channel, user


async def post_result(channel, user, emoji, name, embed, reminder):
    """Post a finished auto spin or trip for everyone. With a reminder, also DM them. Returns False if nobody saw it."""
    messaged = False
    if reminder:
        try:
            await user.send(f"🔔 Your {name} is done!", embed=embed)
            messaged = True
        except discord.HTTPException:  # Their DMs are closed, so ping them in the channel
            pass
    try:
        await channel.send(
            f"{emoji} {user.mention}'s {name} is done!", embed=embed,
            allowed_mentions=discord.AllowedMentions(users=reminder and not messaged)
        )
        return True
    except Exception as error:
        print(f"Could not post a finished {name}: {error!r}")
        return messaged


def ranking_embed(title, ranking, describe, viewer, empty):
    """The top 10 with medals, and the viewer's place. `ranking` has (user, value) pairs, best first."""
    medals = ["🥇", "🥈", "🥉"]
    lines = [
        f"{medals[i] if i < 3 else f'`#{i + 1}`'} **{discord.utils.escape_markdown(user.display_name)}**"
        f"{' (you)' if user.id == viewer.id else ''}  ·  {describe(value)}"
        for i, (user, value) in enumerate(ranking[:10])
    ]
    embed = discord.Embed(title=title, description="\n".join(lines) or empty, color=discord.Color.gold())
    position = ranking_position(ranking, viewer.id)
    if position and position > 10:
        embed.set_footer(text=f"You are #{position}  ·  {describe(ranking[position - 1][1])}")
    return embed


def ranking_position(ranking, user_id):
    """Their place in a ranking, starting at 1, or None."""
    return next((i for i, (user, _) in enumerate(ranking, start=1) if user.id == user_id), None)


def allowed_voice_channels():
    """Voice and stage channels in the allowed servers, without the AFK channels."""
    for guild in bot.guilds:
        if guild.id in ALLOWED_SERVER_IDS:
            for channel in [*guild.voice_channels, *guild.stage_channels]:
                if channel != guild.afk_channel:
                    yield channel


def can_hear(member):
    """Whether this is a person in voice and not deafened."""
    return bool(not member.bot and member.voice and not member.voice.self_deaf and not member.voice.deaf)
