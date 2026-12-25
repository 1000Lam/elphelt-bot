"""Elphelt bot. Run this file to start it."""
import asyncio
import importlib
import importlib.util
import threading
import traceback

import aiohttp
import discord
from discord.ext import commands

import voice_fix
from core import ALLOWED_USERS, TOKEN, bot, error_embed, report_error
# Importing a feature adds its commands
from features import achievements, blackjack, economy, fishing, help, levels, music, slots, status, stocks, tempvc

voice_fix.apply()  # Must run before joining a voice channel
RETRY_DELAY = 5  # Seconds between tries when Discord can't be reached on startup


def wait_for_internet():
    """Repeat failed requests until the bot has logged in. After that, discord.py reconnects by itself."""
    request = bot.http.request

    async def patient_request(*args, **kwargs):
        waiting = False
        while True:
            try:
                result = await request(*args, **kwargs)
            except (OSError, aiohttp.ClientError, asyncio.TimeoutError, discord.DiscordServerError) as error:
                if not waiting:
                    print(f"⏳ Can't reach Discord yet, trying again every {RETRY_DELAY} seconds: {error}")
                waiting = True
                await asyncio.sleep(RETRY_DELAY)
            else:
                if waiting:
                    print("✅ Reached Discord")
                return result

    bot.http.request = patient_request


@bot.event
async def on_message(message):
    if message.author.bot:
        return
    await levels.give_message_xp(message)

    command, *rest = message.content.split(maxsplit=1) or [""]
    if command != "!say":
        await bot.process_commands(message)
        return

    if message.author.id not in ALLOWED_USERS:
        await message.channel.send(
            message.author.mention, embed=error_embed("You are not allowed to use this command."), delete_after=5
        )
        return

    if rest:
        if message.guild and message.channel.permissions_for(message.guild.me).manage_messages:
            await message.delete()
        await message.channel.send(rest[0])


@bot.event
async def on_voice_state_update(member, before, after):
    if after.channel:
        tempvc.empty_since.pop(str(after.channel.id), None)  # Restart the countdown to delete it
    music.check_music_channel(member.guild, kicked=member == member.guild.me and not after.channel)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, (commands.CommandNotFound, commands.CheckFailure)):
        return  # Unknown, or a hidden command used by someone else
    traceback.print_exception(error)
    await ctx.send(embed=error_embed("Something went wrong. Please try again."))


@bot.tree.error
async def on_app_command_error(interaction, error):
    await report_error(interaction, error)


@bot.event
async def setup_hook():  # Runs once; on_ready runs again after reconnecting
    blackjack.refund_interrupted_games()
    if importlib.util.find_spec("skyfusion_link"):  # Optional private module
        try:
            await bot.load_extension("skyfusion_link")
        except commands.ExtensionError as error:
            traceback.print_exception(error)
    music.music_cache_task.start()
    if not music.missing_music_parts():
        threading.Thread(target=importlib.import_module, args=("yt_dlp",), daemon=True).start()  # Faster first /play
    help.command_ids.update({command.name: command.id for command in await bot.tree.sync()})
    print("✅ Slash commands synced")
    del bot.http.request  # Back to normal, see wait_for_internet()


@bot.event
async def on_ready():
    print(f"✅ Logged in as {bot.user}")
    for task in (tempvc.cleanup_task, levels.voice_xp_task, stocks.stock_task, slots.captain_role_task,
                 fishing.fishing_task, status.status_task):
        if not task.is_running():
            task.start()
    print("✅ Stock is stonking")
    await slots.resume_runs()


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("❌ BOT_TOKEN is missing in .env.")
    wait_for_internet()
    bot.run(TOKEN)
