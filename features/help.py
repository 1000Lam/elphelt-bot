"""/help and !help."""
import discord

from core import ALLOWED_USERS, bot, user_embed

HELP_SECTIONS = {
    "🎵 Music": {
        "play": "Play a song by name, YouTube link or SoundCloud link",
        "music": "Show the player and queue, with buttons to control them",
    },
    "🎤 Voice channels": {
        "tempvc": "Create or manage your own temporary voice channel",
    },
    "⭐ Levels": {
        "rank": "See your level, XP and today's salary",
        "levels": "See the 10 highest levels in the server",
        "salary": "Claim yesterday's pay, based on your level and activity",
    },
    "🪙 Coins": {
        "daily": "Claim free coins every 24 hours",
        "balance": "Check your coins and dailies",
        "leaderboard": "See the 10 richest users",
        "achievement": "See your achievements and claim their roles",
    },
    "🎲 Games": {
        "blackjack": "Bet coins on a game of blackjack",
        "blackjackstats": "See your wins, losses and profit",
        "slots": "Spin the slot machine once, even while an auto spin is running",
        "autospin": "Spin many times in the background, or check on your auto spin",
        "captain": "Unlock 14 days of Captain mode with a pirate token",
        "fishingtrip": "Fish for hours in the background, sell your catch and upgrade your gear",
        "stocks": "View, buy and sell stocks",
    },
}
command_ids = {}  # Name -> ID, filled in at startup


def build_help_embed(user):
    embed = user_embed(user, "📖 Help", "Click a command to use it.\nNew here? Start with your free coins from "
                       f"{command_mention('daily')}.")
    for title, entries in HELP_SECTIONS.items():
        lines = [f"{command_mention(name)}  ·  {text}" for name, text in entries.items()]
        embed.add_field(name=title, value="\n".join(lines), inline=False)
    embed.add_field(
        name="⌨️ Text shortcuts",
        value="`!stockbuy <number or name> <amount>`\n`!stocksell <number or name> <amount>`\n"
              "The amount can be a number, `half` or `max`.",
        inline=False
    )
    if user.id in ALLOWED_USERS:
        embed.add_field(name="🛡️ Admin", value="`!say <text>`  ·  Make the bot say something", inline=False)
    return embed


def command_mention(name):
    """Clickable command, or plain text without its ID."""
    return f"</{name}:{command_ids[name]}>" if name in command_ids else f"`/{name}`"


@bot.tree.command(name="help", description="See everything I can do 📖")
async def help_slash(interaction: discord.Interaction):
    await interaction.response.send_message(embed=build_help_embed(interaction.user), ephemeral=True)


@bot.command(name="help")
async def help_text(ctx):
    await ctx.send(embed=build_help_embed(ctx.author))
