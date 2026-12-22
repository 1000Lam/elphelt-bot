"""/fishingtrip."""
import random
import time
import traceback

import discord
from discord import app_commands
from discord.ext import tasks

from core import PanelView, bot, find_channel_and_user, fmt, post_result, progress_bar, user_embed
from database import find_data, load_data, save_data, transaction
from features.economy import get_coins, update_balance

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
BAIT_PRICE = 10  # Each. Barely worth it in the Pond, and better in the other places
BAIT_PACKS = (25, 100)
CATCH_TIME = 60  # Seconds per catch
TRIP_CATCHES = 480  # 8 hours
VIEW_TIMEOUT = 600


def load_angler(user_id):
    """Their saved data, with every catch up to now added to the bag."""
    angler = {
        "place": "Pond", "places": ["Pond"], "rod": 0, "bait": 0,
        "bag": {},  # Fish -> [amount, total coins]
        "caught": {},  # Fish -> [amount, heaviest kg]
        "rewards": [],  # Places whose reward was paid
        "trip": None,  # The current one, see start_trip()
        "last_trip": None,
        **load_data(f"fishing:{user_id}", {}),
    }
    trip = angler["trip"]
    if trip:
        due = min(int((time.time() - trip["start"]) // CATCH_TIME), TRIP_CATCHES)
        if due > trip["done"]:
            with transaction():
                while trip["done"] < due:
                    catch_fish(user_id, angler)
                if trip["done"] >= TRIP_CATCHES:
                    finish_trip(angler)
                save_angler(user_id, angler)
    return angler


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


def bait_profit(place, luck):
    """Extra coins one bait earns on average, before its price."""
    def average_coins(luck):
        weights = rarity_weights(luck)
        total = 0
        for rarity, weight in weights.items():
            coins = [data[2] for data in PLACES[place]["fish"].values() if data[1] == rarity]
            total += weight * sum(coins) / len(coins)
        return total / sum(weights.values())

    return average_coins(luck * BAIT_LUCK) - average_coins(luck)


def catch_fish(user_id, angler):
    """Add the trip's next catch to the angler, without saving it."""
    trip = angler["trip"]
    place = trip["place"]
    luck = RODS[angler["rod"]][2]
    if angler["bait"]:
        angler["bait"] -= 1
        luck *= BAIT_LUCK
    name, kg, coins = pick_fish(place, luck)

    amount, total = angler["bag"].get(name, (0, 0))
    angler["bag"][name] = [amount + 1, total + coins]
    times, record = angler["caught"].get(name, (0, 0))
    angler["caught"][name] = [times + 1, max(record, kg)]

    trip["done"] += 1
    trip["coins"] += coins
    trip["found"][name] = trip["found"].get(name, 0) + 1
    if not trip["best"] or coins > trip["best"][2]:
        trip["best"] = [name, kg, coins]
    if not times:
        trip["new"].append(name)
    if place not in angler["rewards"] and all(fish in angler["caught"] for fish in PLACES[place]["fish"]):
        angler["rewards"].append(place)
        trip["reward"] = PLACES[place]["reward"]
        update_balance(user_id, coins=trip["reward"])


def start_trip(user_id, channel_id):
    with transaction():
        angler = load_angler(user_id)
        if angler["trip"]:
            raise ValueError("You're already on a trip. See it with `/fishingtrip`.")
        angler["trip"] = {
            "place": angler["place"], "start": time.time(), "channel_id": channel_id, "reminder": False,
            "done": 0, "coins": 0, "reward": 0,
            "found": {},  # Fish -> amount
            "best": None,  # [fish, kg, coins]
            "new": [],  # Fish they never caught before
        }
        save_angler(user_id, angler)


def finish_trip(angler):
    """Bring them back, without saving it. The result is posted if they caught anything."""
    trip, angler["trip"] = angler["trip"], None
    if trip["done"]:
        angler["last_trip"] = {**trip, "posted": False}


def end_trip(user_id):
    """Come back early. Returns False if the trip was already over."""
    with transaction():
        angler = load_angler(user_id)
        if not angler["trip"]:
            return False
        finish_trip(angler)
        save_angler(user_id, angler)
    return True


def toggle_reminder(user_id):
    with transaction():
        angler = load_angler(user_id)
        if angler["trip"]:
            angler["trip"]["reminder"] = not angler["trip"]["reminder"]
            save_angler(user_id, angler)


def sell_fish(user_id):
    """Sell the whole bag. Returns (amount, coins)."""
    with transaction():
        angler = load_angler(user_id)
        amount, coins = bag_totals(angler)
        if not amount:
            raise ValueError("Your bag is empty. " + (
                "Your next fish is less than a minute away." if angler["trip"] else "Start a trip first!"
            ))
        angler["bag"] = {}
        save_angler(user_id, angler)
        update_balance(user_id, coins=coins)
    return amount, coins


def bag_totals(angler):
    return sum(amount for amount, _ in angler["bag"].values()), sum(coins for _, coins in angler["bag"].values())


def current_place(angler):
    """Where they are, or where the next trip goes."""
    return angler["trip"]["place"] if angler["trip"] else angler["place"]


def catches_left(angler):
    return TRIP_CATCHES - (angler["trip"]["done"] if angler["trip"] else 0)


def shop_items(angler):
    """What they can buy now: ID -> (emoji, name, price, description)."""
    items = {}
    for amount in BAIT_PACKS:
        items[f"bait:{amount}"] = ("🪱", f"{amount} bait", amount * BAIT_PRICE, f"Enough for {amount} catches")
    missing = catches_left(angler) - angler["bait"]
    if missing > 0:
        items[f"bait:{missing}"] = (
            "🪱", f"{fmt(missing)} bait", missing * BAIT_PRICE,
            "Enough for the rest of this trip" if angler["trip"] else "Enough for a whole trip"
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
    """Buy at the shown price. Works from the next catch. Returns a message. ValueErrors are shown to the user."""
    kind, _, value = item.partition(":")
    with transaction():
        angler = load_angler(user_id)
        if kind == "bait":  # Always available. The amount for a whole trip changes while they look at the shop
            emoji, name = "🪱", f"{fmt(int(value))} bait"
        else:
            offer = shop_items(angler).get(item)
            if not offer:  # Already bought in another panel
                raise ValueError("That offer changed. Open the shop again.")
            emoji, name, _, _ = offer
        if not update_balance(user_id, coins=-price):
            raise ValueError(f"{name} costs 🪙 {fmt(price)}, but you only have 🪙 {fmt(get_coins(user_id))}.")
        if kind == "bait":
            angler["bait"] += int(value)
        elif kind == "rod":
            angler["rod"] = int(value)
        else:
            angler["places"].append(value)
            angler["place"] = value
        save_angler(user_id, angler)
    text = f"{emoji} You bought **{name}** for 🪙 {fmt(price)}!"
    if kind == "boat":
        text += f" Your next trip goes to the {value}."
    return text


def travel(user_id, place):
    with transaction():
        angler = load_angler(user_id)
        if place not in angler["places"]:
            data = PLACES[place]
            raise ValueError(f"You need the **{data['boat']}** to go there. It costs 🪙 {fmt(data['price'])} in the shop.")
        angler["place"] = place
        save_angler(user_id, angler)


def fish_text(place, name):
    emoji, rarity, _, _ = PLACES[place]["fish"][name]
    return f"{RARITIES[rarity][1]} {emoji} **{name}**"


def best_text(trip):
    name, kg, coins = trip["best"]
    return f"🏆 Best: {fish_text(trip['place'], name)}, {kg:,g} kg, worth 🪙 {fmt(coins)}"


def extra_lines(trip):
    """New fish and the reward, if any."""
    lines = []
    if trip["new"]:
        lines.append("✨ New: " + ", ".join(fish_text(trip["place"], name) for name in trip["new"]))
    if trip["reward"]:
        lines.append(f"🎉 **Caught everything in the {trip['place']}!** Reward: 🪙 **{fmt(trip['reward'])}**")
    return lines


def menu_text(angler):
    """What they can do before a trip."""
    amount, coins = bag_totals(angler)
    total = sum(len(data["fish"]) for data in PLACES.values())
    lines = [
        f"🚤 **Start trip**: a catch every minute for {TRIP_CATCHES * CATCH_TIME // 3600} hours, even while you're offline",
        "🛒 **Shop**: bait and rods for more luck, and boats to new places",
        f"🪙 **Sell all**: {f'{fmt(amount)} fish worth {fmt(coins)}' if amount else 'your bag is empty'}",
        f"📖 **Collection**: {len(angler['caught'])} / {total} found, with a reward for each place",
        "🗺️ **Place**: pick where to go below",
    ]
    last = angler["last_trip"]
    if last:
        lines += ["", f"**Last trip**: {fmt(last['done'])} fish worth 🪙 {fmt(last['coins'])}", best_text(last)]
    return "\n".join(lines)


def trip_text(angler):
    """How the current trip is going."""
    trip = angler["trip"]
    end = int(trip["start"] + TRIP_CATCHES * CATCH_TIME)
    lines = [
        f"{progress_bar(trip['done'], TRIP_CATCHES)}  **{fmt(trip['done'])}** / {fmt(TRIP_CATCHES)} fish",
        f"Back <t:{end}:R>" + ("  ·  🔔 I'll message you" if trip["reminder"] else ""),
        "",
        f"🪙 Caught this trip: worth **{fmt(trip['coins'])}**",
    ]
    if trip["best"]:
        lines.append(best_text(trip))
    lines += extra_lines(trip)
    if not angler["bait"]:
        lines.append("🪱 No bait. Buy some in the shop for more luck")
    elif angler["bait"] >= catches_left(angler):
        lines.append("🪱 Enough bait for the whole trip")
    else:
        runs_out = int(trip["start"] + (trip["done"] + angler["bait"]) * CATCH_TIME)
        lines.append(f"🪱 Bait runs out <t:{runs_out}:R>")
    lines.append("\n-# Anything you buy works from your next catch. End trip brings you back early, with all your fish.")
    return "\n".join(lines)


def main_embed(user, angler, notice=None):
    """The menu, or the current trip."""
    place = current_place(angler)
    text = trip_text(angler) if angler["trip"] else menu_text(angler)
    embed = user_embed(
        user, f"{'🌊 Out fishing' if angler['trip'] else '🎣 Fishing trip'}  ·  {PLACES[place]['emoji']} {place}",
        f"{notice}\n\n{text}" if notice else text, discord.Color.blue()
    )
    amount, coins = bag_totals(angler)
    rod, _, luck = RODS[angler["rod"]]
    embed.add_field(name="Rod", value=f"{rod}\n+{luck - 1:.0%} luck", inline=True)
    embed.add_field(name="Bait", value=f"🪱 {fmt(angler['bait'])}", inline=True)
    embed.add_field(name="Bag", value=f"{fmt(amount)} fish\n🪙 {fmt(coins)}", inline=True)
    return embed


def result_embed(user, trip):
    """A finished trip, for everyone to see."""
    place = trip["place"]
    minutes = trip["done"] * CATCH_TIME // 60
    lines = [
        f"**{fmt(trip['done'])}** fish worth 🪙 **{fmt(trip['coins'])}** in {minutes // 60}h {minutes % 60}m",
        best_text(trip), *extra_lines(trip)
    ]
    color = RARITIES[PLACES[place]["fish"][trip["best"][0]][1]][2]
    embed = user_embed(user, f"🎣 Trip finished  ·  {PLACES[place]['emoji']} {place}", "\n".join(lines), color)
    catches = [f"{fish_text(place, name)}  ×{fmt(trip['found'][name])}"
               for name in reversed(PLACES[place]["fish"]) if name in trip["found"]]
    embed.add_field(name="Catches", value="\n".join(catches), inline=False)
    return embed


def shop_embed(user, notice=None):
    angler = load_angler(user.id)
    place = current_place(angler)
    profit = bait_profit(place, RODS[angler["rod"]][2])
    lines = [notice, ""] if notice else []
    lines.append(
        f"🪱 Bait gives +{BAIT_LUCK - 1:.0%} luck, and each catch uses one. In the {place} with your rod, one costs "
        f"🪙 {BAIT_PRICE} and earns about 🪙 {profit:.1f} extra."
        + (" ⚠️ **That loses coins**, but still helps to find rare fish." if profit < BAIT_PRICE else "") + "\n"
    )
    for emoji, name, price, description in shop_items(angler).values():
        lines.append(f"{emoji} **{name}**  ·  🪙 {fmt(price)}\n-# {description}")
    embed = user_embed(user, "🛒 Fishing shop", "\n".join(lines), discord.Color.gold())
    embed.add_field(name="Balance", value=f"🪙 {fmt(get_coins(user.id))}", inline=True)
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


class FishingView(PanelView):
    """A page of the private panel."""

    def __init__(self, user):
        super().__init__(VIEW_TIMEOUT)
        self.user = user

    async def show(self, interaction, embed, view):
        """Switch to another page."""
        await interaction.response.edit_message(embed=embed, view=view)
        view.interaction = interaction
        self.stop()

    async def show_main(self, interaction, notice=None):
        angler = load_angler(self.user.id)
        await self.show(interaction, main_embed(self.user, angler, notice), MainView(self.user, angler))


class MainView(FishingView):
    """Buttons for the menu, or for the current trip."""

    def __init__(self, user, angler):
        super().__init__(user)
        trip = angler["trip"]
        for item in (self.start_button, self.place_select) if trip else (
            self.refresh_button, self.reminder_button, self.end_button
        ):
            self.remove_item(item)
        self.sell_button.disabled = not angler["bag"] and not trip  # Fish keep coming while this is open
        if trip and trip["reminder"]:
            self.reminder_button.label = "Reminder on"
            self.reminder_button.style = discord.ButtonStyle.success
        self.place_select.options = [
            discord.SelectOption(
                label=place, emoji=data["emoji"], default=place == angler["place"],
                description=None if place in angler["places"] else f"🔒 Needs the {data['boat']} from the shop"
            ) for place, data in PLACES.items()
        ]

    @discord.ui.button(label="Start trip", emoji="🚤", style=discord.ButtonStyle.primary, row=0)
    async def start_button(self, interaction, button):
        start_trip(self.user.id, interaction.channel_id)
        await self.show_main(interaction, "🚤 **You're off!** I'll post your catch in this channel when you're back.")

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.primary, row=0)
    async def refresh_button(self, interaction, button):
        await self.show_main(interaction)

    @discord.ui.button(label="Shop", emoji="🛒", style=discord.ButtonStyle.secondary, row=0)
    async def shop_button(self, interaction, button):
        await self.show(interaction, shop_embed(self.user), ShopView(self.user))

    @discord.ui.button(label="Sell all", emoji="🪙", style=discord.ButtonStyle.success, row=0)
    async def sell_button(self, interaction, button):
        amount, coins = sell_fish(self.user.id)
        await self.show_main(
            interaction, f"💰 You sold **{fmt(amount)}** fish for 🪙 **{fmt(coins)}**! "
                         f"Your balance: 🪙 {fmt(get_coins(self.user.id))}"
        )

    @discord.ui.button(label="Collection", emoji="📖", style=discord.ButtonStyle.secondary, row=0)
    async def collection_button(self, interaction, button):
        await self.show(interaction, collection_embed(self.user), BackView(self.user))

    @discord.ui.button(label="Set reminder", emoji="🔔", style=discord.ButtonStyle.secondary, row=1)
    async def reminder_button(self, interaction, button):
        toggle_reminder(self.user.id)
        await self.show_main(interaction)

    @discord.ui.button(label="End trip", emoji="⚓", style=discord.ButtonStyle.danger, row=1)
    async def end_button(self, interaction, button):
        ended = end_trip(self.user.id)
        await self.show_main(interaction, "⚓ You came back early." if ended else None)
        await post_trip(self.user.id)

    @discord.ui.select(placeholder="Choose where to fish", options=[discord.SelectOption(label="Pond")], row=2)
    async def place_select(self, interaction, select):
        travel(self.user.id, select.values[0])
        await self.show_main(interaction)


class BackView(FishingView):
    @discord.ui.button(label="Back", emoji="🎣", style=discord.ButtonStyle.primary, row=1)
    async def back_button(self, interaction, button):
        await self.show_main(interaction)


class ShopView(BackView):
    def __init__(self, user):
        super().__init__(user)
        self.buy_select.options = [
            discord.SelectOption(label=name, value=f"{item}|{price}", emoji=emoji, description=f"{fmt(price)} coins")
            for item, (emoji, name, price, _) in shop_items(load_angler(user.id)).items()
        ]

    @discord.ui.select(placeholder="Choose something to buy", options=[discord.SelectOption(label="Bait")], row=0)
    async def buy_select(self, interaction, select):
        item, price = select.values[0].split("|")
        notice = buy_item(self.user.id, item, int(price))
        await self.show(interaction, shop_embed(self.user, notice), ShopView(self.user))


async def post_trip(user_id):
    """Post the result of a finished trip in the channel it started in, once."""
    with transaction():
        angler = load_angler(user_id)
        trip = angler["last_trip"]
        if not trip or trip["posted"]:
            return
        trip["posted"] = True  # The menu still shows it if posting fails
        save_angler(user_id, angler)

    channel, user = await find_channel_and_user(trip["channel_id"], user_id)
    await post_result(channel, user, "🎣", "fishing trip", result_embed(user, trip), trip["reminder"])


@tasks.loop(minutes=1)
async def fishing_task():
    """Post trips that finished, also while the bot was offline."""
    for user_id, angler in find_data("fishing:").items():
        last = angler.get("last_trip")
        if not angler.get("trip") and (not last or last["posted"]):
            continue
        try:
            await post_trip(int(user_id))
        except Exception:
            traceback.print_exc()


@bot.tree.command(name="fishingtrip", description="Go on a fishing trip, or check on yours 🎣")
@app_commands.guild_only()
async def fishingtrip(interaction: discord.Interaction):
    angler = load_angler(interaction.user.id)
    view = MainView(interaction.user, angler)
    await interaction.response.send_message(embed=main_embed(interaction.user, angler), view=view, ephemeral=True)
    view.interaction = interaction
