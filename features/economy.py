"""Coins: wallets, /daily, /balance and /leaderboard."""
import time

import discord

from core import admin_only, bot, error_embed, fmt, ranking_lines, ranking_position, user_embed
from database import db, transaction

START_COINS = 2500
MAX_COINS = 10 ** 18  # The database can't hold much more


def get_wallet(user_id):
    """A user's row, or the starting values."""
    row = db.execute("SELECT * FROM wallets WHERE user_id = ?", (int(user_id),)).fetchone()
    return dict(row) if row else {
        "user_id": int(user_id), "coins": START_COINS, "dailes": 0, "pirate_tokens": 0, "captain_until": 0,
        "last_daily": 0,
    }


def save_wallet(wallet):
    with transaction():
        db.execute(
            "INSERT OR REPLACE INTO wallets (user_id, coins, dailes, pirate_tokens, captain_until, last_daily) "
            "VALUES (:user_id, :coins, :dailes, :pirate_tokens, :captain_until, :last_daily)", wallet
        )


def richest_wallets():
    return db.execute("SELECT * FROM wallets ORDER BY coins DESC, user_id").fetchall()


def get_balance(user_id):
    wallet = get_wallet(user_id)
    return wallet["coins"], wallet["dailes"]


def get_coins(user_id):
    return get_wallet(user_id)["coins"]


def not_enough_coins(user_id):
    """Error text for a bet they can't afford."""
    return f"You don't have enough coins! Your balance: 🪙 {fmt(get_coins(user_id))}"


def get_pirate_tokens(user_id):
    return get_wallet(user_id)["pirate_tokens"]


def captain_until(user_id):
    """Clock time when Captain mode ends, or 0."""
    return get_wallet(user_id)["captain_until"]


def is_captain(user_id):
    return captain_until(user_id) > time.time()


def unlock_captain(user_id, seconds):
    """Spend a pirate token on Captain mode. Returns False if they can't."""
    with transaction():
        wallet = get_wallet(user_id)
        if wallet["pirate_tokens"] < 1 or wallet["captain_until"] > time.time():
            return False

        wallet["pirate_tokens"] -= 1
        wallet["captain_until"] = int(time.time() + seconds)
        save_wallet(wallet)
        return True


def reset_pirate(user_id):
    """Remove a user's pirate tokens and Captain mode, for testing."""
    with transaction():
        save_wallet({**get_wallet(user_id), "pirate_tokens": 0, "captain_until": 0})


def update_balance(user_id, coins=0, dailes=0, pirate_tokens=0):
    """Add coins, dailies or pirate tokens. Returns False if they can't afford it."""
    with transaction():
        wallet = get_wallet(user_id)
        if wallet["coins"] + coins < 0:
            return False

        wallet["coins"] = min(wallet["coins"] + coins, MAX_COINS)
        wallet["dailes"] += dailes
        wallet["pirate_tokens"] += pirate_tokens
        save_wallet(wallet)
        return True


DAILY_COINS = 1000
DAILY_DAILES = 1
DAILY_COOLDOWN = 86400  # 24 hours


@bot.tree.command(name="daily", description="Claim your daily reward! ✨")
async def daily(interaction: discord.Interaction):
    user_id = interaction.user.id
    now = time.time()
    next_claim = int(get_wallet(user_id)["last_daily"] + DAILY_COOLDOWN)

    if now < next_claim:
        await interaction.response.send_message(embed=user_embed(
            interaction.user, "⏳ Already claimed",
            f"Your next reward is ready <t:{next_claim}:R>.", discord.Color.orange()
        ), ephemeral=True)
        return

    with transaction():
        update_balance(user_id, coins=DAILY_COINS, dailes=DAILY_DAILES)
        save_wallet({**get_wallet(user_id), "last_daily": now})
    coins, dailes = get_balance(user_id)

    embed = user_embed(
        interaction.user, "🎁 Daily reward claimed!",
        f"Come back <t:{int(now + DAILY_COOLDOWN)}:R> for the next one.", discord.Color.green()
    )
    embed.add_field(name="You received", value=f"🪙 Coins: +{fmt(DAILY_COINS)}\n🎟️ Dailies: +{DAILY_DAILES}", inline=True)
    embed.add_field(name="New balance", value=f"🪙 Coins: {fmt(coins)}\n🎟️ Dailies: {fmt(dailes)}", inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="balance", description="Check your current balance.💰")
async def balance(interaction: discord.Interaction):
    coins, dailes = get_balance(interaction.user.id)
    embed = user_embed(interaction.user, "💳 Balance", color=discord.Color.gold())
    embed.add_field(name="🪙 Coins", value=f"**{fmt(coins)}**", inline=True)
    embed.add_field(name="🎟️ Dailies", value=f"**{fmt(dailes)}**", inline=True)
    tokens = get_pirate_tokens(interaction.user.id)
    if tokens:
        embed.add_field(name="🏴‍☠️ Pirate tokens", value=f"**{fmt(tokens)}**", inline=True)
    embed.set_footer(text="Earn more with /daily, /salary, /blackjack, /slots, /fishingtrip and /stocks")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="leaderboard", description="View the top 10 richest users.🤑")
async def leaderboard(interaction: discord.Interaction):
    ranking = []
    for wallet in richest_wallets():
        user = bot.get_user(wallet["user_id"])
        if user:  # Skips people who left
            ranking.append((user, wallet["coins"], "☠️ " if wallet["captain_until"] > time.time() else ""))

    embed = discord.Embed(
        title="🏆 Richest players",
        description=ranking_lines([(user, f"{badge}🪙 {fmt(coins)}") for user, coins, badge in ranking])
        or "Nobody is here yet. Claim your first coins with `/daily`!",
        color=discord.Color.gold()
    )
    position = ranking_position([user for user, _, _ in ranking], interaction.user.id)
    if position:
        embed.set_footer(text=f"You are #{position} with {fmt(ranking[position - 1][1])} coins")
    await interaction.response.send_message(embed=embed)


@bot.command(name="forcecoin")
@admin_only()
async def forcecoin(ctx, *, text: str = ""):
    """Hidden: !forcecoin <amount> [@user] adds coins, or removes them if the amount is negative."""
    user = ctx.message.mentions[0] if ctx.message.mentions else ctx.author
    try:
        amount = int(text.split()[0].replace(",", ""))
    except (IndexError, ValueError):
        await ctx.send(embed=error_embed("Use `!forcecoin <amount> [@user]`. A negative amount removes coins."))
        return
    if not update_balance(user.id, coins=amount):
        await ctx.send(embed=error_embed(f"They only have 🪙 {fmt(get_coins(user.id))}."))
        return

    print(f"{ctx.author} changed the coins of {user} by {amount}.")
    embed = user_embed(user, "🪙 Coins changed", f"**{amount:+,}**", discord.Color.green())
    embed.add_field(name="New balance", value=f"🪙 {fmt(get_coins(user.id))}")
    await ctx.send(embed=embed)
