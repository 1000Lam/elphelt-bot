"""/achievement and the roles it gives."""
import discord
from discord import app_commands

from core import bot, fmt, progress_bar, user_embed
from features.blackjack import blackjack_stats, empty_stats, games_played
from features.economy import get_balance, load_wallets

GAME_ROLES = {"Gambler": 25, "High Roller": 100}  # Blackjack games played
MONEY_ROLES = {  # Coins owned
    "Greenhorn": 250_000,
    "Millionaire": 1_000_000,
    "Billionaire": 1_000_000_000,
    "Trillionaire": 1_000_000_000_000,
}
TOP_ROLES = ["Top 1", "Top 2", "Top 3"]


async def get_or_create_role(guild, name, color):
    return discord.utils.get(guild.roles, name=name) or await guild.create_role(name=name, color=color)


async def update_achievement_roles(guild, user, earned):
    """Give earned roles and update the Top 1-3 roles."""
    for name in [*GAME_ROLES, *MONEY_ROLES]:
        role = await get_or_create_role(guild, name, discord.Color.gold())
        if name in earned and role not in user.roles:
            await user.add_roles(role)

    top_users = sorted(load_wallets().items(), key=lambda x: x[1]["coins"], reverse=True)[:3]
    for name, (top_user_id, _) in zip(TOP_ROLES, top_users):
        role = await get_or_create_role(guild, name, discord.Color.blue())
        for member in list(role.members):
            if member.id != int(top_user_id):
                await member.remove_roles(role)
        top_member = guild.get_member(int(top_user_id))
        if top_member and role not in top_member.roles:
            await top_member.add_roles(role)


@bot.tree.command(name="achievement", description="Claim your achievements! 🏆")
@app_commands.guild_only()
async def achievement(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)  # Role changes can be slow
    stats = blackjack_stats.get(str(interaction.user.id), empty_stats())
    games = games_played(stats)
    coins = get_balance(interaction.user.id)[0]

    earned = set()
    sections = []
    for title, unit, value, roles in (
        ("🎰 Blackjack games", "games", games, GAME_ROLES),
        ("💰 Fortune", "coins", coins, MONEY_ROLES),
    ):
        lines = []
        for name, goal in roles.items():
            if value >= goal:
                earned.add(name)
                lines.append(f"✅ **{name}**  ·  {fmt(goal)} {unit}")
            else:
                lines.append(f"🔒 **{name}**\n{progress_bar(value, goal)} {fmt(value)} / {fmt(goal)} {unit}")
        sections.append((title, "\n".join(lines)))

    total = len(GAME_ROLES) + len(MONEY_ROLES)
    embed = user_embed(
        interaction.user, "🏆 Achievements",
        f"{progress_bar(len(earned), total)} **{len(earned)} / {total}** unlocked", discord.Color.gold()
    )
    for title, text in sections:
        embed.add_field(name=title, value=text, inline=False)
    embed.set_footer(text="The 3 richest players also get the Top 1, Top 2 and Top 3 roles.")

    try:
        await update_achievement_roles(interaction.guild, interaction.user, earned)
    except discord.HTTPException as e:
        print(f"Could not update achievement roles: {e}")
        embed.add_field(
            name="⚠️ Some roles weren't updated",
            value="An admin needs to give me Manage Roles and move my role above the achievement roles.",
            inline=False
        )
    await interaction.followup.send(embed=embed, ephemeral=True)
