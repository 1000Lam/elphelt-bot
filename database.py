"""All saved data, in bot.db."""
import json
import os
import sqlite3
from contextlib import contextmanager

from core import BASE_DIR

db = sqlite3.connect(os.path.join(BASE_DIR, "bot.db"))
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode = WAL")
db.execute("PRAGMA synchronous = NORMAL")

TABLES = (
    """CREATE TABLE wallets (
        user_id INTEGER PRIMARY KEY, coins INTEGER NOT NULL, dailes INTEGER NOT NULL DEFAULT 0,
        pirate_tokens INTEGER NOT NULL DEFAULT 0, captain_until INTEGER NOT NULL DEFAULT 0,
        last_daily REAL NOT NULL DEFAULT 0
    )""",
    # cost is what they paid, or NULL if unknown
    """CREATE TABLE shares (
        user_id INTEGER, stock TEXT, amount INTEGER NOT NULL, cost INTEGER, PRIMARY KEY (user_id, stock)
    )""",
    "CREATE TABLE levels (user_id INTEGER PRIMARY KEY, xp INTEGER NOT NULL)",
    """CREATE TABLE activity (
        user_id INTEGER, day TEXT, xp INTEGER NOT NULL, claimed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
    )""",
    # JSON for things that are always read and saved whole
    "CREATE TABLE saved_data (name TEXT PRIMARY KEY, data TEXT NOT NULL)",
)


@contextmanager
def transaction():
    """Save everything inside together, or nothing if it fails. Can be nested. Never await inside."""
    if db.in_transaction:
        yield
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def load_data(name, default=None):
    row = db.execute("SELECT data FROM saved_data WHERE name = ?", (name,)).fetchone()
    return json.loads(row["data"]) if row else default


def save_data(name, data):
    with transaction():
        db.execute("INSERT OR REPLACE INTO saved_data VALUES (?, ?)", (name, json.dumps(data)))


def delete_data(name):
    with transaction():
        db.execute("DELETE FROM saved_data WHERE name = ?", (name,))


def find_data(prefix):
    """{name without the prefix: data} for every name that starts with it."""
    end = prefix[:-1] + chr(ord(prefix[-1]) + 1)  # A range uses the index, so other data isn't read
    rows = db.execute("SELECT name, data FROM saved_data WHERE name >= ? AND name < ?", (prefix, end))
    return {row["name"][len(prefix):]: json.loads(row["data"]) for row in rows}


def import_old_files():
    """Copy the data from before bot.db. The old files are left as they were."""
    def read(name):
        try:
            with open(os.path.join(BASE_DIR, name), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    claims = read("lastclaim.json")
    wallets = read("wallets.json")
    for user_id in {**wallets, **claims}:
        wallet = wallets.get(user_id, {})
        db.execute("INSERT INTO wallets VALUES (?, ?, ?, ?, ?, ?)", (
            int(user_id), wallet.get("coins", 2500), wallet.get("dailes", 0), wallet.get("pirate_tokens", 0),
            wallet.get("captain_until", 0), claims.get(user_id, 0)
        ))

    costs = read("stock_costs.json")
    for user_id, portfolio in read("portfolio.json").items():
        for stock, amount in portfolio.items():
            if amount:
                cost = costs.get(user_id, {}).get(stock)
                db.execute("INSERT INTO shares VALUES (?, ?, ?, ?)", (int(user_id), stock, amount, cost))

    for name, file in (("stock_prices", "stock_prices.json"), ("temp_vcs", "temp_vc_data.json")):
        save_data(name, read(file))
    for prefix, file in (("blackjack", "blackjack_stats.json"), ("slot_run", "slot_runs.json")):
        for user_id, data in read(file).items():
            save_data(f"{prefix}:{user_id}", data)

    levels_file = os.path.join(BASE_DIR, "levels.db")
    if os.path.exists(levels_file):
        old_levels = sqlite3.connect(levels_file)
        db.executemany("INSERT INTO levels VALUES (?, ?)", old_levels.execute("SELECT user_id, xp FROM levels"))
        db.executemany(
            "INSERT INTO activity VALUES (?, ?, ?, ?)",
            old_levels.execute("SELECT user_id, day, xp, claimed FROM activity")
        )
        old_levels.close()


if not db.execute("PRAGMA user_version").fetchone()[0]:  # First start with bot.db
    with transaction():
        for table in TABLES:
            db.execute(table)
        import_old_files()
        db.execute("PRAGMA user_version = 1")
    print("✅ Created bot.db")
