"""/blackjack and /blackjackstats."""
import asyncio
import random
import traceback

import discord
from discord import app_commands

from core import bot, fmt, progress_bar, send_error, user_embed
from database import delete_data, find_data, load_data, save_data, transaction
from features.economy import get_coins, update_balance

CARD_BACK = "🎴"
CARD_DELAY = 0.8  # Seconds between steps, to stay under the edit limit
TURN_TIMEOUT = 30  # Seconds before standing automatically

CARDS = {
    f"{rank}{suit}": value
    for rank, value in {
        "A": 11, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7,
        "8": 8, "9": 9, "10": 10, "J": 10, "Q": 10, "K": 10,
    }.items()
    for suit in ("♠️", "♥️", "♦️", "♣️")
}


def get_stats(user_id):
    return load_data(f"blackjack:{user_id}") or {
        "wins": 0, "losses": 0, "ties": 0, "money_won": 0, "money_lost": 0, "history": []
    }


def games_played(stats):
    return stats["wins"] + stats["losses"] + stats["ties"]


def record_blackjack_stats(user_id, bet, result, profit):
    """Save the result, keeping the last 5 games."""
    stats = get_stats(user_id)

    if result == "win":
        stats["wins"] += 1
        stats["money_won"] += profit
        stats["history"].append("W")
    elif result == "loss":
        stats["losses"] += 1
        stats["money_lost"] += bet
        stats["history"].append("L")
    elif result == "tie":
        stats["ties"] += 1
        stats["history"].append("T")

    stats["history"] = stats["history"][-5:]
    save_data(f"blackjack:{user_id}", stats)


def place_bet(game_id, user_id, bet):
    """Take the bet, and save it until the game is settled. Returns False if they can't afford it."""
    with transaction():
        if not update_balance(user_id, -bet):
            return False
        save_data(f"blackjack_bet:{game_id}", {"user_id": user_id, "bet": bet})
        return True


def refund_bet(game_id):
    """Return the bet of an unsettled game. Returns False if it was already settled or refunded."""
    with transaction():
        saved = load_data(f"blackjack_bet:{game_id}")
        if not saved:
            return False
        delete_data(f"blackjack_bet:{game_id}")
        update_balance(saved["user_id"], saved["bet"])
        return True


def refund_interrupted_games():
    """Return bets from games that were cut off when the bot stopped. Only call before games can start."""
    refunded = sum(refund_bet(game_id) for game_id in find_data("blackjack_bet:"))
    if refunded:
        print(f"✅ Refunded {refunded} interrupted blackjack games")


def draw_card():
    return random.choice(list(CARDS.items()))


def hand_total(hand):
    """Best total, counting aces as 1 when 11 would bust."""
    total = sum(value for _, value in hand)
    aces = sum(1 for name, _ in hand if name.startswith("A"))
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


class BlackjackView(discord.ui.View):
    """Buttons for one turn. `move` stays None if time runs out."""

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
    """One game. The bet must already be placed."""

    def __init__(self, interaction, bet):
        self.interaction = interaction
        self.user = interaction.user
        self.bet = bet
        self.settled = False
        self.message = None
        self.view = BlackjackView(self.user.id)
        self.view.disable()
        self.user_hand = [draw_card(), draw_card()]
        self.dealer_hand = [draw_card(), draw_card()]

        self.embed = user_embed(self.user, "🎰 Blackjack", color=discord.Color.gold())
        self.embed.add_field(name="🃏 Your hand", value=CARD_BACK, inline=False)
        self.embed.add_field(name="🤵 Dealer's hand", value=CARD_BACK, inline=False)
        self.embed.add_field(name="💰 Bet", value=f"🪙 {fmt(bet)}", inline=True)

    def draw_table(self, user_shown, dealer_shown, user_backs=0, dealer_backs=0):
        """Show some cards face up, then some face down."""
        for index, name, hand, shown, backs in (
            (0, "🃏 Your hand", self.user_hand, user_shown, user_backs),
            (1, "🤵 Dealer's hand", self.dealer_hand, dealer_shown, dealer_backs),
        ):
            cards = "  ".join([c[0] for c in hand[:shown]] + [CARD_BACK] * backs)
            total = f"  →  **{hand_total(hand[:shown])}**" if shown else ""
            self.embed.set_field_at(index, name=name, value=cards + total, inline=False)

    async def animate(self, text):
        """Show the table, then pause."""
        self.embed.description = f"*{text}*"
        if self.message:
            await self.message.edit(embed=self.embed, view=self.view)
        else:
            self.message = await self.interaction.followup.send(embed=self.embed, view=self.view, wait=True)
        await asyncio.sleep(CARD_DELAY)

    def settle(self, result):
        """Pay out before the reveal, so an interruption can't lose coins."""
        blackjack_profit = self.bet * 3 // 2  # Pays 3:2
        payout, self.profit = {
            "blackjack": (self.bet + blackjack_profit, blackjack_profit),
            "win": (self.bet * 2, self.bet),
            "tie": (self.bet, 0),
            "loss": (0, -self.bet),
        }[result]
        with transaction():
            delete_data(f"blackjack_bet:{self.interaction.id}")
            update_balance(self.user.id, payout)
            record_blackjack_stats(self.user.id, self.bet, "win" if result == "blackjack" else result, self.profit)
        self.settled = True
        self.result = result
        self.new_balance = get_coins(self.user.id)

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

        # Deal face down, then flip
        self.draw_table(0, 0, user_backs=2, dealer_backs=2)
        await self.animate("🎴 Dealing the cards...")
        self.draw_table(1, 1, user_backs=1, dealer_backs=1)
        await self.animate("🎴 Flipping the first cards...")
        self.draw_table(2, 1, dealer_backs=1)

        if self.settled:  # Someone has Blackjack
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

        # Reveal the dealer's cards one by one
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
async def blackjack(interaction: discord.Interaction, bet: app_commands.Range[int, 1]):
    user_id = interaction.user.id
    if not place_bet(interaction.id, user_id, bet):
        await send_error(interaction, f"You don't have enough coins! Your balance: 🪙 {fmt(get_coins(user_id))}")
        return

    game = BlackjackGame(interaction, bet)
    try:
        await interaction.response.defer()
        await game.play()
    except Exception:
        traceback.print_exc()
        if refund_bet(interaction.id):
            await send_error(interaction, f"The game was interrupted. Your bet of 🪙 {fmt(bet)} has been returned.")


@bot.tree.command(name="blackjackstats", description="View your blackjack statistics 📊")
async def blackjackstats(interaction: discord.Interaction):
    stats = get_stats(interaction.user.id)
    total_games = games_played(stats)
    if not total_games:
        await interaction.response.send_message(embed=user_embed(
            interaction.user, "📊 Blackjack stats", "No games yet. Try your luck with `/blackjack`!"
        ))
        return

    profit = stats["money_won"] - stats["money_lost"]
    history = " ".join({"W": "🟢", "L": "🔴", "T": "🔵"}[game] for game in stats["history"])

    embed = user_embed(
        interaction.user, "📊 Blackjack stats",
        f"**Win rate**\n{progress_bar(stats['wins'], total_games)} **{stats['wins'] / total_games:.1%}**"
        f"  ·  Games played: {fmt(total_games)}",
        discord.Color.green() if profit >= 0 else discord.Color.red()
    )
    embed.add_field(name="🏆 Wins", value=fmt(stats["wins"]), inline=True)
    embed.add_field(name="💔 Losses", value=fmt(stats["losses"]), inline=True)
    embed.add_field(name="🤝 Ties", value=fmt(stats["ties"]), inline=True)
    embed.add_field(name="💰 Won", value=f"🪙 {fmt(stats['money_won'])}", inline=True)
    embed.add_field(name="💸 Lost", value=f"🪙 {fmt(stats['money_lost'])}", inline=True)
    embed.add_field(name="💵 Profit", value=f"🪙 {profit:+,}", inline=True)
    embed.add_field(name="📜 Last 5 games", value=history, inline=False)
    embed.set_footer(text="🟢 Win  🔴 Loss  🔵 Tie")
    await interaction.response.send_message(embed=embed)
