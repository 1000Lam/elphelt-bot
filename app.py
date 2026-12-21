import asyncio
import importlib
import importlib.util
import json
import os
import random
import shutil
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

import voice_fix


# ---------- Settings (.env) ----------
load_dotenv()
voice_fix.apply()  # Must run before joining a voice channel


def env_ids(name):
    """Read a comma-separated list of Discord IDs from .env."""
    try:
        ids = {int(part) for part in os.getenv(name, "").split(",") if part.strip()}
    except ValueError:
        ids = set()
    if not ids:
        raise SystemExit(f"❌ {name} is missing or invalid in .env. Use IDs separated by commas, without quotes.")
    return ids


TOKEN = os.getenv("BOT_TOKEN")
CATEGORY_IDS = env_ids("CATEGORY_ID")  # Categories where temp VCs are created (one per server)
ALLOWED_SERVER_IDS = env_ids("ALLOWED_SERVER_ID")  # Servers where /tempvc can be used
ALLOWED_USERS = env_ids("ALLOWED_USERS")  # Users who can use !say

WALLET_FILE = "wallets.json"
BJSTATS_FILE = "blackjack_stats.json"
DATA_FILE = "temp_vc_data.json"
LASTCLAIM_FILE = "lastclaim.json"
STOCKS_FILE = "stock_prices.json"
PORTFOLIO_FILE = "portfolio.json"
PERSISTENT_VC_NAME = "╰-₊˚ʚ-♡"

UTC_PLUS_7 = timezone(timedelta(hours=7))

# Only what the bot uses. Status and typing updates are frequent in big servers, so they are left out
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.typing = False
bot = commands.Bot(command_prefix="!", intents=intents, max_messages=None)  # Old messages are never looked up


# ---------- Shared helpers ----------
def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_json(path, data):
    """Write to a temporary file first, so a crash can't leave a half-written save file."""
    temp_path = f"{path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
    os.replace(temp_path, path)


def fmt(num): return f"{num:,}"


def progress_bar(value, goal, length=10):
    filled = max(0, min(length, int(length * value / goal)))
    return "▰" * filled + "▱" * (length - filled)


def user_embed(user, title, description=None, color=None):
    """Embed in the bot's common style, with the user's name and avatar on top."""
    embed = discord.Embed(title=title, description=description, color=color or discord.Color.blurple())
    embed.set_author(name=user.display_name, icon_url=user.display_avatar.url)
    return embed


def error_embed(text):
    return discord.Embed(description=f"❌ {text}", color=discord.Color.red())


async def send_error(interaction, text):
    """Privately show an error, whether or not the interaction was already answered."""
    if interaction.response.is_done():
        await interaction.followup.send(embed=error_embed(text), ephemeral=True)
    else:
        await interaction.response.send_message(embed=error_embed(text), ephemeral=True)


# ---------- Wallets ----------
START_COINS = 2500
wallet_lock = threading.Lock()


def load_wallets():
    wallets = load_json(WALLET_FILE)
    for wallet in wallets.values():  # Ensure all users have both currency types
        wallet.setdefault("coins", START_COINS)
        wallet.setdefault("dailes", 0)
    return wallets


def get_balance(user_id):
    wallet = load_wallets().get(str(user_id), {"coins": START_COINS, "dailes": 0})
    return wallet["coins"], wallet["dailes"]


def update_balance(user_id, coins=0, dailes=0):
    """Add to a user's balance. Returns False if they can't afford it."""
    with wallet_lock:  # Prevents issues when multiple updates happen at once
        wallets = load_wallets()
        wallet = wallets.setdefault(str(user_id), {"coins": START_COINS, "dailes": 0})
        if wallet["coins"] + coins < 0:
            return False

        wallet["coins"] += coins
        wallet["dailes"] += dailes
        save_json(WALLET_FILE, wallets)
        return True


# ---------- Blackjack data ----------
blackjack_stats = load_json(BJSTATS_FILE)

card = {
    f"{rank}{suit}": value
    for rank, value in {
        "A": 11, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7,
        "8": 8, "9": 9, "10": 10, "J": 10, "Q": 10, "K": 10,
    }.items()
    for suit in ("♠️", "♥️", "♦️", "♣️")
}


def empty_stats():
    return {'wins': 0, 'losses': 0, 'ties': 0, 'money_won': 0, 'money_lost': 0, 'history': []}


def record_blackjack_stats(user_id, bet, result, profit):
    """Track wins, losses, money won/lost, and the last 5 games."""
    stats = blackjack_stats.setdefault(str(user_id), empty_stats())

    if result == "win":
        stats['wins'] += 1
        stats['money_won'] += profit
        stats['history'].append("W")
    elif result == "loss":
        stats['losses'] += 1
        stats['money_lost'] += bet
        stats['history'].append("L")
    elif result == "tie":
        stats['ties'] += 1
        stats['history'].append("T")

    stats['history'] = stats['history'][-5:]
    save_json(BJSTATS_FILE, blackjack_stats)


def draw_card():
    return random.choice(list(card.items()))


def hand_total(hand):
    """Best total for a hand, counting aces as 1 instead of 11 when needed to avoid busting."""
    total = sum(value for _, value in hand)
    aces = sum(1 for name, _ in hand if name.startswith("A"))
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


# ---------- Stock data ----------
DEFAULT_STOCKS = {
    "Valiant coins": 100,
    "$ol badman": 900,
    "19 inches of Venom": 2000,
    "Blessed tokens": 450,
}


def load_stock_prices():
    stock_prices = load_json(STOCKS_FILE)
    for stock, price in DEFAULT_STOCKS.items():
        stock_prices.setdefault(stock, {"price": price, "previous_price": price})
    return stock_prices


def update_stock_prices():
    stock_prices = load_stock_prices()

    for data in stock_prices.values():
        previous_price = data["price"]
        trend = data.get("trend", random.choice([-1, 1]))  # Assign a trend if none exists

        # Random fluctuation within a range, influenced by trend
        price_change = random.randint(-60, 70) * trend

        # Momentum effect (slightly favor previous price movement)
        if data.get("previous_change", 0) > 0:
            price_change += random.randint(0, 10)
        elif data.get("previous_change", 0) < 0:
            price_change -= random.randint(0, 10)

        data["previous_price"] = previous_price
        data["price"] = max(1, previous_price + price_change)  # Never drop below 1
        data["previous_change"] = price_change
        data["trend"] = trend if random.random() > 0.1 else -trend  # Occasionally reverse trend

    save_json(STOCKS_FILE, stock_prices)


@tasks.loop(minutes=1)
async def stock_task():
    update_stock_prices()


# ---------- Temp VC data ----------
temp_vcs = load_json(DATA_FILE)


def save_vc_data(data):
    save_json(DATA_FILE, data)


# ---------- /tempvc ----------
TEMPVC_MIN = 2
TEMPVC_MAX = 99
PANEL_TIMEOUT = 600  # Seconds without a click before a panel expires (Discord's own limit is 15 minutes)
TEMPVC_SIZES = [
    (2, "🪑", "Just the two of us"),
    (4, "🪑", "Small private group"),
    (6, "🎉", "Party"),
    (10, "🎉", "Big party"),
    (25, "👔", "Venue"),
    (50, "👔", "Large venue"),
    (99, "👔", "Everyone's invited"),
]


def default_vc_name(limit):
    if limit <= 4:
        return "︰🪑 | 𝐏𝐫𝐢𝐯𝐚𝐭𝐞"
    if limit <= 10:
        return "︰🎉 | 𝐏𝐚𝐫𝐭𝐲"
    return "︰👔 | 𝐕𝐞𝐧𝐮𝐞"


def find_owned_vc(guild, user_id):
    """Return the newest temp VC this user created that still exists, or None."""
    for vc_id, data in reversed(list(temp_vcs.items())):
        if data.get("owner_id") == user_id and data["guild_id"] == guild.id:
            channel = guild.get_channel(int(vc_id))
            if channel:
                return channel
    return None


async def refresh_persistent_vc(guild, category):
    """Recreate the decorative locked VC so it stays below the temp VCs."""
    for channel in category.voice_channels:
        if channel.name == PERSISTENT_VC_NAME:
            await channel.delete()
            break

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True,  # Everyone can see it
            connect=False       # No one can join
        )
    }
    await guild.create_voice_channel(PERSISTENT_VC_NAME, category=category, overwrites=overwrites)


async def create_temp_vc(guild, owner, name, limit):
    category = discord.utils.find(lambda c: c.id in CATEGORY_IDS, guild.categories)
    if not category:
        raise ValueError("No voice category is set up for this server. Please tell an admin to add it to the bot's `CATEGORY_ID`.")

    channel = await guild.create_voice_channel(name, category=category, user_limit=limit)

    # Save right away so cleanup still finds the VC if a later step fails
    temp_vcs[str(channel.id)] = {
        "created_at": datetime.now(UTC_PLUS_7).isoformat(),
        "guild_id": guild.id,
        "owner_id": owner.id,
        "locked": False,
    }
    save_vc_data(temp_vcs)

    try:
        await refresh_persistent_vc(guild, category)
    except discord.HTTPException as e:
        print(f"Could not refresh the persistent VC: {e}")
    return channel


async def edit_vc(channel, **changes):
    # discord.py silently waits out rate limits (minutes for renames), so give up early instead
    return await asyncio.wait_for(channel.edit(**changes), timeout=10) or channel


async def report_panel_error(interaction, error):
    if isinstance(error, ValueError):
        text = str(error)
    elif isinstance(error, discord.Forbidden):
        text = "I don't have permission to do that. I need Manage Channels, Manage Roles and Connect."
    elif isinstance(error, discord.NotFound):
        text = "That voice channel no longer exists. Run `/tempvc` to make a new one."
    elif isinstance(error, asyncio.TimeoutError):
        text = "Discord is rate limiting me. Please try again in a few minutes."
    else:
        print(f"/tempvc error: {error!r}")
        text = "Something went wrong. Please try again."

    await send_error(interaction, text)


class TempVCPanel(discord.ui.View):
    """Shared behaviour of the setup and control panels."""

    def __init__(self):
        super().__init__(timeout=PANEL_TIMEOUT)
        self.last_interaction = None  # Newest interaction, needed to edit the message on timeout

    async def interaction_check(self, interaction):
        self.last_interaction = interaction
        return True

    async def on_error(self, interaction, error, item):
        await report_panel_error(interaction, error)

    async def on_timeout(self):
        embed = discord.Embed(
            title="⌛ Panel expired",
            description="Run `/tempvc` again to open a new one. Your voice channel is not affected.",
            color=discord.Color.greyple()
        )
        try:
            await self.last_interaction.edit_original_response(embed=embed, view=None)
        except discord.HTTPException:
            pass  # The user already dismissed the message


class RoomModal(discord.ui.Modal):
    """Asks for a name and limit, then passes them to the panel that opened it."""

    def __init__(self, panel, title, name, limit):
        super().__init__(title=title, timeout=PANEL_TIMEOUT)
        self.panel = panel
        self.name_input = discord.ui.TextInput(
            label="Channel name", default=name, min_length=1, max_length=100
        )
        self.limit_input = discord.ui.TextInput(
            label=f"User limit ({TEMPVC_MIN}-{TEMPVC_MAX})", default=str(limit), max_length=2
        )
        self.add_item(self.name_input)
        self.add_item(self.limit_input)

    async def on_submit(self, interaction):
        if self.panel.is_finished():
            raise ValueError("This panel has expired. Run `/tempvc` again.")

        name = self.name_input.value.strip()
        limit = self.limit_input.value.strip()
        if not name:
            raise ValueError("The channel name can't be empty.")
        if not limit.isdecimal() or not TEMPVC_MIN <= int(limit) <= TEMPVC_MAX:
            raise ValueError(f"The user limit must be a number between {TEMPVC_MIN} and {TEMPVC_MAX}.")

        self.panel.last_interaction = interaction
        await self.panel.apply_details(interaction, name, int(limit))

    async def on_error(self, interaction, error):
        await report_panel_error(interaction, error)


class TempVCSetupView(TempVCPanel):
    """First panel: pick a size and name, then create the VC."""

    def __init__(self, limit=4):
        super().__init__()
        self.limit = limit
        self.custom_name = None
        self.creating = False
        self.update_select()

    @property
    def name(self):
        return self.custom_name or default_vc_name(self.limit)

    def update_select(self):
        self.size_select.placeholder = f"Custom size: {self.limit} people"
        self.size_select.options = [
            discord.SelectOption(
                label=f"{size} people", value=str(size), emoji=emoji,
                description=description, default=size == self.limit
            )
            for size, emoji, description in TEMPVC_SIZES
        ]

    def build_embed(self):
        embed = discord.Embed(
            title="🎤 Create a temporary voice channel",
            description="Pick a size, customize it if you like, then press **Create**.",
            color=discord.Color.blurple()
        )
        embed.add_field(name="Name", value=discord.utils.escape_markdown(self.name), inline=True)
        embed.add_field(name="User limit", value=f"👥 {self.limit}", inline=True)
        embed.set_footer(text="Empty channels are deleted automatically after 5 minutes.")
        return embed

    async def apply_details(self, interaction, name, limit):
        # Keep the automatic name if the user only changed the limit
        if name != self.name:
            self.custom_name = name
        self.limit = limit
        self.update_select()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(options=[discord.SelectOption(label="Loading")], row=0)
    async def size_select(self, interaction, select):
        self.limit = int(select.values[0])
        self.update_select()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Create", emoji="✅", style=discord.ButtonStyle.success, row=1)
    async def create_button(self, interaction, button):
        await interaction.response.defer()
        if self.creating:  # Ignore double clicks
            return
        self.creating = True
        try:
            channel = await create_temp_vc(interaction.guild, interaction.user, self.name, self.limit)
        except Exception:
            self.creating = False  # Let the user try again
            raise

        self.stop()
        view = TempVCControlView(channel)
        view.last_interaction = interaction
        await interaction.edit_original_response(embed=view.build_embed(channel), view=view)

    @discord.ui.button(label="Customize", emoji="✏️", style=discord.ButtonStyle.secondary, row=1)
    async def customize_button(self, interaction, button):
        await interaction.response.send_modal(
            RoomModal(self, "Customize your channel", self.name, self.limit)
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
    async def cancel_button(self, interaction, button):
        self.stop()
        embed = discord.Embed(title="Cancelled", description="No channel was created.", color=discord.Color.greyple())
        await interaction.response.edit_message(embed=embed, view=None)


class TempVCControlView(TempVCPanel):
    """Second panel: manage a VC that already exists."""

    def __init__(self, channel):
        super().__init__()
        self.channel_id = channel.id
        self.add_item(discord.ui.Button(label="Open channel", emoji="🔊", url=channel.jump_url, row=0))
        self.update_lock_button()

    @property
    def locked(self):
        return temp_vcs.get(str(self.channel_id), {}).get("locked", False)

    def update_lock_button(self):
        self.lock_button.label = "Unlock" if self.locked else "Lock"
        self.lock_button.emoji = "🔓" if self.locked else "🔒"

    def get_channel(self, interaction):
        channel = interaction.guild.get_channel(self.channel_id)
        if not channel or str(self.channel_id) not in temp_vcs:
            raise ValueError("That voice channel no longer exists. Run `/tempvc` to make a new one.")
        return channel

    def build_embed(self, channel):
        embed = discord.Embed(
            title="🎤 Your voice channel is ready",
            description=f"Join here: {channel.mention}",
            color=discord.Color.orange() if self.locked else discord.Color.green()
        )
        embed.add_field(name="Name", value=discord.utils.escape_markdown(channel.name), inline=True)
        embed.add_field(name="User limit", value=f"👥 {channel.user_limit}", inline=True)
        embed.add_field(name="Access", value="🔒 Locked" if self.locked else "🔓 Open", inline=True)
        embed.set_footer(
            text="Run /tempvc any time to get this panel back.\n"
                 "Empty channels are deleted automatically after 5 minutes."
        )
        return embed

    async def apply_details(self, interaction, name, limit):
        channel = self.get_channel(interaction)
        await interaction.response.defer()

        # Separate edits, so a rate-limited rename doesn't block the limit change
        if limit != channel.user_limit:
            channel = await edit_vc(channel, user_limit=limit)
        if name != channel.name:
            try:
                channel = await edit_vc(channel, name=name)
            except asyncio.TimeoutError:
                await interaction.followup.send(
                    embed=error_embed("Discord only allows 2 renames every 10 minutes. Please try again later."),
                    ephemeral=True
                )
        await interaction.edit_original_response(embed=self.build_embed(channel), view=self)

    @discord.ui.button(label="Edit", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def edit_button(self, interaction, button):
        channel = self.get_channel(interaction)
        await interaction.response.send_modal(
            RoomModal(self, "Edit your channel", channel.name, channel.user_limit)
        )

    @discord.ui.button(label="Lock", emoji="🔒", style=discord.ButtonStyle.secondary, row=0)
    async def lock_button(self, interaction, button):
        channel = self.get_channel(interaction)
        await interaction.response.defer()
        lock = not self.locked

        if lock:
            overwrites = dict(channel.overwrites)
            # Roles allowed by the category would bypass the lock, so block those too
            for target, overwrite in overwrites.items():
                if overwrite.connect:
                    overwrite.connect = False
            overwrites.setdefault(interaction.guild.default_role, discord.PermissionOverwrite()).connect = False
            # The bot needs Connect to keep managing the VC; people already inside may rejoin
            for member in {interaction.guild.me, interaction.user, *channel.members}:
                overwrites.setdefault(member, discord.PermissionOverwrite()).connect = True
            channel = await edit_vc(channel, overwrites=overwrites)
        else:
            channel = await edit_vc(channel, sync_permissions=True)  # Back to the category's permissions

        if str(channel.id) in temp_vcs:
            temp_vcs[str(channel.id)]["locked"] = lock
            save_vc_data(temp_vcs)
        self.update_lock_button()
        await interaction.edit_original_response(embed=self.build_embed(channel), view=self)

    @discord.ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, row=0)
    async def delete_button(self, interaction, button):
        channel = self.get_channel(interaction)
        await interaction.response.defer()
        await channel.delete()
        temp_vcs.pop(str(channel.id), None)
        save_vc_data(temp_vcs)

        self.stop()
        embed = discord.Embed(
            title="🗑️ Channel deleted",
            description="Run `/tempvc` to make a new one.",
            color=discord.Color.greyple()
        )
        await interaction.edit_original_response(embed=embed, view=None)

    @discord.ui.button(label="Create another", emoji="➕", style=discord.ButtonStyle.secondary, row=1)
    async def another_button(self, interaction, button):
        self.stop()
        view = TempVCSetupView()
        view.last_interaction = interaction
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


@bot.tree.command(name="tempvc", description="Create or manage your temporary voice channel🎤")
@app_commands.guild_only()
@app_commands.describe(limit="Optional: start with this user limit (2-99)")
async def vc(interaction: discord.Interaction, limit: app_commands.Range[int, TEMPVC_MIN, TEMPVC_MAX] = None):
    # Ensure command is used in the correct server
    if interaction.guild_id not in ALLOWED_SERVER_IDS:
        await send_error(interaction, "This command can only be used in the allowed servers.")
        return

    # Show the controls if the user already has a VC, unless they asked for a new one with a limit
    channel = find_owned_vc(interaction.guild, interaction.user.id) if limit is None else None
    if channel:
        view = TempVCControlView(channel)
        embed = view.build_embed(channel)
    else:
        view = TempVCSetupView(limit or 4)
        embed = view.build_embed()

    view.last_interaction = interaction
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


EMPTY_LIMIT = 300  # Seconds a temp VC may stay empty before it is deleted
empty_since = {}  # VC ID -> when cleanup first saw it empty


@bot.event
async def on_voice_state_update(member, before, after):
    if after.channel:
        empty_since.pop(str(after.channel.id), None)  # Someone joined, restart the countdown
    check_music_channel(member.guild, kicked=member == member.guild.me and not after.channel)


@tasks.loop(minutes=1)
async def cleanup_task():
    for vc_id, data in list(temp_vcs.items()):
        guild = bot.get_guild(data["guild_id"])
        if not guild or guild.unavailable:
            continue

        channel = guild.get_channel(int(vc_id))
        if channel and channel.members:
            empty_since.pop(vc_id, None)
            continue

        if channel:
            if time.monotonic() - empty_since.setdefault(vc_id, time.monotonic()) < EMPTY_LIMIT:
                continue
            try:
                await channel.delete()
            except discord.NotFound:
                pass  # Already deleted, e.g. with the panel's Delete button
            except discord.HTTPException as e:
                print(f"Could not delete temp VC {vc_id}: {e}")
                continue  # Try again next minute

        # Deleted just now, or by hand earlier
        empty_since.pop(vc_id, None)
        temp_vcs.pop(vc_id, None)
        save_vc_data(temp_vcs)


# ---------- Blackjack ----------
CARD_BACK = "🎴"
CARD_DELAY = 0.8  # Seconds between animation steps (Discord allows about 5 edits per 5 seconds)
TURN_TIMEOUT = 30  # Seconds to choose before standing automatically


class BlackjackView(discord.ui.View):
    """Hit and Stand buttons for one turn. After wait(), `move` is None if time ran out."""

    def __init__(self, player_id):
        super().__init__(timeout=TURN_TIMEOUT)
        self.player_id = player_id
        self.move = None

    async def interaction_check(self, interaction):
        if interaction.user.id == self.player_id:
            return True
        await send_error(interaction, "This isn't your game. Start your own with `/blackjack`.")
        return False

    def disable(self):
        self.stop()
        for item in self.children:
            item.disabled = True

    async def choose(self, interaction, move):
        if self.move is None:  # Ignore double clicks
            self.move = move
            self.stop()
        await interaction.response.defer()

    @discord.ui.button(label="Hit", emoji="🃏", style=discord.ButtonStyle.success)
    async def hit_button(self, interaction, button):
        await self.choose(interaction, "hit")

    @discord.ui.button(label="Stand", emoji="✋", style=discord.ButtonStyle.danger)
    async def stand_button(self, interaction, button):
        await self.choose(interaction, "stand")


class BlackjackGame:
    """One game. The bet must already be deducted from the player's balance."""

    def __init__(self, interaction, bet):
        self.interaction = interaction
        self.user = interaction.user
        self.bet = bet
        self.settled = False
        self.message = None
        self.view = BlackjackView(self.user.id)
        self.view.disable()  # Shown greyed out while the cards are dealt
        self.user_hand = [draw_card(), draw_card()]
        self.dealer_hand = [draw_card(), draw_card()]

        self.embed = user_embed(self.user, "🎰 Blackjack", color=discord.Color.gold())
        self.embed.add_field(name="🃏 Your hand", value=CARD_BACK, inline=False)
        self.embed.add_field(name="🤵 Dealer's hand", value=CARD_BACK, inline=False)
        self.embed.add_field(name="💰 Bet", value=f"🪙 {fmt(bet)}", inline=True)

    def draw_table(self, user_shown, dealer_shown, user_backs=0, dealer_backs=0):
        """Show the first cards of each hand face up, followed by some face-down cards."""
        for index, name, hand, shown, backs in (
            (0, "🃏 Your hand", self.user_hand, user_shown, user_backs),
            (1, "🤵 Dealer's hand", self.dealer_hand, dealer_shown, dealer_backs),
        ):
            cards = "  ".join([c[0] for c in hand[:shown]] + [CARD_BACK] * backs)
            total = f"  →  **{hand_total(hand[:shown])}**" if shown else ""
            self.embed.set_field_at(index, name=name, value=cards + total, inline=False)

    async def animate(self, text):
        """Show the current table, then pause for suspense."""
        self.embed.description = f"*{text}*"
        if self.message:
            await self.message.edit(embed=self.embed, view=self.view)
        else:
            self.message = await self.interaction.followup.send(embed=self.embed, view=self.view, wait=True)
        await asyncio.sleep(CARD_DELAY)

    def settle(self, result):
        """Pay out and record the game. Called before the reveal, so an interrupted animation can't lose coins."""
        blackjack_profit = self.bet * 3 // 2  # 3:2 payout
        payout, self.profit = {
            "blackjack": (self.bet + blackjack_profit, blackjack_profit),
            "win": (self.bet * 2, self.bet),
            "tie": (self.bet, 0),
            "loss": (0, -self.bet),
        }[result]
        self.settled = True
        self.result = result
        update_balance(self.user.id, payout)
        record_blackjack_stats(self.user.id, self.bet, "win" if result == "blackjack" else result, self.profit)
        self.new_balance = get_balance(self.user.id)[0]

    async def finish(self, text):
        self.embed.color = {
            "loss": discord.Color.red(), "tie": discord.Color.blue()
        }.get(self.result, discord.Color.green())
        self.embed.description = f"**{text}**"
        self.embed.add_field(name="📊 Result", value=f"🪙 {self.profit:+,}", inline=True)
        self.embed.add_field(name="💳 Balance", value=f"🪙 {fmt(self.new_balance)}", inline=True)
        await self.message.edit(embed=self.embed, view=None)

    async def play(self):
        user_blackjack = hand_total(self.user_hand) == 21
        dealer_blackjack = hand_total(self.dealer_hand) == 21
        if user_blackjack or dealer_blackjack:
            self.settle("tie" if user_blackjack and dealer_blackjack else "blackjack" if user_blackjack else "loss")

        # Deal the cards: everything face down, then flip the first cards, then your second
        self.draw_table(0, 0, user_backs=2, dealer_backs=2)
        await self.animate("🎴 Dealing the cards...")
        self.draw_table(1, 1, user_backs=1, dealer_backs=1)
        await self.animate("🎴 Flipping the first cards...")
        self.draw_table(2, 1, dealer_backs=1)

        if self.settled:  # Someone has Blackjack, so the game ends right away
            await self.animate("👀 The dealer checks the hidden card...")
            self.draw_table(2, 2)
            await self.finish({
                "blackjack": "🎉 Blackjack! You win!",
                "loss": "🔥 The dealer has Blackjack! You lose. 😭",
                "tie": "🤝 Both have Blackjack! It's a tie, your bet is returned.",
            }[self.result])
            return

        while True:
            self.view = BlackjackView(self.user.id)
            self.embed.description = "**Your turn!** Hit or stand?"
            self.embed.set_footer(text=f"You stand automatically after {TURN_TIMEOUT} seconds.")
            await self.message.edit(embed=self.embed, view=self.view)
            await self.view.wait()
            move = self.view.move
            self.view.disable()
            self.embed.remove_footer()

            if move != "hit":
                await self.stand(timed_out=move is None)
                return

            self.user_hand.append(draw_card())
            busted = hand_total(self.user_hand) > 21
            if busted:
                self.settle("loss")
            self.draw_table(len(self.user_hand) - 1, 1, user_backs=1, dealer_backs=1)
            await self.animate("🎴 You draw a card...")
            self.draw_table(len(self.user_hand), 1, dealer_backs=1)
            if busted:
                await self.finish("💥 You busted! Dealer wins.")
                return

    async def stand(self, timed_out):
        while hand_total(self.dealer_hand) < 17:
            self.dealer_hand.append(draw_card())

        user_total = hand_total(self.user_hand)
        dealer_total = hand_total(self.dealer_hand)
        if dealer_total > 21 or user_total > dealer_total:
            self.settle("win")
        elif user_total < dealer_total:
            self.settle("loss")
        else:
            self.settle("tie")

        # Flip the hidden card, then reveal each card the dealer draws
        user_cards = len(self.user_hand)
        if timed_out:
            self.embed.set_footer(text="⏳ Time ran out, so you stood automatically.")
        await self.animate("🥁 The dealer flips the hidden card...")
        for shown in range(2, len(self.dealer_hand)):
            self.draw_table(user_cards, shown, dealer_backs=1)
            await self.animate("🎴 The dealer draws another card...")
        self.draw_table(user_cards, len(self.dealer_hand))
        await self.animate("🥁 And the result is...")

        if self.result == "win":
            text = "💥 Dealer busted! You win! 🎉" if dealer_total > 21 else "🎉 You win!"
        elif self.result == "loss":
            text = "😜 Dealer wins. Better luck next time!"
        else:
            text = "🤝 It's a tie! Your bet is returned."
        await self.finish(text)


@bot.tree.command(name="blackjack", description="Play blackjack with me! 🎰")
@app_commands.describe(bet="How many coins to bet")
@app_commands.guild_only()
async def blackjack(interaction: discord.Interaction, bet: int):
    user_id = interaction.user.id
    if bet <= 0:
        await send_error(interaction, "Your bet must be greater than 0!")
        return
    if not update_balance(user_id, -bet):  # Deduct bet from balance
        await send_error(interaction, f"You don't have enough coins! Your balance: 🪙 {fmt(get_balance(user_id)[0])}")
        return

    game = BlackjackGame(interaction, bet)
    try:
        await interaction.response.defer()
        await game.play()
    except Exception:
        traceback.print_exc()
        if not game.settled:
            update_balance(user_id, bet)
            await send_error(interaction, f"The game was interrupted. Your bet of 🪙 {fmt(bet)} has been returned.")


@bot.tree.command(name="blackjackstats", description="View your blackjack statistics 📊")
async def blackjackstats(interaction: discord.Interaction):
    stats = blackjack_stats.get(str(interaction.user.id), empty_stats())
    total_games = stats['wins'] + stats['losses'] + stats['ties']
    if not total_games:
        await interaction.response.send_message(embed=user_embed(
            interaction.user, "📊 Blackjack stats", "No games yet. Try your luck with `/blackjack`!"
        ))
        return

    profit = stats['money_won'] - stats['money_lost']
    history = " ".join({"W": "🟢", "L": "🔴", "T": "🔵"}[game] for game in stats['history'])

    embed = user_embed(
        interaction.user, "📊 Blackjack stats",
        f"**Win rate**\n{progress_bar(stats['wins'], total_games)} **{stats['wins'] / total_games:.1%}**"
        f"  ·  Games played: {fmt(total_games)}",
        discord.Color.green() if profit >= 0 else discord.Color.red()
    )
    embed.add_field(name="🏆 Wins", value=fmt(stats['wins']), inline=True)
    embed.add_field(name="💔 Losses", value=fmt(stats['losses']), inline=True)
    embed.add_field(name="🤝 Ties", value=fmt(stats['ties']), inline=True)
    embed.add_field(name="💰 Won", value=f"🪙 {fmt(stats['money_won'])}", inline=True)
    embed.add_field(name="💸 Lost", value=f"🪙 {fmt(stats['money_lost'])}", inline=True)
    embed.add_field(name="💵 Profit", value=f"🪙 {profit:+,}", inline=True)
    embed.add_field(name="📜 Last 5 games", value=history, inline=False)
    embed.set_footer(text="🟢 Win  🔴 Loss  🔵 Tie")
    await interaction.response.send_message(embed=embed)


# ---------- Economy ----------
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
    embed.set_footer(text="Earn more with /daily, /blackjack and /stocks")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="leaderboard", description="View the top 10 richest users.🤑")
async def leaderboard(interaction: discord.Interaction):
    ranking = []
    for user_id, data in sorted(load_wallets().items(), key=lambda x: x[1]["coins"], reverse=True):
        user = bot.get_user(int(user_id))
        if user:  # Skip people who left
            ranking.append((user, data["coins"]))

    medals = ["🥇", "🥈", "🥉"]
    lines = [
        f"{medals[i] if i < 3 else f'`#{i + 1}`'} **{discord.utils.escape_markdown(user.display_name)}**"
        f"  ·  🪙 {fmt(coins)}"
        for i, (user, coins) in enumerate(ranking[:10])
    ]
    embed = discord.Embed(
        title="🏆 Richest players",
        description="\n".join(lines) or "Nobody is here yet. Claim your first coins with `/daily`!",
        color=discord.Color.gold()
    )
    for i, (user, coins) in enumerate(ranking):
        if user.id == interaction.user.id:
            embed.set_footer(text=f"You are #{i + 1} with {fmt(coins)} coins")
    await interaction.response.send_message(embed=embed)


# ---------- Achievements ----------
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
    """Give the user their earned roles and move the Top 1-3 roles to the right people."""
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
    await interaction.response.defer(ephemeral=True)  # Role changes can take longer than Discord's 3 seconds
    stats = blackjack_stats.get(str(interaction.user.id), empty_stats())
    games = stats['wins'] + stats['losses'] + stats['ties']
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


# ---------- Stocks ----------
def build_stocks_embed(user):
    stock_prices = load_stock_prices()
    portfolio = load_json(PORTFOLIO_FILE).get(str(user.id), {})
    portfolio_value = sum(
        amount * stock_prices[stock]["price"] for stock, amount in portfolio.items() if stock in stock_prices
    )

    embed = user_embed(user, "📈 Stock market", "Prices change every minute.", discord.Color.gold())
    for idx, (stock, data) in enumerate(stock_prices.items(), start=1):
        change = data["price"] - data["previous_price"]
        if change:
            trend = f"{'🟢 ▲' if change > 0 else '🔴 ▼'} {change:+,} ({change / data['previous_price']:+.1%})"
        else:
            trend = "⚪ No change"
        value = f"🪙 **{fmt(data['price'])}**  ·  {trend}"
        if stock in portfolio:
            value += f"\n🎒 You own **{fmt(portfolio[stock])}**, worth 🪙 {fmt(portfolio[stock] * data['price'])}"
        embed.add_field(name=f"`{idx}` {stock}", value=value, inline=False)

    embed.add_field(name="💼 Your stocks", value=f"🪙 {fmt(portfolio_value)}", inline=True)
    embed.add_field(name="💳 Your coins", value=f"🪙 {fmt(get_balance(user.id)[0])}", inline=True)
    embed.set_footer(text="Buy: !stockbuy <number or name> <amount>\nSell: !stocksell <number or name> <amount>")
    return embed


def parse_stock_order(order, stock_prices):
    """Turn '1 5' or 'Valiant coins 5' into (stock name, amount). Raises ValueError with a message for the user."""
    stock, _, amount = order.strip().rpartition(" ")
    stock = stock.strip().strip('"')
    if not stock:
        raise ValueError("Add a stock and an amount after the command. For example, `1 5` means 5 of stock number 1.")
    if not amount.isdecimal() or len(amount) > 15 or int(amount) <= 0:
        raise ValueError("The amount must be a whole number greater than 0.")

    names = list(stock_prices)
    if stock.isdecimal() and len(stock) < 5 and 1 <= int(stock) <= len(names):
        return names[int(stock) - 1], int(amount)
    for name in names:
        if name.casefold() == stock.casefold():
            return name, int(amount)
    raise ValueError("I don't know that stock. Check the list with `/stocks`.")


def build_trade_embed(user, title, stock, amount, price, coins_change, owned):
    embed = user_embed(user, title, f"**{fmt(amount)}** × {stock}", discord.Color.green())
    embed.add_field(name="Price each", value=f"🪙 {fmt(price)}", inline=True)
    embed.add_field(name="Total", value=f"🪙 {coins_change:+,}", inline=True)
    embed.add_field(name="You now own", value=f"🎒 {fmt(owned)}", inline=True)
    embed.set_footer(text=f"Balance: {fmt(get_balance(user.id)[0])} coins")
    return embed


@bot.tree.command(name="stocks", description="View the current stock prices")
async def stocks_slash(interaction: discord.Interaction):
    await interaction.response.send_message(embed=build_stocks_embed(interaction.user))


@bot.command(name="stocks")
async def stocks(ctx):
    await ctx.send(embed=build_stocks_embed(ctx.author))


@bot.command(name="stockbuy", aliases=["sb"])
async def stockbuy(ctx, *, order: str = ""):
    stock_prices = load_stock_prices()
    try:
        stock, amount = parse_stock_order(order, stock_prices)
    except ValueError as e:
        await ctx.send(embed=error_embed(str(e)))
        return

    price = stock_prices[stock]["price"]
    total_cost = price * amount
    if not update_balance(ctx.author.id, -total_cost):
        await ctx.send(embed=error_embed(
            f"That costs 🪙 {fmt(total_cost)}, but you only have 🪙 {fmt(get_balance(ctx.author.id)[0])}."
        ))
        return

    portfolios = load_json(PORTFOLIO_FILE)
    portfolio = portfolios.setdefault(str(ctx.author.id), {})
    portfolio[stock] = portfolio.get(stock, 0) + amount
    save_json(PORTFOLIO_FILE, portfolios)

    await ctx.send(embed=build_trade_embed(
        ctx.author, "🛒 Stock bought", stock, amount, price, -total_cost, portfolio[stock]
    ))
    print(f"{ctx.author} bought {amount} of {stock} for {total_cost} coins.")


@bot.command(name="stocksell", aliases=["ss"])
async def stocksell(ctx, *, order: str = ""):
    stock_prices = load_stock_prices()
    try:
        stock, amount = parse_stock_order(order, stock_prices)
    except ValueError as e:
        await ctx.send(embed=error_embed(str(e)))
        return

    portfolios = load_json(PORTFOLIO_FILE)
    portfolio = portfolios.setdefault(str(ctx.author.id), {})
    owned = portfolio.get(stock, 0)
    if owned < amount:
        await ctx.send(embed=error_embed(f"You only own {fmt(owned)} of {stock}."))
        return

    price = stock_prices[stock]["price"]
    total_earnings = price * amount
    portfolio[stock] = owned - amount
    if not portfolio[stock]:
        del portfolio[stock]
    save_json(PORTFOLIO_FILE, portfolios)
    update_balance(ctx.author.id, total_earnings)

    await ctx.send(embed=build_trade_embed(
        ctx.author, "💸 Stock sold", stock, amount, price, total_earnings, owned - amount
    ))
    print(f"{ctx.author} sold {amount} of {stock} for {total_earnings} coins.")


# ---------- Music ----------
MUSIC_SITES = ("youtube.com", "youtu.be", "soundcloud.com")  # Only these links are opened
MAX_QUEUE = 50
MUSIC_IDLE = 180  # Seconds to wait for another song before leaving
MUSIC_ALONE = 15  # Seconds to stay when nobody is listening, because everyone left or is deafened
STREAM_MAX_AGE = 3600  # Livestream links expire, so ones that waited longer are looked up again
MAX_SONG_LENGTH = 3 * 3600  # Longest song to download, in seconds
MUSIC_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "music_cache")  # Downloaded songs
MUSIC_CACHE_LIMIT = 2 * 1024 ** 3  # 2 GB. Past this, the songs played longest ago are deleted
MUSIC_CACHE_MAX_AGE = 3 * 3600  # Seconds between clearing all downloaded songs
MUSIC_CACHE_MAX_SONGS = 100  # Having more songs than this also clears them
YTDL_OPTIONS = {
    # Good Opus audio can be sent to Discord untouched. SoundCloud's Opus is low quality, so its AAC is better
    "format": "bestaudio[acodec=opus][abr>=70]/bestaudio[acodec!=opus]/bestaudio/best",
    "noplaylist": True,
    "playlist_items": "1",
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "socket_timeout": 10,
    "outtmpl": "%(title).80B [%(extractor)s-%(id)s].%(ext)s",
    "js_runtimes": {"deno": {}, "node": {}},  # YouTube needs one of these installed
}
music_players = {}  # Guild ID -> MusicPlayer
music_lock = asyncio.Lock()  # So two /play commands can't both join at once
music_cache_cleared = None  # When the cache was last cleared, None right after starting
music_downloads = {}  # Song key -> running download, shared by everyone waiting for that song


def missing_music_parts():
    missing = [
        package for module, package in (("yt_dlp", "yt-dlp"), ("nacl", "PyNaCl"), ("davey", "davey"))
        if importlib.util.find_spec(module) is None
    ]
    return missing + ([] if shutil.which("ffmpeg") else ["FFmpeg"])


@dataclass
class Track:
    title: str
    url: str
    info: dict  # Everything yt-dlp found, needed for downloading
    duration: int | None
    thumbnail: str | None
    uploader: str
    requester: discord.Member
    fetched: float = field(default_factory=time.monotonic)

    @property
    def key(self):
        return f"[{self.info['extractor']}-{self.info['id']}]"  # Also ends the cached file's name

    @property
    def live(self):
        return bool(self.info.get("is_live"))

    @property
    def link(self):
        title = self.title if len(self.title) <= 80 else self.title[:79] + "…"
        title = discord.utils.escape_markdown(title.replace("[", "(").replace("]", ")"))
        return f"[{title}]({self.url})"

    @property
    def length(self):
        if self.live:
            return "🔴 Live"
        if not self.duration:
            return "Unknown"
        minutes, seconds = divmod(int(self.duration), 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def extract_info(target):
    """Look up a song. Slow and blocking, so run it in a thread."""
    import yt_dlp  # Imported here so the rest of the bot works without it
    with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ytdl:
        info = ytdl.extract_info(target, download=False)
    if info and "entries" in info:  # Search results
        info = next(iter(info["entries"]), None)
    return info


async def fetch_track(query, requester):
    """Find a song by link or search words. Raises ValueError with a message for the user."""
    query = query.strip()
    if "://" in query:
        host = (urlparse(query).hostname or "").lower()
        if not query.lower().startswith(("http://", "https://")) or not any(
            host == site or host.endswith("." + site) for site in MUSIC_SITES
        ):
            raise ValueError("I can only play YouTube and SoundCloud links. You can also type a song name.")
        target = query
    else:
        target = f"ytsearch1:{query}"

    try:
        info = await asyncio.wait_for(asyncio.to_thread(extract_info, target), timeout=45)
    except asyncio.TimeoutError:
        raise ValueError("That song took too long to load. Please try again.")
    except Exception as e:
        print(f"Could not load song {query!r}: {e}")
        raise ValueError("I couldn't load that song. It may be private, blocked or age-restricted.")
    if not info or not info.get("url"):
        raise ValueError("I couldn't find that song. Try different words or paste a link.")
    if not info.get("is_live") and (info.get("duration") or 0) > MAX_SONG_LENGTH:
        raise ValueError(f"That's too long. I can play songs up to {MAX_SONG_LENGTH // 3600} hours.")

    return Track(
        title=info.get("title") or "Unknown title",
        url=info.get("webpage_url") or query,
        info=info,
        duration=info.get("duration"),
        thumbnail=info.get("thumbnail"),
        uploader=info.get("uploader") or "Unknown",
        requester=requester,
    )


def cached_songs():
    """List downloaded songs, ignoring unfinished downloads and any other files in the folder."""
    os.makedirs(MUSIC_CACHE, exist_ok=True)
    return [
        file for file in os.scandir(MUSIC_CACHE)
        if file.is_file() and os.path.splitext(file.name)[0].endswith("]") and " [" in file.name
        and not file.name.endswith((".part", ".ytdl"))
    ]


def find_cached_song(key):
    for file in cached_songs():
        if os.path.splitext(file.name)[0].endswith(key):
            os.utime(file.path)  # Mark as recently played
            return file.path
    return None


def trim_music_cache(keep):
    """Delete the songs played longest ago until the cache fits its limit."""
    files = sorted(cached_songs(), key=lambda file: os.stat(file.path).st_mtime)
    total = sum(os.stat(file.path).st_size for file in files)
    for file in files:
        if total <= MUSIC_CACHE_LIMIT:
            break
        if file.path == keep:
            continue
        size = os.stat(file.path).st_size
        try:
            os.remove(file.path)
            total -= size
        except OSError:
            pass  # Playing right now


def clear_music_cache():
    """Delete all downloaded songs except those playing, up next or downloading. Leaves unrelated files alone."""
    in_use = set(music_downloads)
    for player in music_players.values():
        in_use.update(track.key for track in [player.current, *player.queue[:1]] if track)

    os.makedirs(MUSIC_CACHE, exist_ok=True)
    unfinished = [
        file for file in os.scandir(MUSIC_CACHE)
        if file.is_file() and " [" in file.name and "]." in file.name and file.name.endswith((".part", ".ytdl"))
    ]
    deleted = 0
    for file in cached_songs() + unfinished:
        if any(key in file.name for key in in_use):
            continue
        try:
            os.remove(file.path)
            deleted += 1
        except OSError:
            pass  # Still open somewhere, so it goes next time
    if deleted:
        print(f"🧹 Cleared {deleted} files from the music cache")


@tasks.loop(minutes=1)
async def music_cache_task():
    """Clear the cache when the bot starts, every few hours, and when it holds too many songs."""
    global music_cache_cleared
    now = time.monotonic()
    if (
        music_cache_cleared is None or now - music_cache_cleared >= MUSIC_CACHE_MAX_AGE
        or len(cached_songs()) > MUSIC_CACHE_MAX_SONGS
    ):
        clear_music_cache()
        music_cache_cleared = now


def download_file(track):
    """Download a song and return its path. Slow and blocking, so run it in a thread."""
    import yt_dlp
    with yt_dlp.YoutubeDL({**YTDL_OPTIONS, "paths": {"home": MUSIC_CACHE}}) as ytdl:
        try:
            ytdl.process_ie_result(dict(track.info), download=True)
        except yt_dlp.utils.DownloadError:  # The link expired or was refused, so get a new one
            ytdl.extract_info(track.url, download=True)
    path = find_cached_song(track.key)
    if path:
        trim_music_cache(keep=path)
    return path


async def get_song_file(track):
    """Return the song's file, downloading it if needed. Raises ValueError with a message for the user."""
    path = find_cached_song(track.key)
    if path and track.key not in music_downloads:
        return path

    task = music_downloads.get(track.key)
    if not task:
        task = music_downloads[track.key] = asyncio.create_task(asyncio.to_thread(download_file, track))
        task.add_done_callback(lambda _: music_downloads.pop(track.key, None))
    try:
        path = await asyncio.wait_for(asyncio.shield(task), timeout=300)
    except asyncio.TimeoutError:
        raise ValueError(f"**{track.link}** took too long to download, so I skipped it.")
    except Exception as e:
        print(f"Could not download {track.url}: {e}")
        path = None
    if not path:
        raise ValueError(f"I couldn't download **{track.link}**, so I skipped it.")
    return path


def has_audio(source):
    """Skip the file headers and check that audio follows. Blocking, so run it in a thread."""
    packet = source.read()
    while packet.startswith((b"OpusHead", b"OpusTags")):
        packet = source.read()
    return bool(packet)


class MusicPlayer:
    """Plays one server's queue until it is stopped, idle, or alone."""

    def __init__(self, guild, text_channel):
        self.guild = guild
        self.text_channel = text_channel
        self.queue = []
        self.current = None
        self.loop = False
        self.skipped = False
        self.closed = False
        self.panel = None
        self.view = MusicView(self)
        self.added = asyncio.Event()
        self.task = None
        self.prefetch_task = None
        self.alone_task = None

    @property
    def voice(self):
        return self.guild.voice_client

    def add(self, track):
        self.queue.append(track)
        self.added.set()

    def build_embed(self):
        track = self.current
        if not track:
            return discord.Embed(
                title="🎵 Nothing is playing",
                description="Add a song with `/play`.",
                color=discord.Color.greyple()
            )

        paused = bool(self.voice and self.voice.is_paused())
        embed = discord.Embed(
            title="⏸️ Paused" if paused else "🎶 Now playing",
            description=f"**{track.link}**",
            color=discord.Color.orange() if paused else discord.Color.green()
        )
        embed.add_field(name="🎤 By", value=discord.utils.escape_markdown(track.uploader), inline=True)
        embed.add_field(name="⏱️ Length", value=track.length, inline=True)
        embed.add_field(name="🔁 Loop", value="On" if self.loop else "Off", inline=True)
        if self.queue:
            lines = [f"`{i}` {t.link}  ·  {t.length}" for i, t in enumerate(self.queue[:5], start=1)]
            if len(self.queue) > 5:
                lines.append(f"...and {len(self.queue) - 5} more")
            # Drop lines from the end if long links don't fit in a field
            while len("\n".join(lines)) > 1024:
                lines.pop()
            embed.add_field(name=f"📜 Up next ({len(self.queue)})", value="\n".join(lines) or "…", inline=False)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        embed.set_footer(
            text=f"Requested by {track.requester.display_name}", icon_url=track.requester.display_avatar.url
        )
        return embed

    async def send_panel(self):
        """Post the panel at the bottom of the chat and remove the old one."""
        old, self.panel = self.panel, None
        self.view.update_buttons()
        try:
            if old:
                await old.delete()
        except discord.HTTPException:
            pass
        try:
            self.panel = await self.text_channel.send(embed=self.build_embed(), view=self.view)
        except discord.HTTPException as e:
            print(f"Could not send the music panel: {e}")

    async def refresh_panel(self):
        self.view.update_buttons()
        if self.panel:
            try:
                await self.panel.edit(embed=self.build_embed(), view=self.view)
            except discord.HTTPException:
                pass  # The panel was deleted; /music or the next song posts a new one

    async def report(self, text):
        try:
            await self.text_channel.send(embed=error_embed(text))
        except discord.HTTPException as e:
            print(f"Could not send a music message: {e}")

    async def prefetch(self):
        """Download the next song early, so there is no gap between songs."""
        if self.queue and not self.queue[0].live:
            try:
                await get_song_file(self.queue[0])
            except ValueError:
                pass  # Reported when its turn comes

    def has_listeners(self):
        """Whether anyone in the channel can hear the music. Deafened people can't."""
        return any(
            not member.bot and member.voice and not member.voice.self_deaf and not member.voice.deaf
            for member in self.voice.channel.members
        )

    async def open_source(self):
        """Prepare the current song's audio."""
        track = self.current
        # Songs that must be converted get the channel's bitrate, but never less than 128 kbps
        bitrate = min(max(self.voice.channel.bitrate // 1000, 128), 256)
        if not track.live:
            path = await get_song_file(track)
            codec, _ = await discord.FFmpegOpusAudio.probe(path)
            # Opus is what Discord uses, so it is passed on as is: no quality loss and hardly any CPU
            return discord.FFmpegOpusAudio(
                path, codec="copy" if codec == "opus" else None, bitrate=bitrate, options="-vn"
            )

        # Livestreams never end, so they are streamed instead of downloaded
        if time.monotonic() - track.fetched > STREAM_MAX_AGE:
            track = self.current = await fetch_track(track.url, track.requester)
        return discord.FFmpegOpusAudio(
            track.info["url"],
            bitrate=bitrate,
            before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
            options="-vn"
        )

    async def play_once(self):
        """Play the current song to its end. Raises ValueError with a message if it can't be played."""
        self.skipped = False
        source = await self.open_source()
        if self.skipped:  # Skipped while loading
            source.cleanup()
            return
        if not await asyncio.to_thread(has_audio, source):  # Make sure there is sound before going on air
            source.cleanup()
            raise ValueError(f"I couldn't play **{self.current.link}**, so I skipped it.")

        finished = asyncio.Event()
        event_loop = asyncio.get_running_loop()

        def after(error):  # Called from the audio thread
            if error:
                print(f"Playback error: {error}")
            event_loop.call_soon_threadsafe(finished.set)

        self.voice.play(source, after=after)
        self.prefetch_task = asyncio.create_task(self.prefetch())
        await self.send_panel()
        await finished.wait()

    async def run(self):
        reason = "Something went wrong, so I stopped the music."
        try:
            while True:
                if not self.queue:
                    self.current = None
                    self.added.clear()
                    await self.refresh_panel()
                    try:
                        await asyncio.wait_for(self.added.wait(), timeout=MUSIC_IDLE)
                    except asyncio.TimeoutError:
                        reason = "The queue is empty, so I left. Use `/play` to start again."
                        break

                self.current = self.queue.pop(0)
                while True:
                    try:
                        await self.play_once()
                    except ValueError as e:
                        await self.report(str(e))
                        break
                    if self.skipped or not self.loop:
                        break
        except Exception:
            traceback.print_exc()
        await self.close(reason)

    async def close(self, reason):
        if self.closed:
            return
        self.closed = True
        if music_players.get(self.guild.id) is self:
            del music_players[self.guild.id]
        self.queue.clear()
        self.view.stop()
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
        if self.voice:
            await self.voice.disconnect(force=True)

        embed = discord.Embed(title="👋 Music stopped", description=reason, color=discord.Color.greyple())
        if self.panel:
            try:
                await self.panel.edit(embed=embed, view=None)
            except discord.HTTPException:
                pass  # The panel was deleted


class MusicView(discord.ui.View):
    """Buttons under the player. Only people listening can use them."""

    def __init__(self, player):
        super().__init__(timeout=None)
        self.player = player

    async def interaction_check(self, interaction):
        problem = listening_problem(interaction)
        if problem:
            await send_error(interaction, problem)
        return not problem

    async def on_error(self, interaction, error, item):
        traceback.print_exception(error)
        await send_error(interaction, "Something went wrong. Please try again.")

    def update_buttons(self):
        paused = bool(self.player.voice and self.player.voice.is_paused())
        self.pause_button.label = "Resume" if paused else "Pause"
        self.pause_button.emoji = "▶️" if paused else "⏸️"
        self.pause_button.disabled = self.skip_button.disabled = self.player.current is None
        self.loop_button.style = discord.ButtonStyle.success if self.player.loop else discord.ButtonStyle.secondary
        self.shuffle_button.disabled = len(self.player.queue) < 2

    async def update(self, interaction):
        self.update_buttons()
        await interaction.response.edit_message(embed=self.player.build_embed(), view=self)

    @discord.ui.button(label="Pause", emoji="⏸️", style=discord.ButtonStyle.primary)
    async def pause_button(self, interaction, button):
        voice = self.player.voice
        if voice.is_paused():
            voice.resume()
        else:
            voice.pause()
        await self.update(interaction)

    @discord.ui.button(label="Skip", emoji="⏭️", style=discord.ButtonStyle.secondary)
    async def skip_button(self, interaction, button):
        await interaction.response.defer()
        self.player.skipped = True
        self.player.voice.stop()  # The player then moves on and posts a new panel

    @discord.ui.button(label="Loop", emoji="🔁", style=discord.ButtonStyle.secondary)
    async def loop_button(self, interaction, button):
        self.player.loop = not self.player.loop
        await self.update(interaction)

    @discord.ui.button(label="Shuffle", emoji="🔀", style=discord.ButtonStyle.secondary)
    async def shuffle_button(self, interaction, button):
        random.shuffle(self.player.queue)
        await self.update(interaction)

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction, button):
        await interaction.response.defer()
        await self.player.close(f"Stopped by {interaction.user.mention}.")


def listening_problem(interaction):
    """Explain why this user can't control the music, or return None if they can."""
    voice = interaction.guild.voice_client
    if not interaction.user.voice or not interaction.user.voice.channel:
        return "Join a voice channel first."
    if voice and voice.channel != interaction.user.voice.channel:
        return f"I'm playing in {voice.channel.mention}. Join me there!"
    return None


def check_music_channel(guild, kicked=False):
    """Start a countdown to leave when nobody is listening, and stop it when someone is again."""
    player = music_players.get(guild.id)
    if not player or player.closed:
        return
    if player.voice and not kicked and player.has_listeners():
        if player.alone_task:
            player.alone_task.cancel()
            player.alone_task = None
    elif not player.alone_task:
        player.alone_task = asyncio.create_task(leave_if_alone(player, 5 if kicked or not player.voice else MUSIC_ALONE))


async def leave_if_alone(player, delay):
    await asyncio.sleep(delay)  # Someone may come back, or I may be reconnecting
    player.alone_task = None
    if not player.voice:
        await player.close("I was disconnected from the voice channel.")
    elif not player.has_listeners():
        await player.close("Nobody was listening, so I stopped the music.")


@bot.tree.command(name="play", description="Play a song in your voice channel 🎶")
@app_commands.describe(song="A song name, or a YouTube or SoundCloud link")
@app_commands.guild_only()
async def play(interaction: discord.Interaction, song: app_commands.Range[str, 1, 300]):
    missing = missing_music_parts()
    if missing:
        await send_error(interaction, f"Music isn't set up yet. The bot owner needs to install: {', '.join(missing)}.")
        return
    problem = listening_problem(interaction)
    if problem:
        await send_error(interaction, problem)
        return

    guild = interaction.guild
    channel = interaction.user.voice.channel
    if isinstance(channel, discord.StageChannel):
        await send_error(interaction, "I can't play in stage channels. Please use a normal voice channel.")
        return
    permissions = channel.permissions_for(guild.me)
    if not permissions.connect or not permissions.speak:
        await send_error(interaction, f"I need the Connect and Speak permissions in {channel.mention}.")
        return

    await interaction.response.defer()
    try:
        track = await fetch_track(song, interaction.user)
        async with music_lock:
            player = music_players.get(guild.id)
            if player and player.voice and player.voice.channel != channel:  # Joined elsewhere while loading
                raise ValueError(f"I'm playing in {player.voice.channel.mention}. Join me there!")
            if player and len(player.queue) >= MAX_QUEUE:
                raise ValueError(f"The queue is full ({MAX_QUEUE} songs).")
            if not player:
                if guild.voice_client:  # Left over from a failed session
                    await guild.voice_client.disconnect(force=True)
                await channel.connect(timeout=20, self_deaf=True)
                player = music_players[guild.id] = MusicPlayer(guild, interaction.channel)
                player.task = asyncio.create_task(player.run())
                check_music_channel(guild)  # They may have left or be deafened already
            position = len(player.queue) + 1 if player.current or player.queue else 0
            player.add(track)
    except ValueError as e:
        await interaction.followup.send(embed=error_embed(str(e)))
        return
    except (discord.DiscordException, asyncio.TimeoutError, OSError, RuntimeError) as e:
        print(f"Could not join voice: {e!r}")
        await interaction.followup.send(embed=error_embed("I couldn't join your voice channel. Please try again."))
        return

    embed = user_embed(
        interaction.user, "➕ Added to the queue" if position else "🎵 Loading your song...",
        f"**{track.link}**", discord.Color.green()
    )
    embed.add_field(name="⏱️ Length", value=track.length, inline=True)
    if position:
        embed.add_field(name="📜 Position", value=f"#{position}", inline=True)
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    await interaction.followup.send(embed=embed)
    if position:
        await player.refresh_panel()


@bot.tree.command(name="music", description="Show the music player and queue 🎵")
@app_commands.guild_only()
async def music(interaction: discord.Interaction):
    player = music_players.get(interaction.guild_id)
    if not player:
        await send_error(interaction, "Nothing is playing. Start with `/play`!")
        return
    await interaction.response.send_message("🎵 Here's the player:", ephemeral=True)
    player.text_channel = interaction.channel
    await player.send_panel()


# ---------- Events ----------
@bot.event
async def on_message(message):
    if message.author.bot:
        return  # Ignore bot messages

    command, *rest = message.content.split(maxsplit=1) or [""]
    if command != "!say":
        await bot.process_commands(message)
        return

    if message.author.id not in ALLOWED_USERS:
        await message.channel.send(
            message.author.mention, embed=error_embed("You are not allowed to use this command."), delete_after=5
        )
        return

    if rest:  # Prevent empty messages
        if message.guild and message.channel.permissions_for(message.guild.me).manage_messages:
            await message.delete()  # Delete the original message
        await message.channel.send(rest[0])


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    traceback.print_exception(error)
    await ctx.send(embed=error_embed("Something went wrong. Please try again."))


@bot.tree.error
async def on_app_command_error(interaction, error):
    traceback.print_exception(error)
    await send_error(interaction, "Something went wrong. Please try again.")


@bot.event
async def setup_hook():  # Runs once, unlike on_ready, which runs again after reconnecting
    if importlib.util.find_spec("skyfusion_link"):  # Optional private module, not in git
        try:
            await bot.load_extension("skyfusion_link")
        except commands.ExtensionError as error:  # The bot works fine without it
            traceback.print_exception(error)
    music_cache_task.start()
    if not missing_music_parts():
        threading.Thread(target=importlib.import_module, args=("yt_dlp",), daemon=True).start()  # Faster first /play
    await bot.tree.sync()
    print("✅ Slash commands synced")


@bot.event
async def on_ready():
    print(f"✅ Logged in as {bot.user}")
    if not cleanup_task.is_running():  # Prevent multiple loops
        cleanup_task.start()
    if not stock_task.is_running():
        stock_task.start()
        print("✅ Stock is stonking")
    activity = discord.Activity(type=discord.ActivityType.watching, name="GUILTY GEAR STRIVE: DUAL RULERS")
    await bot.change_presence(status=discord.Status.online, activity=activity)
    print("✅ Now Watching GUILTY GEAR STRIVE: DUAL RULERS")


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("❌ BOT_TOKEN is missing in .env.")
    bot.run(TOKEN)
