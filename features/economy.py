"""Coins: wallets, /daily, /balance and /leaderboard."""
import threading
import time

import discord

from core import bot, fmt, load_json, ranking_lines, save_json, user_embed

WALLET_FILE = "wallets.json"
LASTCLAIM_FILE = "lastclaim.json"
START_COINS = 2500
wallet_lock = threading.Lock()


def load_wallets():
    wallets = load_json(WALLET_FILE)
    for wallet in wallets.values():  # Fill in missing currencies
        wallet.setdefault("coins", START_COINS)
        wallet.setdefault("dailes", 0)
    return wallets


def get_balance(user_id):
    wallet = load_wallets().get(str(user_id), {"coins": START_COINS, "dailes": 0})
    return wallet["coins"], wallet["dailes"]


def update_balance(user_id, coins=0, dailes=0):
    """Add coins or dailies. Returns False if they can't afford it."""
    with wallet_lock:
        wallets = load_wallets()
        wallet = wallets.setdefault(str(user_id), {"coins": START_COINS, "dailes": 0})
        if wallet["coins"] + coins < 0:
            return False

        wallet["coins"] += coins
        wallet["dailes"] += dailes
        save_json(WALLET_FILE, wallets)
        return True


DAILY_COINS = 1000
DAILY_DAILES = 1
DAILY_COOLDOWN = 86400  # 24 hours


@bot.tree.command(name="daily", description="Claim your daily reward! ✨")
async def daily(interaction: discord.Interaction):
    user_id = str(interaction.user.id)
    now = time.time()
    claims = load_json(LASTCLAIM_FILE)
    next_claim = int(claims.get(user_id, 0) + DAILY_COOLDOWN)

    if now < next_claim:
        await interaction.response.send_message(embed=user_embed(
            interaction.user, "⏳ Already claimed",
            f"Your next reward is ready <t:{next_claim}:R>.", discord.Color.orange()
        ), ephemeral=True)
        return

    claims[user_id] = now
    save_json(LASTCLAIM_FILE, claims)
    update_balance(user_id, coins=DAILY_COINS, dailes=DAILY_DAILES)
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
    embed.set_footer(text="Earn more with /daily, /salary, /blackjack and /stocks")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="leaderboard", description="View the top 10 richest users.🤑")
async def leaderboard(interaction: discord.Interaction):
    ranking = []
    for user_id, data in sorted(load_wallets().items(), key=lambda x: x[1]["coins"], reverse=True):
        user = bot.get_user(int(user_id))
        if user:  # Skips people who left
            ranking.append((user, data["coins"]))

    embed = discord.Embed(
        title="🏆 Richest players",
        description=ranking_lines([(user, f"🪙 {fmt(coins)}") for user, coins in ranking])
        or "Nobody is here yet. Claim your first coins with `/daily`!",
        color=discord.Color.gold()
    )
    for i, (user, coins) in enumerate(ranking):
        if user.id == interaction.user.id:
            embed.set_footer(text=f"You are #{i + 1} with {fmt(coins)} coins")
    await interaction.response.send_message(embed=embed)
