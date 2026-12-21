"""Settings, the bot itself and helpers shared by every feature."""
import json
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
ALLOWED_SERVER_IDS = env_ids("ALLOWED_SERVER_ID")  # Servers with /tempvc
ALLOWED_USERS = env_ids("ALLOWED_USERS")  # Can use !say

# Only the events the bot needs
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.typing = False
bot = commands.Bot(command_prefix="!", intents=intents, max_messages=None, help_command=None)


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_json(path, data):
    """Save through a temporary file, so a crash can't corrupt it."""
    temp_path = f"{path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
    os.replace(temp_path, path)


def fmt(num): return f"{num:,}"


def progress_bar(value, goal, length=10):
    filled = max(0, min(length, int(length * value / goal)))
    return "▰" * filled + "▱" * (length - filled)


def user_embed(user, title, description=None, color=None):
    """Embed with the user's name and avatar on top."""
    embed = discord.Embed(title=title, description=description, color=color or discord.Color.blurple())
    embed.set_author(name=user.display_name, icon_url=user.display_avatar.url)
    return embed


def error_embed(text):
    return discord.Embed(description=f"❌ {text}", color=discord.Color.red())


async def send_error(interaction, text):
    """Show an error only to the user."""
    if interaction.response.is_done():
        await interaction.followup.send(embed=error_embed(text), ephemeral=True)
    else:
        await interaction.response.send_message(embed=error_embed(text), ephemeral=True)


async def report_error(interaction, error):
    """Show a ValueError's message, and log anything else."""
    if isinstance(error, ValueError):
        await send_error(interaction, str(error))
    else:
        traceback.print_exception(error)
        await send_error(interaction, "Something went wrong. Please try again.")


def ranking_lines(entries):
    """Top 10 lines with medals, from (user, text) pairs."""
    medals = ["🥇", "🥈", "🥉"]
    return "\n".join(
        f"{medals[i] if i < 3 else f'`#{i + 1}`'} **{discord.utils.escape_markdown(user.display_name)}**  ·  {text}"
        for i, (user, text) in enumerate(entries[:10])
    )


def can_hear(member):
    """Whether this is a person in voice and not deafened."""
    return bool(not member.bot and member.voice and not member.voice.self_deaf and not member.voice.deaf)
