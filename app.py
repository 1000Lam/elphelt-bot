"""Elphelt bot. Run this file to start it."""
import importlib
import importlib.util
import threading
import traceback

import discord
from discord.ext import commands

import voice_fix
from core import ALLOWED_USERS, TOKEN, bot, error_embed, report_error
# Importing a feature adds its commands
from features import achievements, blackjack, economy, fishing, help, levels, music, slots, stocks, tempvc

voice_fix.apply()  # Must run before joining a voice channel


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
    if isinstance(error, commands.CommandNotFound):
        return
    traceback.print_exception(error)
    await ctx.send(embed=error_embed("Something went wrong. Please try again."))


@bot.tree.error
async def on_app_command_error(interaction, error):
    await report_error(interaction, error)


@bot.event
async def setup_hook():  # Runs once; on_ready runs again after reconnecting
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


@bot.event
async def on_ready():
    print(f"✅ Logged in as {bot.user}")
    for task in (tempvc.cleanup_task, levels.voice_xp_task, stocks.stock_task, slots.captain_role_task):
        if not task.is_running():
            task.start()
    print("✅ Stock is stonking")
    await slots.resume_runs()
    activity = discord.Activity(type=discord.ActivityType.watching, name="GUILTY GEAR STRIVE: DUAL RULERS")
    await bot.change_presence(status=discord.Status.online, activity=activity)
    print("✅ Now Watching GUILTY GEAR STRIVE: DUAL RULERS")


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("❌ BOT_TOKEN is missing in .env.")
    bot.run(TOKEN)
