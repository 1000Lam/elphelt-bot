"""/fish."""
import asyncio
import random
import time

import discord
from discord import app_commands

from core import bot, fmt, progress_bar, report_error, send_error, user_embed
from database import load_data, save_data, transaction
from features.economy import get_balance, update_balance

RARITIES = {  # Name -> (weight, icon, color)
    "Junk": (12, "⚫", discord.Color.dark_grey()),
    "Common": (55, "⚪", discord.Color.light_grey()),
    "Uncommon": (25, "🟢", discord.Color.green()),
    "Rare": (6.5, "🔵", discord.Color.blue()),
    "Epic": (1.3, "🟣", discord.Color.purple()),
    "Legendary": (0.2, "🟡", discord.Color.gold()),
}
PLACES = {  # Name -> its boat's price, the reward for catching everything, and fish: (emoji, rarity, coins, kg)
    "Pond": {
        "emoji": "🏞️", "boat": None, "price": 0, "reward": 5000, "fish": {
            "Old Boot": ("👢", "Junk", 1, 0.8),
            "Minnow": ("🐟", "Common", 10, 0.1),
            "Frog": ("🐸", "Common", 12, 0.3),
            "Goldfish": ("🐠", "Uncommon", 25, 0.4),
            "Newt": ("🦎", "Uncommon", 28, 0.2),
            "Turtle": ("🐢", "Rare", 75, 6),
            "Crocodile": ("🐊", "Epic", 250, 300),
            "Golden Koi": ("🎏", "Legendary", 1200, 12),
        },
    },
    "Sea": {
        "emoji": "🌊", "boat": "Sailboat", "price": 25_000, "reward": 25_000, "fish": {
            "Empty Can": ("🥫", "Junk", 2, 0.1),
            "Sardine": ("🐟", "Common", 22, 0.2),
            "Shrimp": ("🦐", "Common", 26, 0.1),
            "Crab": ("🦀", "Uncommon", 55, 2),
            "Pufferfish": ("🐡", "Uncommon", 60, 3),
            "Lobster": ("🦞", "Rare", 170, 4),
            "Shark": ("🦈", "Epic", 600, 700),
            "Sea Dragon": ("🐉", "Legendary", 3000, 900),
        },
    },
    "Deep Ocean": {
        "emoji": "🌌", "boat": "Pirate Ship", "price": 200_000, "reward": 150_000, "fish": {
            "Broken Anchor": ("⚓", "Junk", 5, 60),
            "Jellyfish": ("🪼", "Common", 50, 5),
            "Oyster": ("🦪", "Common", 58, 0.5),
            "Lanternfish": ("🏮", "Uncommon", 120, 1),
            "Octopus": ("🐙", "Uncommon", 135, 20),
            "Sunken Treasure": ("🧰", "Rare", 380, 45),
            "Whale": ("🐋", "Epic", 1400, 40_000),
            "Kraken": ("🦑", "Legendary", 7500, 90_000),
        },
    },
}
RODS = [  # (name, price, luck)
    ("Wooden Stick", 0, 1),
    ("Bamboo Rod", 3000, 1.1),
    ("Fiberglass Rod", 15_000, 1.2),
    ("Carbon Rod", 60_000, 1.32),
    ("Legendary Rod", 250_000, 1.45),
]
BAIT_LUCK = 1.25  # Multiplies the rod's luck
BAIT_AMOUNT = 25
BAIT_PRICE = 250  # Barely worth it in the Pond, and better in the other places
BITE_DELAY = (2, 6)  # Seconds until a bite
REEL_TIME = 5  # Seconds to react
LATE_CLICK_TIME = 2  # Ignore clicks this soon after a fish got away, so they don't cast again
VIEW_TIMEOUT = 600

fishing_users = set()  # User IDs with a line in the water


def load_angler(user_id):
    return {
        "place": "Pond", "places": ["Pond"], "rod": 0, "bait": 0,
        "bag": {},  # Fish -> [amount, total coins]
        "caught": {},  # Fish -> [amount, heaviest kg]
        "rewards": [],  # Places whose reward was paid
        **load_data(f"fishing:{user_id}", {}),
    }


def save_angler(user_id, angler):
    save_data(f"fishing:{user_id}", angler)


def rarity_weights(luck):
    """Luck counts more the rarer it is, and makes junk less common."""
    return {name: weight * luck ** (tier - 1) for tier, (name, (weight, _, _)) in enumerate(RARITIES.items())}


def pick_fish(place, luck):
    """(name, kg, coins) of a random fish."""
    weights = rarity_weights(luck)
    rarity = random.choices(list(weights), weights=list(weights.values()))[0]
    fish = PLACES[place]["fish"]
    name = random.choice([name for name, data in fish.items() if data[1] == rarity])
    _, _, coins, kg = fish[name]
    size = random.triangular(0.6, 1.6, 0.8)  # 1 on average
    return name, max(round(kg * size, 2), 0.01), max(round(coins * size), 1)


def start_cast(user_id):
    """Use up a bait. Returns (place, luck) for this cast."""
    with transaction():
        angler = load_angler(user_id)
        luck = RODS[angler["rod"]][2]
        if angler["bait"]:
            angler["bait"] -= 1
            luck *= BAIT_LUCK
            save_angler(user_id, angler)
    return angler["place"], luck


def catch_fish(user_id, place, luck):
    """Catch a fish and save it. Returns details for the embed."""
    name, kg, coins = pick_fish(place, luck)
    with transaction():
        angler = load_angler(user_id)
        amount, total = angler["bag"].get(name, (0, 0))
        angler["bag"][name] = [amount + 1, total + coins]
        times, record = angler["caught"].get(name, (0, 0))
        angler["caught"][name] = [times + 1, max(record, kg)]
        reward = 0
        if place not in angler["rewards"] and all(fish in angler["caught"] for fish in PLACES[place]["fish"]):
            reward = PLACES[place]["reward"]
            angler["rewards"].append(place)
            update_balance(user_id, coins=reward)
        save_angler(user_id, angler)
    return {
        "place": place, "name": name, "kg": kg, "coins": coins, "new": not times,
        "record": bool(times) and kg > record, "reward": reward,
    }


def sell_fish(user_id):
    """Sell the whole bag. Returns (amount, coins)."""
    with transaction():
        angler = load_angler(user_id)
        amount, coins = bag_totals(angler)
        if not amount:
            raise ValueError("Your bag is empty. Catch something first!")
        angler["bag"] = {}
        save_angler(user_id, angler)
        update_balance(user_id, coins=coins)
    return amount, coins


def bag_totals(angler):
    return sum(amount for amount, _ in angler["bag"].values()), sum(coins for _, coins in angler["bag"].values())


def shop_items(angler):
    """What they can buy now: ID -> (emoji, name, price, description)."""
    items = {}
    items["bait"] = (
        "🪱", f"{BAIT_AMOUNT} bait", BAIT_PRICE,
        f"+{BAIT_LUCK - 1:.0%} luck. Each cast uses one, and it pays off more in better places"
    )
    if angler["rod"] + 1 < len(RODS):
        name, price, luck = RODS[angler["rod"] + 1]
        items[f"rod:{angler['rod'] + 1}"] = ("🎣", name, price, f"+{luck - 1:.0%} luck, instead of "
                                                                f"+{RODS[angler['rod']][2] - 1:.0%}")
    for place, data in PLACES.items():
        if place not in angler["places"]:
            items[f"boat:{place}"] = ("⛵", data["boat"], data["price"], f"Fish in the {place}, with more valuable fish")
    return items


def buy_item(user_id, item, price):
    """Buy at the shown price. Returns a message. ValueErrors are shown to the user."""
    with transaction():
        angler = load_angler(user_id)
        offer = shop_items(angler).get(item)
        if not offer or offer[2] != price:  # Already bought in another panel
            raise ValueError("That offer changed. Open the shop again.")
        emoji, name, _, _ = offer
        if not update_balance(user_id, coins=-price):
            raise ValueError(f"{name} costs 🪙 {fmt(price)}, but you only have 🪙 {fmt(get_balance(user_id)[0])}.")
        kind, _, value = item.partition(":")
        if kind == "bait":
            angler["bait"] += BAIT_AMOUNT
        elif kind == "rod":
            angler["rod"] = int(value)
        else:
            angler["places"].append(value)
            angler["place"] = value
        save_angler(user_id, angler)
    text = f"{emoji} You bought **{name}** for 🪙 {fmt(price)}!"
    return text + (f" Welcome to the {value}." if kind == "boat" else "")


def travel(user_id, place):
    with transaction():
        angler = load_angler(user_id)
        if place not in angler["places"]:
            data = PLACES[place]
            raise ValueError(f"You need the **{data['boat']}** to go there. It costs 🪙 {fmt(data['price'])} in the shop.")
        angler["place"] = place
        save_angler(user_id, angler)


def fish_embed(user, text, color=None):
    """The main panel."""
    angler = load_angler(user.id)
    place = PLACES[angler["place"]]
    embed = user_embed(user, f"🎣 Fishing  ·  {place['emoji']} {angler['place']}", text, color or discord.Color.blue())
    amount, coins = bag_totals(angler)
    rod, _, luck = RODS[angler["rod"]]
    embed.add_field(name="Rod", value=f"{rod}\n+{luck - 1:.0%} luck", inline=True)
    embed.add_field(name="Bait", value=f"🪱 {fmt(angler['bait'])}", inline=True)
    embed.add_field(name="Bag", value=f"{fmt(amount)} fish\n🪙 {fmt(coins)}", inline=True)
    return embed


def catch_embed(user, catch):
    emoji, rarity, _, _ = PLACES[catch["place"]]["fish"][catch["name"]]
    _, icon, color = RARITIES[rarity]
    lines = [
        f"# {emoji} {catch['name']}",
        f"{icon} {rarity}  ·  {catch['kg']:,g} kg  ·  worth 🪙 **{fmt(catch['coins'])}**",
    ]
    if catch["new"]:
        lines.append("✨ New in your collection!")
    elif catch["record"]:
        lines.append("📏 Your heaviest one yet!")
    if catch["reward"]:
        lines.append(f"🏆 **You caught everything in the {catch['place']}!** Reward: 🪙 **{fmt(catch['reward'])}**")
    return fish_embed(user, "\n".join(lines), color)


def shop_embed(user, notice=None):
    angler = load_angler(user.id)
    lines = [notice, ""] if notice else []
    for emoji, name, price, description in shop_items(angler).values():
        lines.append(f"{emoji} **{name}**  ·  🪙 {fmt(price)}\n-# {description}")
    embed = user_embed(user, "🛒 Fishing shop", "\n".join(lines), discord.Color.gold())
    embed.add_field(name="Balance", value=f"🪙 {fmt(get_balance(user.id)[0])}", inline=True)
    embed.add_field(name="Rod", value=RODS[angler["rod"]][0], inline=True)
    embed.add_field(name="Bait", value=f"🪱 {fmt(angler['bait'])}", inline=True)
    return embed


def collection_embed(user):
    caught = load_angler(user.id)["caught"]
    total = sum(len(data["fish"]) for data in PLACES.values())
    embed = user_embed(
        user, "📖 Fish collection",
        f"{progress_bar(len(caught), total)}  **{len(caught)}** / {total}\n"
        "Catch everything in a place for a one-time reward.", discord.Color.gold()
    )
    for place, data in PLACES.items():
        lines = []
        for name, (emoji, rarity, _, _) in data["fish"].items():
            icon = RARITIES[rarity][1]
            if name in caught:
                times, record = caught[name]
                lines.append(f"{icon} {emoji} **{name}**  ×{fmt(times)}  ·  best {record:,g} kg")
            else:
                lines.append(f"{icon} ❔ {rarity}")
        done = all(name in caught for name in data["fish"])
        embed.add_field(
            name=f"{data['emoji']} {place}  ·  {'✅ ' if done else ''}🪙 {fmt(data['reward'])}",
            value="\n".join(lines), inline=False
        )
    return embed


class OwnerView(discord.ui.View):
    """A page of the panel that only its owner can use."""

    def __init__(self, user):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.user = user
        self.interaction = None  # The last one that can edit the message

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user.id:
            return True
        await send_error(interaction, "This isn't your fishing spot. Start your own with `/fish`.")
        return False

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)

    async def on_timeout(self):
        try:
            await self.interaction.edit_original_response(view=None)
        except discord.HTTPException:  # Deleted, or too old to edit
            pass

    async def show(self, interaction, embed, view=None):
        """Update the message, and switch to another page if there is one."""
        view = view or self
        await interaction.response.edit_message(embed=embed, view=view)
        view.interaction = interaction
        if view is not self:
            self.stop()


class FishView(OwnerView):
    def __init__(self, user):
        super().__init__(user)
        self.reeled = None  # Set when they react to a bite
        self.cast = None  # (place, luck) while a fish is on the hook
        self.ignore_until = 0
        self.refresh()

    def refresh(self, status="idle"):
        """Show the buttons for idle, waiting or bite."""
        label, emoji, style = {
            "idle": ("Cast", "🎣", discord.ButtonStyle.primary),
            "waiting": ("Waiting...", "🌊", discord.ButtonStyle.secondary),
            "bite": ("Reel in!", "❗", discord.ButtonStyle.success),
        }[status]
        self.cast_button.label, self.cast_button.emoji, self.cast_button.style = label, emoji, style
        for item in self.children:
            item.disabled = status != "idle"
        self.cast_button.disabled = status == "waiting"

        angler = load_angler(self.user.id)
        if not angler["bag"]:
            self.sell_button.disabled = True
        self.place_select.options = [
            discord.SelectOption(
                label=place, emoji=data["emoji"], default=place == angler["place"],
                description=None if place in angler["places"] else f"🔒 Needs the {data['boat']} from the shop"
            ) for place, data in PLACES.items()
        ]

    async def fish(self, interaction):
        """One cast, from the click until the fish is caught or gone."""
        if self.user.id in fishing_users:
            raise ValueError("Your line is already in the water.")
        fishing_users.add(self.user.id)
        try:
            cast = start_cast(self.user.id)
            self.refresh("waiting")
            await self.show(interaction, fish_embed(self.user, "# 🌊 🌊 🌊\nWaiting for a bite..."))
            await asyncio.sleep(random.uniform(*BITE_DELAY))

            self.reeled = asyncio.Event()
            self.cast = cast
            self.refresh("bite")
            await interaction.edit_original_response(
                embed=fish_embed(self.user, "# ❗ A bite! ❗\nReel it in, quick!", discord.Color.orange()), view=self
            )
            try:
                await asyncio.wait_for(self.reeled.wait(), REEL_TIME)
            except asyncio.TimeoutError:
                pass
            if self.cast:  # Nobody reeled it in
                self.cast = None
                self.ignore_until = time.monotonic() + LATE_CLICK_TIME
                self.refresh()
                await interaction.edit_original_response(
                    embed=fish_embed(self.user, "# 💨 It got away!\nPress **Reel in!** faster next time."), view=self
                )
        finally:
            self.cast = None
            fishing_users.discard(self.user.id)
            self.refresh()

    async def reel(self, interaction):
        (place, luck), self.cast = self.cast, None
        catch = catch_fish(self.user.id, place, luck)
        fishing_users.discard(self.user.id)
        self.reeled.set()
        self.refresh()
        await self.show(interaction, catch_embed(self.user, catch))

    @discord.ui.button(label="Cast", emoji="🎣", style=discord.ButtonStyle.primary)
    async def cast_button(self, interaction, button):
        if self.cast:
            await self.reel(interaction)
        elif button.disabled or time.monotonic() < self.ignore_until:  # A double or late click
            await interaction.response.defer()
        else:
            await self.fish(interaction)

    @discord.ui.button(label="Sell all", emoji="🪙", style=discord.ButtonStyle.success)
    async def sell_button(self, interaction, button):
        amount, coins = sell_fish(self.user.id)
        self.refresh()
        await self.show(interaction, fish_embed(
            self.user, f"💰 You sold **{fmt(amount)}** fish for 🪙 **{fmt(coins)}**!\n"
                       f"Your balance: 🪙 {fmt(get_balance(self.user.id)[0])}", discord.Color.green()
        ))

    @discord.ui.button(label="Shop", emoji="🛒", style=discord.ButtonStyle.secondary)
    async def shop_button(self, interaction, button):
        await self.show(interaction, shop_embed(self.user), ShopView(self.user))

    @discord.ui.button(label="Collection", emoji="📖", style=discord.ButtonStyle.secondary)
    async def collection_button(self, interaction, button):
        await self.show(interaction, collection_embed(self.user), BackView(self.user))

    @discord.ui.select(placeholder="Choose where to fish", options=[discord.SelectOption(label="Pond")])
    async def place_select(self, interaction, select):
        travel(self.user.id, select.values[0])
        self.refresh()
        await self.show(interaction, start_embed(self.user))


class BackView(OwnerView):
    @discord.ui.button(label="Back to fishing", emoji="🎣", style=discord.ButtonStyle.primary, row=1)
    async def back_button(self, interaction, button):
        await self.show(interaction, start_embed(self.user), FishView(self.user))


class ShopView(BackView):
    def __init__(self, user):
        super().__init__(user)
        self.refresh()

    def refresh(self):
        self.buy_select.options = [
            discord.SelectOption(label=name, value=f"{item}|{price}", emoji=emoji, description=f"{fmt(price)} coins")
            for item, (emoji, name, price, _) in shop_items(load_angler(self.user.id)).items()
        ]

    @discord.ui.select(placeholder="Choose something to buy", options=[discord.SelectOption(label="Bait")], row=0)
    async def buy_select(self, interaction, select):
        item, price = select.values[0].split("|")
        notice = buy_item(self.user.id, item, int(price))
        self.refresh()
        await self.show(interaction, shop_embed(self.user, notice))


def start_embed(user):
    return fish_embed(
        user, f"Press **Cast**, wait for a bite, then press **Reel in!** within {REEL_TIME} seconds.\n"
              "Sell your fish to buy better rods, bait and boats."
    )


@bot.tree.command(name="fish", description="Go fishing, sell your catch and upgrade your gear 🎣")
@app_commands.guild_only()
async def fish(interaction: discord.Interaction):
    view = FishView(interaction.user)
    await interaction.response.send_message(embed=start_embed(interaction.user), view=view)
    view.interaction = interaction
