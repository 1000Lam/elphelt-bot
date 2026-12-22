"""The bot's activity status, changed every few minutes."""
import random

import discord
from discord.ext import tasks

from core import allowed_voice_channels, bot

STATUS_MINUTES = 5
VOICE_CHANCE = 0.75  # How often to show voice chat, when people are in it

# Discord's member list hides the "Playing"/"Watching" word of a normal activity,
# so the status is sent as a custom status with the word written into the text.
FLAVOUR = [
    "Playing GUILTY GEAR -STRIVE-",
    "Watching Ramlethal take a nap",
    "Listening to Ramlethal's training tips",
]

last_name = None


def voice_people():
    """People in voice in the allowed servers, not counting the AFK channel."""
    return sum(not member.bot for channel in allowed_voice_channels() for member in channel.members)


def pick_activity(people):
    """Text for the next status. Never the same flavour status twice in a row."""
    if people and random.random() < VOICE_CHANCE:
        who = "1 person" if people == 1 else f"{people} people"
        return f"Watching {who} in voice chat 🎧"
    return random.choice([text for text in FLAVOUR if text != last_name])


@tasks.loop(minutes=STATUS_MINUTES)
async def status_task():
    global last_name
    last_name = pick_activity(voice_people())
    await bot.change_presence(status=discord.Status.online, activity=discord.CustomActivity(name=last_name))


@status_task.before_loop
async def wait_until_ready():
    await bot.wait_until_ready()
