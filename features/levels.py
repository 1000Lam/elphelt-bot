"""XP from chatting and voice, /rank, /levels and /salary. Only in the allowed servers."""
import time
from datetime import datetime, timedelta

import discord
from discord import app_commands
from discord.ext import tasks

from core import (
    ALLOWED_SERVER_IDS, UTC_PLUS_7, allowed_voice_channels, bot, can_hear, check_allowed_server, fmt, progress_bar,
    quietly, ranking_lines, ranking_position, send_error, user_embed
)
from database import db, transaction
from features.economy import get_coins, update_balance

MESSAGE_XP = 15  # First message after a break
MESSAGE_XP_BONUS = 2  # Added each time you keep chatting
MESSAGE_XP_MAX = 25
MESSAGE_XP_COOLDOWN = 60  # Seconds between messages that earn XP
CHAT_BREAK = 300  # Seconds of silence that reset the bonus
VOICE_XP = 10  # Per minute with someone else
SALARY_BASE = 500
SALARY_PER_LEVEL = 100
SALARY_FULL_XP = 300  # Daily XP for the full salary

chat_activity = {}  # User ID -> (time, XP) of their last message that earned XP


def activity_day(days_ago=0):
    return (datetime.now(UTC_PLUS_7) - timedelta(days=days_ago)).date().isoformat()


def next_payday():
    """Next midnight, when today's salary can be claimed."""
    tomorrow = datetime.now(UTC_PLUS_7) + timedelta(days=1)
    return int(tomorrow.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def level_progress(xp):
    """Total XP -> (level, XP into it, XP needed for the next)."""
    level = 0
    while xp >= (needed := 5 * level ** 2 + 50 * level + 100):
        xp -= needed
        level += 1
    return level, xp, needed


def get_xp(user_id):
    row = db.execute("SELECT xp FROM levels WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else 0


def get_activity(user_id, day):
    """(XP earned that day, whether its salary was claimed)."""
    row = db.execute(
        "SELECT xp, claimed FROM activity WHERE user_id = ? AND day = ?", (user_id, day)
    ).fetchone()
    return (row[0], bool(row[1])) if row else (0, False)


def add_xp(user_ids, amount):
    """Give XP. Returns {user ID: new level} for level-ups."""
    level_ups = {}
    day = activity_day()
    with transaction():
        for user_id in user_ids:
            old_xp = get_xp(user_id)
            db.execute(
                "INSERT INTO levels VALUES (?, ?) ON CONFLICT (user_id) DO UPDATE SET xp = xp + excluded.xp",
                (user_id, amount)
            )
            db.execute(
                "INSERT INTO activity (user_id, day, xp) VALUES (?, ?, ?) "
                "ON CONFLICT (user_id, day) DO UPDATE SET xp = xp + excluded.xp",
                (user_id, day, amount)
            )
            level = level_progress(old_xp + amount)[0]
            if level > level_progress(old_xp)[0]:
                level_ups[user_id] = level
    return level_ups


def full_salary(level):
    return SALARY_BASE + SALARY_PER_LEVEL * level


def salary_for(level, day_xp):
    return full_salary(level) * min(day_xp, SALARY_FULL_XP) // SALARY_FULL_XP


async def announce_level_up(channel, member, level):
    embed = user_embed(
        member, f"🎉 Level {level}!",
        f"{member.mention} can now earn up to 🪙 **{fmt(full_salary(level))}** a day with `/salary`.",
        discord.Color.gold()
    )
    await quietly(channel.send(embed=embed))  # Fails if not allowed to talk here


def next_message_xp(user_id, now):
    """XP for a message: grows while they keep chatting, 0 on cooldown."""
    last_time, last_xp = chat_activity.get(user_id, (None, 0))
    if last_time is None or now - last_time > CHAT_BREAK:
        xp = MESSAGE_XP
    elif now - last_time < MESSAGE_XP_COOLDOWN:
        return 0
    else:
        xp = min(MESSAGE_XP_MAX, last_xp + MESSAGE_XP_BONUS)
    chat_activity[user_id] = (now, xp)
    return xp


async def give_message_xp(message):
    if not message.guild or message.guild.id not in ALLOWED_SERVER_IDS:
        return
    if message.webhook_id or message.content.startswith("!"):
        return
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return  # Joins, boosts and so on

    xp = next_message_xp(message.author.id, time.monotonic())
    if not xp:
        return
    for level in add_xp([message.author.id], xp).values():
        await announce_level_up(message.channel, message.author, level)


def active_voice_members(channel):
    """Members earning voice XP, if there are at least two."""
    members = [member for member in channel.members if can_hear(member)]
    return members if len(members) > 1 else []


@tasks.loop(minutes=1)
async def voice_xp_task():
    for channel in allowed_voice_channels():
        members = {member.id: member for member in active_voice_members(channel)}
        for user_id, level in add_xp(members, VOICE_XP).items():
            await announce_level_up(channel, members[user_id], level)

    with transaction():  # Old days are no longer claimable
        db.execute("DELETE FROM activity WHERE day < ?", (activity_day(7),))


def level_ranking(guild):
    """(member, XP) for this server, highest first."""
    rows = db.execute("SELECT user_id, xp FROM levels ORDER BY xp DESC, user_id")
    return [(member, xp) for user_id, xp in rows if (member := guild.get_member(user_id))]


@bot.tree.command(name="rank", description="See your level, XP and today's salary ⭐")
@app_commands.describe(member="Optional: see someone else's level")
@app_commands.guild_only()
async def rank(interaction: discord.Interaction, member: discord.Member = None):
    if not await check_allowed_server(interaction):
        return

    member = member or interaction.user
    if member.bot:
        await send_error(interaction, "Bots don't earn XP.")
        return

    level, level_xp, needed = level_progress(get_xp(member.id))
    position = ranking_position([user for user, _ in level_ranking(interaction.guild)], member.id)
    embed = user_embed(
        member, f"⭐ Level {level}",
        f"{progress_bar(level_xp, needed)} **{fmt(level_xp)} / {fmt(needed)}** XP to level {level + 1}",
        discord.Color.gold()
    )
    embed.add_field(name="🏅 Server rank", value=f"#{position}" if position else "Not ranked yet", inline=True)
    embed.add_field(name="💼 Full salary", value=f"🪙 {fmt(full_salary(level))} a day", inline=True)

    if member.id == interaction.user.id:  # Pay is private
        today_xp = get_activity(member.id, activity_day())[0]
        embed.add_field(
            name="📅 Today's salary so far",
            value=f"{progress_bar(today_xp, SALARY_FULL_XP)} 🪙 **{fmt(salary_for(level, today_xp))}**"
                  f"  ·  {fmt(today_xp)} / {SALARY_FULL_XP} XP\nYou can claim it <t:{next_payday()}:R>.",
            inline=False
        )
        yesterday_xp, claimed = get_activity(member.id, activity_day(1))
        if yesterday_xp and not claimed:
            embed.add_field(
                name="💰 Yesterday's salary is ready",
                value=f"Claim 🪙 **{fmt(salary_for(level, yesterday_xp))}** with `/salary` before <t:{next_payday()}:t>.",
                inline=False
            )
    embed.set_footer(text="Earn XP by chatting and by being in voice with others")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="levels", description="View the 10 highest levels in this server 🌟")
@app_commands.guild_only()
async def levels(interaction: discord.Interaction):
    if not await check_allowed_server(interaction):
        return

    ranking = level_ranking(interaction.guild)
    entries = [(member, f"Level {level_progress(xp)[0]}  ·  {fmt(xp)} XP") for member, xp in ranking[:10]]
    embed = discord.Embed(
        title="🌟 Highest levels",
        description=ranking_lines(entries) or "Nobody has XP yet. Start chatting or join a voice channel with a friend!",
        color=discord.Color.gold()
    )
    position = ranking_position([member for member, _ in ranking], interaction.user.id)
    if position:
        embed.set_footer(text=f"You are #{position} at level {level_progress(ranking[position - 1][1])[0]}")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="salary", description="Claim yesterday's salary, based on your level and activity 💼")
@app_commands.guild_only()
async def salary(interaction: discord.Interaction):
    if not await check_allowed_server(interaction):
        return

    user_id = interaction.user.id
    yesterday = activity_day(1)
    day_xp, claimed = get_activity(user_id, yesterday)
    level = level_progress(get_xp(user_id))[0]

    if claimed or not day_xp:
        today_xp = get_activity(user_id, activity_day())[0]
        embed = user_embed(
            interaction.user,
            "⏳ Already claimed" if claimed else "💼 No salary to claim",
            ("" if claimed else "You didn't earn any XP yesterday. Chat or join a voice channel with others to get paid.\n")
            + f"Today you've earned 🪙 **{fmt(salary_for(level, today_xp))}** so far. Claim it <t:{next_payday()}:R>.",
            discord.Color.orange()
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return

    pay = salary_for(level, day_xp)
    with transaction():  # Undone if paying fails
        db.execute("UPDATE activity SET claimed = 1 WHERE user_id = ? AND day = ?", (user_id, yesterday))
        update_balance(user_id, coins=pay)

    embed = user_embed(
        interaction.user, "💼 Salary claimed!",
        f"**Yesterday's activity**\n{progress_bar(day_xp, SALARY_FULL_XP)} {fmt(day_xp)} / {SALARY_FULL_XP} XP",
        discord.Color.green()
    )
    embed.add_field(name="You received", value=f"🪙 +{fmt(pay)}", inline=True)
    embed.add_field(name=f"Level {level} full salary", value=f"🪙 {fmt(full_salary(level))}", inline=True)
    embed.add_field(name="New balance", value=f"🪙 {fmt(get_coins(user_id))}", inline=True)
    await interaction.response.send_message(embed=embed)
