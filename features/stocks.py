"""Virtual stock market: /stocks, !stockbuy and !stocksell."""
import math
import random
import time
from dataclasses import dataclass

import discord
from discord.ext import tasks

from core import bot, error_embed, fmt, load_json, report_error, save_json, user_embed
from features.economy import get_balance, update_balance

STOCKS_FILE = "stock_prices.json"
PORTFOLIO_FILE = "portfolio.json"
STOCK_COSTS_FILE = "stock_costs.json"  # What each user paid
STOCK_PANEL_TIMEOUT = 30  # Seconds without a click before a panel closes
STOCK_TRADE_TIMEOUT = 120  # Seconds to type an amount
STOCK_HISTORY = 10  # Bars in the graph
STOCK_MAX_MOVE = 0.03  # 3% a minute
STOCK_PULL = 0.0003  # Pull back to normal. Too high makes buying low risk-free
STOCK_RANGE = 4  # From 1/4 to 4 times the normal price
DEFAULT_STOCKS = {  # Name -> normal price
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
    """Move prices randomly. Never base this on the last move, or players can exploit it."""
    stock_prices = load_stock_prices()

    for stock, data in stock_prices.items():
        previous_price = data["price"]
        normal_price = DEFAULT_STOCKS.get(stock) or data.setdefault("normal_price", previous_price)
        pull = STOCK_PULL * math.log(normal_price / previous_price)
        price = round(previous_price * (1 + pull + random.uniform(-STOCK_MAX_MOVE, STOCK_MAX_MOVE)))

        lowest = max(1, normal_price // STOCK_RANGE)
        data["previous_price"] = previous_price
        data["price"] = max(lowest, min(normal_price * STOCK_RANGE, price))
        data["history"] = (data.get("history", [previous_price]) + [data["price"]])[-STOCK_HISTORY:]
        data.pop("trend", None)  # From the old price system
        data.pop("previous_change", None)

    save_json(STOCKS_FILE, stock_prices)


@tasks.loop(minutes=1)
async def stock_task():
    update_stock_prices()


def price_graph(prices, height=5):
    """Text bar graph, newest on the right."""
    prices = prices[-STOCK_HISTORY:]
    low, high = min(prices), max(prices)
    steps = height * 8  # 8 heights per row
    levels = [
        1 + (price - low) * (steps - 1) // (high - low) if high > low else steps // 2
        for price in prices
    ]
    lines = []
    for row in reversed(range(height)):
        bars = [" ▁▂▃▄▅▆▇█"[max(0, min(8, level - row * 8))] * 2 for level in levels]
        bars = ["  "] * (STOCK_HISTORY - len(bars)) + bars  # Pad until there are enough prices
        label = {height - 1: fmt(high), 0: fmt(low)}.get(row, "")
        lines.append(f"{' '.join(bars)} │ {label}".rstrip())
    return "```\n" + "\n".join(lines) + "\n```"


def price_trend(data):
    change = data["price"] - data["previous_price"]
    if not change:
        return "⚪", "No change"
    icon, arrow = ("🟢", "▲") if change > 0 else ("🔴", "▼")
    return icon, f"{arrow} {change:+,} ({change / data['previous_price']:+.1%})"


def get_holding(user, stock):
    """(shares owned, their cost or None if unknown)."""
    user_id = str(user.id)
    return (
        load_json(PORTFOLIO_FILE).get(user_id, {}).get(stock, 0),
        load_json(STOCK_COSTS_FILE).get(user_id, {}).get(stock),
    )


def next_change_text():
    if stock_task.next_iteration:
        return f"Next price change: <t:{int(stock_task.next_iteration.timestamp())}:R>"
    return "Prices change every minute."


def build_stocks_embed(closed=False):
    """Public summary, with nothing personal."""
    if closed:
        description = f"Prices from <t:{int(time.time())}:t>. Run `/stocks` to see graphs and trade."
    else:
        description = f"{next_change_text()}\nPick a stock below to see its graph and trade. Only you will see it."
    embed = discord.Embed(
        title="📈 Stock market",
        description=description,
        color=discord.Color.gold()
    )
    for idx, (stock, data) in enumerate(load_stock_prices().items(), start=1):
        icon, trend = price_trend(data)
        embed.add_field(name=f"`{idx}` {stock}", value=f"🪙 **{fmt(data['price'])}**  ·  {icon} {trend}", inline=False)
    return embed


def holding_text(amount, price, cost):
    """What shares are worth, with profit if the cost is known."""
    text = f"**{fmt(amount)}** owned, worth 🪙 {fmt(amount * price)}"
    if cost is not None:
        text += f"\nProfit: 🪙 **{amount * price - cost:+,}**"
    return text


def build_stock_embed(user, stock, notice=None):
    """Private panel for one stock."""
    data = load_stock_prices()[stock]
    owned, cost = get_holding(user, stock)
    icon, trend = price_trend(data)

    description = (
        f"🪙 **{fmt(data['price'])}**  ·  {icon} {trend}\n"
        f"{price_graph(data.get('history', [data['price']]))}"
        f"One bar per minute, newest on the right.\n{next_change_text()}"
    )
    if notice:
        description = f"{notice}\n\n{description}"

    color = {"🟢": discord.Color.green(), "🔴": discord.Color.red()}.get(icon, discord.Color.gold())
    embed = user_embed(user, f"📈 {stock}", description, color)
    embed.add_field(
        name="🎒 Your shares", value=holding_text(owned, data["price"], cost) if owned else "None yet", inline=True
    )
    embed.add_field(name="💳 Your coins", value=f"🪙 {fmt(get_balance(user.id)[0])}", inline=True)
    embed.set_footer(text=f"Closes after {STOCK_PANEL_TIMEOUT} seconds without a click")
    return embed


def build_portfolio_embed(user):
    stock_prices = load_stock_prices()
    portfolio = load_json(PORTFOLIO_FILE).get(str(user.id), {})
    costs = load_json(STOCK_COSTS_FILE).get(str(user.id), {})
    embed = user_embed(user, "💼 Your stocks", color=discord.Color.gold())
    total = 0
    for stock, amount in portfolio.items():
        if stock in stock_prices:
            price = stock_prices[stock]["price"]
            total += amount * price
            embed.add_field(name=stock, value=holding_text(amount, price, costs.get(stock)), inline=False)
    if not embed.fields:
        embed.description = "You don't own any stocks yet. Pick one from the menu to buy it."
    embed.add_field(name="📈 Total value", value=f"🪙 {fmt(total)}", inline=True)
    embed.add_field(name="💳 Your coins", value=f"🪙 {fmt(get_balance(user.id)[0])}", inline=True)
    return embed


def parse_stock_order(order, stock_prices):
    """'1 5' or 'Valiant coins max' -> (stock name, amount text)."""
    stock, _, amount = order.strip().rpartition(" ")
    stock = stock.strip().strip('"')
    if not stock:
        raise ValueError(
            "Add a stock and an amount after the command. For example, `1 5` means 5 of stock number 1.\n"
            "You can also trade with buttons in `/stocks`."
        )

    names = list(stock_prices)
    if stock.isdecimal() and len(stock) < 5 and 1 <= int(stock) <= len(names):
        return names[int(stock) - 1], amount
    for name in names:
        if name.casefold() == stock.casefold():
            return name, amount
    raise ValueError("I don't know that stock. Check the list with `/stocks`.")


def parse_stock_amount(text, maximum):
    """'5', 'half' or 'max' -> number."""
    text = text.strip().casefold()
    if text in ("max", "all"):
        return max(1, maximum)  # At 0, let the trade show the error
    if text == "half":
        return max(1, maximum // 2)
    if not text.isdecimal() or len(text) > 15 or int(text) <= 0:
        raise ValueError("The amount must be a whole number greater than 0, `half` or `max`.")
    return int(text)


@dataclass
class Trade:
    stock: str
    amount: int
    price: int
    coins_change: int
    owned: int
    profit: int | None = None  # For sales with a known cost


def buy_stock(user, stock, amount_text):
    """Buy at the current price. ValueErrors are shown to the user."""
    user_id = str(user.id)
    price = load_stock_prices()[stock]["price"]
    amount = parse_stock_amount(amount_text, get_balance(user_id)[0] // price)
    total_cost = price * amount
    if not update_balance(user_id, -total_cost):
        raise ValueError(
            f"{fmt(amount)} × {stock} costs 🪙 {fmt(total_cost)}, but you only have 🪙 {fmt(get_balance(user_id)[0])}."
        )

    portfolios = load_json(PORTFOLIO_FILE)
    portfolio = portfolios.setdefault(user_id, {})
    owned = portfolio.get(stock, 0)
    portfolio[stock] = owned + amount
    save_json(PORTFOLIO_FILE, portfolios)

    all_costs = load_json(STOCK_COSTS_FILE)
    costs = all_costs.setdefault(user_id, {})
    if not owned or stock in costs:  # Otherwise the older cost is unknown
        costs[stock] = (costs[stock] if owned else 0) + total_cost
        save_json(STOCK_COSTS_FILE, all_costs)

    print(f"{user} bought {amount} of {stock} for {total_cost} coins.")
    return Trade(stock, amount, price, -total_cost, owned + amount)


def sell_stock(user, stock, amount_text):
    """Sell at the current price. ValueErrors are shown to the user."""
    user_id = str(user.id)
    portfolios = load_json(PORTFOLIO_FILE)
    portfolio = portfolios.setdefault(user_id, {})
    owned = portfolio.get(stock, 0)
    amount = parse_stock_amount(amount_text, owned)
    if owned < amount:
        raise ValueError(f"You only own {fmt(owned)} of {stock}.")

    price = load_stock_prices()[stock]["price"]
    total_earnings = price * amount
    portfolio[stock] = owned - amount
    if not portfolio[stock]:
        del portfolio[stock]
    save_json(PORTFOLIO_FILE, portfolios)
    update_balance(user_id, total_earnings)

    profit = None
    all_costs = load_json(STOCK_COSTS_FILE)
    costs = all_costs.get(user_id, {})
    if stock in costs:
        sold_cost = costs[stock] * amount // owned  # Average cost
        profit = total_earnings - sold_cost
        costs[stock] -= sold_cost
        if amount == owned:
            del costs[stock]
        save_json(STOCK_COSTS_FILE, all_costs)

    print(f"{user} sold {amount} of {stock} for {total_earnings} coins.")
    return Trade(stock, amount, price, total_earnings, owned - amount, profit)


def build_trade_embed(user, title, trade):
    embed = user_embed(user, title, f"**{fmt(trade.amount)}** × {trade.stock}", discord.Color.green())
    embed.add_field(name="Price each", value=f"🪙 {fmt(trade.price)}", inline=True)
    embed.add_field(name="Total", value=f"🪙 {trade.coins_change:+,}", inline=True)
    embed.add_field(name="You now own", value=f"🎒 {fmt(trade.owned)}", inline=True)
    if trade.profit is not None:
        embed.add_field(name="Profit", value=f"🪙 {trade.profit:+,}", inline=True)
    embed.set_footer(text=f"Balance: {fmt(get_balance(user.id)[0])} coins")
    return embed


class StockTradeModal(discord.ui.Modal):
    """Asks for an amount, then trades."""

    def __init__(self, panel, buying, maximum):
        super().__init__(title=f"{'Buy' if buying else 'Sell'} {panel.stock}"[:45], timeout=STOCK_TRADE_TIMEOUT)
        self.panel = panel
        self.stock = panel.stock
        self.buying = buying
        self.amount_input = discord.ui.TextInput(
            label="How many?", placeholder=f"1 to {fmt(maximum)}, or type half or max", max_length=15
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction):
        if self.panel.is_finished():
            raise ValueError("This panel has expired. Pick the stock again in `/stocks`.")

        trade = (buy_stock if self.buying else sell_stock)(interaction.user, self.stock, self.amount_input.value)
        notice = (
            f"✅ **{'Bought' if self.buying else 'Sold'} {fmt(trade.amount)} × {trade.stock}** "
            f"for 🪙 {fmt(abs(trade.coins_change))} ({fmt(trade.price)} each)"
        )
        if trade.profit is not None:
            notice += f"\nProfit: 🪙 **{trade.profit:+,}**"
        await self.panel.refresh(interaction, notice)

    async def on_error(self, interaction, error):
        await report_error(interaction, error)


class StockView(discord.ui.View):
    """Private controls to trade or switch stock."""

    def __init__(self, user, stock):
        super().__init__(timeout=STOCK_PANEL_TIMEOUT)
        self.user = user
        self.stock = stock
        self.delete_panel = None  # Set after sending; deletes the message
        self.update_controls()

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)

    async def on_timeout(self):
        try:
            await self.delete_panel()
        except discord.HTTPException:
            pass  # Already dismissed

    def owned(self):
        return get_holding(self.user, self.stock)[0]

    def update_controls(self):
        self.stock_select.options = [
            discord.SelectOption(
                label=stock, value=stock, emoji=price_trend(data)[0], default=stock == self.stock,
                description=f"{fmt(data['price'])} coins each"
            )
            for stock, data in load_stock_prices().items()
        ]
        self.sell_button.disabled = not self.owned()

    async def refresh(self, interaction, notice=None):
        self.update_controls()
        await interaction.response.edit_message(embed=build_stock_embed(self.user, self.stock, notice), view=self)
        self.delete_panel = interaction.delete_original_response
        self.timeout = STOCK_PANEL_TIMEOUT

    async def ask_amount(self, interaction, buying, maximum):
        self.timeout = STOCK_TRADE_TIMEOUT  # Stay open while they type
        await interaction.response.send_modal(StockTradeModal(self, buying, maximum))

    @discord.ui.select(options=[discord.SelectOption(label="Loading")], row=0)
    async def stock_select(self, interaction, select):
        self.stock = select.values[0]
        await self.refresh(interaction)

    @discord.ui.button(label="Buy", emoji="🛒", style=discord.ButtonStyle.success, row=1)
    async def buy_button(self, interaction, button):
        coins = get_balance(self.user.id)[0]
        price = load_stock_prices()[self.stock]["price"]
        if coins < price:
            raise ValueError(f"One {self.stock} costs 🪙 {fmt(price)}, but you only have 🪙 {fmt(coins)}.")
        await self.ask_amount(interaction, True, coins // price)

    @discord.ui.button(label="Sell", emoji="💸", style=discord.ButtonStyle.danger, row=1)
    async def sell_button(self, interaction, button):
        owned = self.owned()
        if not owned:
            raise ValueError(f"You don't own any {self.stock}.")
        await self.ask_amount(interaction, False, owned)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_button(self, interaction, button):
        await self.refresh(interaction)


class MarketView(discord.ui.View):
    """Public controls, for everyone."""

    def __init__(self):
        super().__init__(timeout=STOCK_PANEL_TIMEOUT)
        self.edit_summary = None  # Set after sending; edits the message
        self.stock_select.options = [discord.SelectOption(label=stock, emoji="📈") for stock in load_stock_prices()]

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)

    async def on_timeout(self):
        try:
            await self.edit_summary(embed=build_stocks_embed(closed=True), view=None)
        except discord.HTTPException:
            pass  # Already deleted

    async def refresh(self, interaction):
        await interaction.response.edit_message(embed=build_stocks_embed(), view=self)
        self.edit_summary = interaction.edit_original_response

    @discord.ui.select(
        placeholder="Pick a stock to see its graph and trade",
        options=[discord.SelectOption(label="Loading")], row=0
    )
    async def stock_select(self, interaction, select):
        stock = select.values[0]
        if stock not in load_stock_prices():
            raise ValueError("That stock no longer exists. Run `/stocks` again.")
        # This also clears the menu, so the same stock can be picked again
        await self.refresh(interaction)
        view = StockView(interaction.user, stock)
        message = await interaction.followup.send(
            embed=build_stock_embed(interaction.user, stock), view=view, ephemeral=True, wait=True
        )
        view.delete_panel = message.delete

    @discord.ui.button(label="My stocks", emoji="💼", style=discord.ButtonStyle.primary, row=1)
    async def portfolio_button(self, interaction, button):
        await interaction.response.send_message(embed=build_portfolio_embed(interaction.user), ephemeral=True)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_button(self, interaction, button):
        await self.refresh(interaction)


@bot.tree.command(name="stocks", description="View, buy and sell stocks 📈")
async def stocks_slash(interaction: discord.Interaction):
    view = MarketView()
    view.edit_summary = interaction.edit_original_response
    await interaction.response.send_message(embed=build_stocks_embed(), view=view)


@bot.command(name="stocks")
async def stocks(ctx):
    view = MarketView()
    message = await ctx.send(embed=build_stocks_embed(), view=view)
    view.edit_summary = message.edit


async def trade_command(ctx, order, trade_function, title):
    try:
        stock, amount = parse_stock_order(order, load_stock_prices())
        trade = trade_function(ctx.author, stock, amount)
    except ValueError as e:
        await ctx.send(embed=error_embed(str(e)))
        return
    await ctx.send(embed=build_trade_embed(ctx.author, title, trade))


@bot.command(name="stockbuy", aliases=["sb"])
async def stockbuy(ctx, *, order: str = ""):
    await trade_command(ctx, order, buy_stock, "🛒 Stock bought")


@bot.command(name="stocksell", aliases=["ss"])
async def stocksell(ctx, *, order: str = ""):
    await trade_command(ctx, order, sell_stock, "💸 Stock sold")
