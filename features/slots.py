"""/slots, /autospin and /captain."""
import asyncio
import random
import time
import traceback
from collections import Counter

import discord
from discord import app_commands
from discord.ext import tasks

from core import ALLOWED_USERS, bot, error_embed, fmt, progress_bar, report_error, send_error, user_embed
from database import delete_data, find_data, save_data
from features.achievements import get_or_create_role
from features.economy import (
    captain_until, get_balance, get_pirate_tokens, is_captain, reset_pirate, unlock_captain, update_balance
)
from features.help import command_mention

SYMBOLS = {  # Symbol -> (weight out of 100, payout for three)
    "🍒": (30, 6),
    "🍋": (25, 9),
    "🍇": (20, 12),
    "🔔": (13, 35),
    "💎": (8, 80),
    "7️⃣": (4, 260),
}  # Two of a kind returns the bet. Players get back 102.5% on average
WINS = {symbol * 3: payout for symbol, (_, payout) in SYMBOLS.items()}  # Name in the tally -> payout
PIRATE_FLAG = "🏴‍☠️"  # Three of these is a pirate token, and returns the bet
PIRATE_TOKEN_ODDS = 13_750_000  # Divided by the bet, so 1 in 137,500 spins at 100 coins
PIRATE_TOKEN_MAX_BET = 1000  # Higher bets don't improve the odds
PIRATE_GIF = "https://klipy.com/gifs/pirate-shop-access-discord-fake-gift"
MIN_BET = 5
DEFAULT_SPINS = 100
MAX_SPINS = 1000
CAPTAIN_MAX_SPINS = 2500
SPIN_DELAY = 1.8  # Seconds between automatic spins, so 1000 take 30 minutes
REVEAL_DELAY = 0.8  # Seconds between reels on a single spin
SKIP_SPINS = 10
CAPTAIN_SKIP_SPINS = 100
CAPTAIN_DAYS = 30
CAPTAIN_JACKPOT = 6875  # Times the bet, when a captain finds a token. That is 6,875,000 at 1000 coins
CAPTAIN_ROLE = "Slots Pirate Token"
SPIN_AGAIN_TIMEOUT = 600  # Seconds until the buttons on a single spin disappear
INTERACTION_LIFETIME = 840  # Discord only allows private replies for 15 minutes after a command or click

runs_resumed = False  # Set once the saved runs are back
slot_runs = {}  # User ID -> their current or last auto spin
forced_tokens = set()  # User IDs whose next spin finds a token, for testing


def spin_reels():
    return random.choices(list(SYMBOLS), weights=[weight for weight, _ in SYMBOLS.values()], k=3)


def token_odds(bet):
    """A spin finds a pirate token 1 in this many times."""
    return PIRATE_TOKEN_ODDS // min(bet, PIRATE_TOKEN_MAX_BET)


def spin_result(reels):
    """(name in the tally, payout) of a spin."""
    if PIRATE_FLAG in reels:
        return PIRATE_FLAG, 1
    symbol = max(reels, key=reels.count)
    count = reels.count(symbol)
    if count == 1:
        return "loss", 0
    return (symbol * 3, WINS[symbol * 3]) if count == 3 else ("pair", 1)


SAVED_FIELDS = (
    "bet", "spins", "budget", "done", "profit", "best_win", "tokens", "reels", "history", "tally",
    "jackpots", "skip_title", "skip_summary", "next_spin", "reminder", "finished",
)


class SlotRun:
    """One or more spins. Every spin is paid right away, and auto spins continue after a restart."""

    def __init__(self, user, channel, bet, spins, budget=None):
        self.user = user
        self.channel = channel
        self.bet = bet
        self.spins = spins
        self.budget = budget  # The most they can lose, or None
        self.done = 0
        self.profit = 0
        self.best_win = 0
        self.tokens = 0
        self.jackpots = 0  # Tokens found as a captain
        self.unannounced = []  # Coins won per find, or 0 for a token
        self.reels = None
        self.history = []
        self.tally = Counter()  # A name from WINS, PIRATE_FLAG, "pair" or "loss" -> times
        self.skip_title = self.skip_summary = None  # Results of the last skip
        self.next_spin = 0  # Clock time of the next automatic spin
        self.reminder = False
        self.finished = None  # Why it ended
        self.seen = False  # Whether they saw the final summary
        self.wake = asyncio.Event()  # Ends the wait between spins
        self.interaction = None  # Their latest one, for sending a private message
        self.interaction_time = 0
        self.task = None

    def save(self):
        """Save an auto spin until its final summary was seen."""
        if self.spins == 1:
            return
        if self.seen:
            delete_data(f"slot_run:{self.user.id}")
        else:
            save_data(f"slot_run:{self.user.id}", {
                "channel_id": self.channel.id, **{name: getattr(self, name) for name in SAVED_FIELDS}
            })

    @classmethod
    def load(cls, user, channel, data):
        run = cls(user, channel, data["bet"], data["spins"], data["budget"])
        for name in SAVED_FIELDS:
            if name in data:
                setattr(run, name, data[name])
        # Runs saved by older versions counted three of a kind as one symbol
        run.tally = Counter({name * 3 if name in SYMBOLS else name: times for name, times in run.tally.items()})
        return run

    def mark_seen(self):
        """Call before showing the panel, so the final summary isn't sent twice."""
        if self.finished and not self.seen:
            self.seen = True
            self.save()

    def used_by(self, interaction):
        self.interaction = interaction
        self.interaction_time = time.monotonic()

    def stop_reason(self):
        """Why the next spin can't happen, or None."""
        if self.done >= self.spins:
            return "✅ All spins are done."
        if self.budget is not None and self.bet - self.profit > self.budget:
            return "🛑 Stopped, because the next spin could go over your budget."
        if get_balance(self.user.id)[0] < self.bet:
            return "🛑 Stopped, because you don't have enough coins for another spin."
        return None

    def spin(self):
        """Spin once and pay. Returns False if the run is over. Never awaits, so spins can't overlap."""
        self.finished = self.finished or self.stop_reason()
        if self.finished:
            return False

        found = self.user.id in forced_tokens or random.randrange(token_odds(self.bet)) == 0
        reels = [PIRATE_FLAG] * 3 if found else spin_reels()
        name, multiplier = spin_result(reels)
        payout = self.bet * multiplier
        jackpot = found and is_captain(self.user.id)
        token = int(found and not jackpot)
        bonus = self.bet * CAPTAIN_JACKPOT if jackpot else 0
        profit = payout + bonus - self.bet
        update_balance(self.user.id, coins=profit, pirate_tokens=token)
        if found:
            forced_tokens.discard(self.user.id)
            self.unannounced.append(bonus)

        self.reels = reels
        self.done += 1
        self.profit += profit
        self.best_win = max(self.best_win, profit)
        self.tokens += token
        self.jackpots += int(jackpot)
        self.tally[name] += 1
        result = PIRATE_FLAG if found else "🟢" if payout > self.bet else "🔵" if payout else "🔴"
        self.history = (self.history + [result])[-10:]
        self.finished = self.stop_reason()
        return True

    def counts(self, tally):
        won = sum(tally[name] for name in [*WINS, PIRATE_FLAG])
        return f"🟢 {fmt(won)} won  ·  🔵 {fmt(tally['pair'])} bet back  ·  🔴 {fmt(tally['loss'])} lost"

    def summary(self):
        lines = [self.counts(self.tally)]
        lines += [
            f"{name}  ×{fmt(self.tally[name])}  →  🪙 {fmt(self.tally[name] * self.bet * payout)}"
            for name, payout in WINS.items() if self.tally[name]
        ]
        if self.tokens:
            lines.append(f"🏴‍☠️ Pirate tokens: **{self.tokens}**")
        if self.jackpots:
            lines.append(
                f"☠️ Captain jackpots ×{self.jackpots}  →  🪙 {fmt(self.jackpots * self.bet * CAPTAIN_JACKPOT)}"
            )
        return "\n".join(lines)

    def skip(self, amount):
        """Do many spins at once and summarize them."""
        done, profit, tally = self.done, self.profit, self.tally.copy()
        while self.done - done < amount and self.spin():
            pass
        if self.done > done:
            self.skip_title = f"⏩ Last skip ({self.done - done} spins)"
            self.skip_summary = f"🪙 **{self.profit - profit:+,}**\n{self.counts(self.tally - tally)}"
        self.save()

    def spin_embed(self, shown=3):
        """A single spin. `shown` is how many reels are visible."""
        reels = (self.reels or [])[:shown]
        revealed = len(reels) == 3
        color = discord.Color.gold()
        result = "Spinning..."
        if revealed:
            _, multiplier = spin_result(reels)
            symbol = max(reels, key=reels.count)
            if symbol == PIRATE_FLAG:
                result = "**Three pirate flags!** " + (
                    "You hit the captain jackpot!" if self.jackpots
                    else f"You found a pirate token. Use it with {command_mention('captain')}."
                )
            elif multiplier > 1:
                result = f"**Three {symbol}** pays **{multiplier}×**"
                color = discord.Color.green()
            elif multiplier:
                result = f"**Pair of {symbol}** returns your bet"
                color = discord.Color.blurple()
            else:
                result = "No match this time"
                color = discord.Color.red()

        embed = user_embed(
            self.user, "🎰 Slots",
            f"# {' ┃ '.join(reels + ['❔'] * (3 - len(reels)))}\n{result}\n\n"
            f"-# 🔄 Want more spins? {command_mention('autospin')} plays up to {fmt(MAX_SPINS)} for you in the "
            "background, and you can still use this command.",
            color
        )
        embed.add_field(name="Bet", value=f"🪙 {fmt(self.bet)}", inline=True)
        embed.add_field(name="Profit", value=f"🪙 **{self.profit:+,}**" if revealed else "...", inline=True)
        embed.add_field(
            name="Balance", value=f"🪙 {fmt(get_balance(self.user.id)[0])}" if revealed else "...", inline=True
        )
        return embed

    def auto_embed(self, notice=None):
        """An auto spin's summary, so far or final."""
        color = discord.Color.gold()
        text = f"{progress_bar(self.done, self.spins)}  **{fmt(self.done)}** / {fmt(self.spins)} spins"
        if self.finished:
            text = f"**{self.finished}**\n{text}"
            if self.profit:
                color = discord.Color.green() if self.profit > 0 else discord.Color.red()
        else:
            text += f"\nDone <t:{int(time.time() + (self.spins - self.done) * SPIN_DELAY)}:R>"
            if self.reminder:
                text += "  ·  🔔 I'll message you"
            text += (
                f"\n\n-# Runs in the background. Check on it with {command_mention('autospin')}, "
                f"and keep playing with {command_mention('slots')}."
            )
        if notice:
            text = f"{notice}\n\n{text}"

        embed = user_embed(self.user, "🎰 Auto spin", text, color)
        embed.add_field(name="Bet", value=f"🪙 {fmt(self.bet)}", inline=True)
        embed.add_field(name="Profit", value=f"🪙 **{self.profit:+,}**", inline=True)
        embed.add_field(name="Balance", value=f"🪙 {fmt(get_balance(self.user.id)[0])}", inline=True)
        if self.budget is not None:
            embed.add_field(name="Budget left", value=f"🪙 {fmt(self.budget + self.profit)}", inline=True)
        if self.done:
            embed.add_field(name="Best win", value=f"🪙 {fmt(self.best_win)}", inline=True)
            embed.add_field(name="Last 10 spins", value=" ".join(self.history), inline=False)
            if self.skip_summary and not self.finished:
                embed.add_field(name=self.skip_title, value=self.skip_summary, inline=False)
            embed.add_field(name="Results", value=self.summary(), inline=False)
        return embed

    async def announce_tokens(self):
        while self.unannounced:
            jackpot = self.unannounced.pop(0)
            if jackpot:
                embed = user_embed(
                    self.user, "☠️ CAPTAIN JACKPOT!",
                    f"{self.user.mention} just keeps winning! They found another pirate token as a captain "
                    f"and got 🪙 **{fmt(jackpot)}** instead.",
                    discord.Color.gold()
                )
            else:
                embed = user_embed(
                    self.user, "🏴‍☠️ PIRATE TOKEN!",
                    f"{self.user.mention} just found a **pirate token**! The odds were 1 in {fmt(token_odds(self.bet))}.",
                    discord.Color.gold()
                )
                embed.add_field(
                    name=f"☠️ What it does: {CAPTAIN_DAYS} days of Captain mode",
                    value=f"{captain_perks()}\n\nUnlock it with {command_mention('captain')}. "
                          "The token never expires, so you can save it.",
                    inline=False
                )
            try:
                await self.channel.send(embed=embed)
                if not jackpot:
                    await self.channel.send(PIRATE_GIF)  # Discord only shows a link's GIF without other embeds
            except Exception as error:  # The summary and /balance show it too
                print(f"Could not announce a pirate token: {error!r}")

    async def run_single(self, interaction, view):
        """Reveal a paid spin on the message of this interaction."""
        for shown in range(1, 4):
            await asyncio.sleep(REVEAL_DELAY)
            if shown == 3:
                view.set_spinning(False)
            await interaction.edit_original_response(embed=self.spin_embed(shown), view=view)

    async def wait_for_next_spin(self):
        delay = min(max(self.next_spin - time.time(), 0), SPIN_DELAY)
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    async def run_auto(self):
        try:
            if not self.finished:
                await self.wait_for_next_spin()  # Only waits after a restart
            while self.spin() and not self.finished:
                self.next_spin = time.time() + SPIN_DELAY
                self.save()
                await self.announce_tokens()
                await self.wait_for_next_spin()
        except Exception:
            traceback.print_exc()
            self.finished = "❌ Something went wrong, so I stopped. Finished spins were paid."
        try:
            if not self.seen:
                await self.send_result()
            self.save()
        except Exception:
            traceback.print_exc()
        await self.announce_tokens()

    async def send_result(self):
        """Send the final summary privately. Otherwise /autospin shows it next time."""
        embed = self.auto_embed()
        if self.interaction and time.monotonic() - self.interaction_time < INTERACTION_LIFETIME:
            try:
                await self.interaction.followup.send("🎰 Your auto spin is done!", embed=embed, ephemeral=True)
                self.seen = True
            except Exception as error:
                print(f"Could not send a private slots summary: {error!r}")
        if not self.reminder:
            return

        self.reminder = False
        try:
            await self.user.send("🔔 Your auto spin is done!", embed=embed)
            self.seen = True
        except discord.HTTPException:  # Their DMs are closed, so ping without showing the result
            await self.channel.send(f"🔔 {self.user.mention} Your auto spin is done! See the summary with `/autospin`.")


def build_paytable_embed(user, bet=None):
    lines = [f"{name}  **{payout}×**" for name, payout in reversed(WINS.items())]
    lines.append("\nAny pair returns your bet")
    odds = f"1 in {fmt(token_odds(bet))} at your bet" if bet else (
        f"1 in {fmt(token_odds(100))} at 100 coins, up to 1 in {fmt(token_odds(PIRATE_TOKEN_MAX_BET))} "
        f"at {fmt(PIRATE_TOKEN_MAX_BET)} or more"
    )
    lines.append(f"\n🏴‍☠️  Three flags give a **pirate token**\n-# {odds}. See {command_mention('captain')}.")
    return user_embed(user, "📋 Paytable", "\n".join(lines), discord.Color.gold())


class SpinView(discord.ui.View):
    """Buttons under a single spin."""

    def __init__(self, user, bet):
        super().__init__(timeout=SPIN_AGAIN_TIMEOUT)
        self.user = user
        self.bet = bet
        self.interaction = None  # The last one that can edit the message
        self.spin_button.label = f"Spin again ({fmt(bet)})"
        self.set_spinning(True)

    def set_spinning(self, spinning):
        self.spin_button.disabled = spinning

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)

    async def on_timeout(self):
        try:
            await self.interaction.edit_original_response(view=None)
        except discord.HTTPException:  # Deleted, or too old to edit
            pass

    async def play(self, interaction):
        """Pay for a spin and show it. Auto spins aren't affected."""
        if interaction.user.id != self.user.id:
            raise ValueError("That isn't your slot machine. Start your own with `/slots`.")
        coins = get_balance(self.user.id)[0]
        if coins < self.bet:
            raise ValueError(f"You don't have enough coins! Your balance: 🪙 {fmt(coins)}")

        self.set_spinning(True)
        run = SlotRun(self.user, interaction.channel, self.bet, 1)
        try:
            if interaction.message:
                await interaction.response.edit_message(embed=run.spin_embed(0), view=self)
            else:
                await interaction.response.send_message(embed=run.spin_embed(0), view=self)
            self.interaction = interaction
            if not run.spin():  # An auto spin took the coins in the meantime
                await interaction.edit_original_response(
                    embed=error_embed("You don't have enough coins for this spin anymore."), view=None
                )
                self.stop()
                return
            await run.run_single(interaction, self)
        finally:
            self.set_spinning(False)
            await run.announce_tokens()

    @discord.ui.button(label="Spin again", emoji="🎰", style=discord.ButtonStyle.primary)
    async def spin_button(self, interaction, button):
        if button.disabled:  # Clicked twice before Discord showed it as disabled
            await interaction.response.defer()
            return
        await self.play(interaction)

    @discord.ui.button(label="Paytable", emoji="📋", style=discord.ButtonStyle.secondary)
    async def paytable_button(self, interaction, button):
        await interaction.response.send_message(
            embed=build_paytable_embed(interaction.user, self.bet), ephemeral=True
        )


class SlotView(discord.ui.View):
    """Auto spin buttons on a private panel. The fixed IDs let old panels work after a restart."""

    def __init__(self, run=None):
        super().__init__(timeout=None)
        if run:
            self.reminder_button.label = "Reminder on" if run.reminder else "Set reminder"
            self.reminder_button.style = (
                discord.ButtonStyle.success if run.reminder else discord.ButtonStyle.secondary
            )
            if not is_captain(run.user.id):
                self.remove_item(self.captain_skip_button)

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)

    def get_run(self, interaction):
        run = slot_runs.get(interaction.user.id)
        if not run:
            raise ValueError("That auto spin is over. Start a new one with `/autospin`.")
        run.used_by(interaction)
        return run

    async def update(self, interaction, run):
        run.mark_seen()
        await interaction.response.edit_message(
            embed=run.auto_embed(), view=None if run.finished else SlotView(run)
        )

    async def skip(self, interaction, amount):
        run = self.get_run(interaction)
        run.skip(amount)
        if run.finished:
            run.wake.set()
        await self.update(interaction, run)
        await run.announce_tokens()

    @discord.ui.button(
        label=f"Skip {SKIP_SPINS} spins", emoji="⏩", style=discord.ButtonStyle.primary, custom_id="slots:skip"
    )
    async def skip_button(self, interaction, button):
        await self.skip(interaction, SKIP_SPINS)

    @discord.ui.button(
        label=f"Skip {CAPTAIN_SKIP_SPINS} spins", emoji="☠️", style=discord.ButtonStyle.primary,
        custom_id="slots:captain_skip"
    )
    async def captain_skip_button(self, interaction, button):
        if not is_captain(interaction.user.id):
            raise ValueError("You need Captain mode for that. See `/captain`.")
        await self.skip(interaction, CAPTAIN_SKIP_SPINS)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="slots:refresh", row=1)
    async def refresh_button(self, interaction, button):
        await self.update(interaction, self.get_run(interaction))

    @discord.ui.button(
        label="Set reminder", emoji="🔔", style=discord.ButtonStyle.secondary, custom_id="slots:reminder",
        row=1
    )
    async def reminder_button(self, interaction, button):
        run = self.get_run(interaction)
        if not run.finished:
            run.reminder = not run.reminder
            run.save()
        await self.update(interaction, run)

    @discord.ui.button(
        label="Paytable", emoji="📋", style=discord.ButtonStyle.secondary, custom_id="slots:paytable", row=1
    )
    async def paytable_button(self, interaction, button):
        run = slot_runs.get(interaction.user.id)
        await interaction.response.send_message(
            embed=build_paytable_embed(interaction.user, run and run.bet), ephemeral=True
        )

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger, custom_id="slots:stop")
    async def stop_button(self, interaction, button):
        run = self.get_run(interaction)
        run.finished = run.finished or "⏹️ Stopped early."
        run.wake.set()
        await self.update(interaction, run)


async def send_panel(interaction, run, notice=None):
    """Show an auto spin to its owner only."""
    run.used_by(interaction)
    run.mark_seen()
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(
        embed=run.auto_embed(notice), ephemeral=True, **({} if run.finished else {"view": SlotView(run)})
    )


async def resume_runs():
    """Continue auto spins from before a restart. Time offline doesn't count."""
    global runs_resumed
    if runs_resumed:  # Reconnected without restarting
        return
    bot.add_view(SlotView())  # Handles panels from before the restart
    for user_id, data in find_data("slot_run:").items():
        user_id = int(user_id)
        try:
            channel = bot.get_channel(data["channel_id"]) or bot.get_partial_messageable(data["channel_id"])
            guild = getattr(channel, "guild", None)
            user = guild and guild.get_member(user_id) or bot.get_user(user_id) or await bot.fetch_user(user_id)
            if user_id in slot_runs:
                continue
            run = SlotRun.load(user, channel, data)
        except Exception as error:  # Stays saved for the next restart
            print(f"Could not resume the auto spin of {user_id}: {error!r}")
            continue
        slot_runs[user_id] = run
        run.task = asyncio.create_task(run.run_auto())
    runs_resumed = True
    if slot_runs:
        print(f"✅ Resumed {len(slot_runs)} auto spins")


@bot.tree.command(name="slots", description="Spin the slot machine once. For many spins, use /autospin 🎰")
@app_commands.describe(bet="Coins to bet")
@app_commands.guild_only()
async def slots(interaction: discord.Interaction, bet: app_commands.Range[int, MIN_BET]):
    try:
        await SpinView(interaction.user, bet).play(interaction)
    except ValueError as error:
        await report_error(interaction, error)


@bot.tree.command(name="autospin", description="Start an auto spin, or check on yours by leaving everything empty 🔄")
@app_commands.describe(
    bet="Coins per spin. Leave empty to see your auto spin",
    spins=f"How many times to spin: {DEFAULT_SPINS} if empty, up to {fmt(MAX_SPINS)}, or {fmt(CAPTAIN_MAX_SPINS)} for captains",
    budget="Optional: the most coins you're willing to lose"
)
@app_commands.guild_only()
async def autospin(
    interaction: discord.Interaction, bet: app_commands.Range[int, MIN_BET] = None,
    spins: app_commands.Range[int, 2, CAPTAIN_MAX_SPINS] = None, budget: app_commands.Range[int, 1] = None
):
    user_id = interaction.user.id
    if not runs_resumed:
        await send_error(interaction, "I'm still starting up. Please try again in a moment.")
        return
    previous = slot_runs.get(user_id)
    if bet is None:
        if spins or budget:
            await send_error(interaction, "Set `bet` too, so I know how much to spin with.")
        elif previous:
            await send_panel(interaction, previous)
        else:
            await send_error(interaction, "You have no auto spin yet. Set `bet` to start one.")
        return
    if previous and not previous.finished:
        await send_panel(interaction, previous, "⏳ You already have an auto spin running, so I didn't start a new one.")
        return
    spins = spins or DEFAULT_SPINS
    if spins > MAX_SPINS and not is_captain(user_id):
        await send_error(
            interaction, f"You can spin up to {fmt(MAX_SPINS)} times. Unlock {fmt(CAPTAIN_MAX_SPINS)} with `/captain`."
        )
        return
    if budget is not None and budget < bet:
        await send_error(interaction, "Your budget must cover at least one spin.")
        return
    coins = get_balance(user_id)[0]
    if coins < bet:
        await send_error(interaction, f"You don't have enough coins! Your balance: 🪙 {fmt(coins)}")
        return

    run = SlotRun(interaction.user, interaction.channel, bet, spins, budget)
    slot_runs[user_id] = run
    try:
        await send_panel(interaction, run)
    except Exception:  # Nothing was bet yet
        del slot_runs[user_id]
        raise
    run.task = asyncio.create_task(run.run_auto())
    if previous and not previous.seen:
        await send_panel(interaction, previous, "📬 This is the result of your last auto spin.")


async def give_captain_role(interaction):
    """Give an active captain the role in this server. Call after responding."""
    guild, user = interaction.guild, interaction.user
    if not guild or not is_captain(user.id):
        return
    try:
        role = await get_or_create_role(guild, CAPTAIN_ROLE, discord.Color.gold())
        if role not in user.roles:
            await user.add_roles(role)
    except discord.HTTPException as error:
        print(f"Could not give the captain role: {error}")
        await send_error(
            interaction, f"I couldn't give you the **{CAPTAIN_ROLE}** role. An admin needs to give me Manage Roles "
                         "and move my role above it. Then run `/captain` again."
        )


async def remove_expired_captain_roles():
    for guild in bot.guilds:
        role = discord.utils.get(guild.roles, name=CAPTAIN_ROLE)
        for member in list(role.members) if role else []:
            if is_captain(member.id):
                continue
            try:
                await member.remove_roles(role)
            except discord.HTTPException as error:  # Tried again next time
                print(f"Could not remove the captain role: {error}")


@tasks.loop(minutes=1)
async def captain_role_task():
    await remove_expired_captain_roles()


class CaptainView(discord.ui.View):
    """Confirms spending a pirate token. Only the user can see it."""

    def __init__(self):
        super().__init__(timeout=600)

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)

    @discord.ui.button(label="Unlock for 1 pirate token", emoji="🏴‍☠️", style=discord.ButtonStyle.success)
    async def unlock_button(self, interaction, button):
        if not unlock_captain(interaction.user.id, CAPTAIN_DAYS * 86400):
            raise ValueError("You're already a captain, or you don't have a pirate token.")
        self.stop()
        await interaction.response.edit_message(embed=build_captain_embed(interaction.user), view=None)
        await give_captain_role(interaction)


def captain_perks():
    return (
        f"⏩ Skip {CAPTAIN_SKIP_SPINS} spins at once\n"
        f"🔄 Auto spin up to {fmt(CAPTAIN_MAX_SPINS)} times\n"
        "☠️ A skull next to your name on `/leaderboard`\n"
        f"👑 The gold **{CAPTAIN_ROLE}** role\n"
        f"💰 Finding another token pays {fmt(CAPTAIN_JACKPOT)}× your bet instead"
    )


def build_captain_embed(user):
    captain = is_captain(user.id)
    end = captain_until(user.id)
    tokens = get_pirate_tokens(user.id)
    if captain:
        status = f"✅ **Active until <t:{end}:f>** (<t:{end}:R>)."
    elif tokens:
        status = f"You have a pirate token! Unlocking spends it and lasts {CAPTAIN_DAYS} days."
    else:
        status = (
            f"🔒 You need a pirate token. Any slots spin can find one: 1 in {fmt(token_odds(100))} at 100 coins, "
            f"up to 1 in {fmt(token_odds(PIRATE_TOKEN_MAX_BET))} at {fmt(PIRATE_TOKEN_MAX_BET)} or more."
        )
    embed = user_embed(
        user, "☠️ Captain mode",
        f"{captain_perks()}\n\n{status}",
        discord.Color.green() if captain else discord.Color.gold()
    )
    embed.add_field(name="🏴‍☠️ Your pirate tokens", value=fmt(tokens), inline=True)
    return embed


@bot.tree.command(name="captain", description="See or unlock Captain mode with a pirate token ☠️")
async def captain(interaction: discord.Interaction):
    user = interaction.user
    can_unlock = get_pirate_tokens(user.id) and not is_captain(user.id)
    await interaction.response.send_message(
        embed=build_captain_embed(user), ephemeral=True, **({"view": CaptainView()} if can_unlock else {})
    )
    await give_captain_role(interaction)  # If it's missing here


@bot.command(name="testtoken")
async def testtoken(ctx):
    """Hidden: the next spin finds a real pirate token."""
    if ctx.author.id not in ALLOWED_USERS:
        return
    forced_tokens.add(ctx.author.id)
    await ctx.send("🏴‍☠️ Your next spin will find a pirate token, or the jackpot if you're a captain.", delete_after=10)


@bot.command(name="removetoken")
async def removetoken(ctx):
    """Hidden: undo !testtoken by removing your own tokens and Captain mode."""
    if ctx.author.id not in ALLOWED_USERS:
        return
    forced_tokens.discard(ctx.author.id)
    reset_pirate(ctx.author.id)
    await remove_expired_captain_roles()
    await ctx.send("🏴‍☠️ Your pirate tokens and Captain mode were removed.", delete_after=10)
