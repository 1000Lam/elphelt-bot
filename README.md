# elphelt-bot
A Discord bot with music, temporary voice channels, levels, blackjack and a small coin economy.

# Features
Use `/help` in Discord to see every command.

**Music**
- `/play` play a song by name, YouTube link or SoundCloud link
- `/music` show the player and queue, with buttons to pause, skip, loop, shuffle and stop

The bot leaves when the queue stays empty for 3 minutes, or 15 seconds after everyone has left or deafened themselves. Songs are saved in `music_cache` (up to 2 GB), which is cleared when the bot starts, every 3 hours, and past 100 songs.

**Voice channels**
- `/tempvc` open a panel to create a voice channel (size, name), then edit, lock or delete it. Channels left empty for 5 minutes are deleted automatically

**Levels**

Chatting earns 15 XP, at most once a minute, and 2 more each time you keep chatting, up to 25. The bonus resets after 5 quiet minutes. Being in a voice channel with someone else earns 10 XP a minute, unless you are deafened or in the AFK channel.
- `/rank` see your level, XP and today's salary
- `/levels` show the 10 highest levels in the server
- `/salary` claim yesterday's pay: up to 500 coins, plus 100 per level. Earning 300 XP in a day gives the full amount, and less gives a matching share. Days end at midnight UTC+7

**Coins and games**
- `/daily` claim a reward every 24 hours
- `/balance` check your coins and dailies
- `/leaderboard` show the 10 richest users
- `/blackjack` bet coins on a game of blackjack
- `/blackjackstats` see your wins, losses and profit
- `/stocks` show the virtual stock market. Pick a stock to privately see its graph and your profit, and to buy or sell it. You can also trade with `!stockbuy <number or name> <amount>` and `!stocksell <number or name> <amount>`, where the amount can be a number, `half` or `max`
- `/achievement` see your achievements and claim their roles

**Admin**
- `!say <text>` make the bot say something. Only for the users in `ALLOWED_USERS`

# Setup
You need Python 3.11 or newer. For music, also install [FFmpeg](https://ffmpeg.org/download.html), and [Deno](https://deno.com) or [Node.js](https://nodejs.org).

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications). On its **Bot** page, copy the token and turn on **Server Members Intent** and **Message Content Intent**.
2. Invite the bot with the `bot` and `applications.commands` scopes and these permissions: View Channels, Send Messages, Embed Links, Manage Channels, Manage Roles, Manage Messages, Connect and Speak.
3. Download the bot and install its packages:
   ```
   git clone https://github.com/1000Lam/elphelt-bot.git
   cd elphelt-bot
   pip install -r requirements.txt
   ```
4. Copy `.env.example` to `.env` and fill it in. Never share your `.env`, because anyone with the token controls your bot.
5. Run `python app.py`

To copy an ID for `.env`, turn on Developer Mode in Discord's settings, then right-click the server, category or user.

# Notes
- `app.py` starts the bot, `core.py` has the settings and shared helpers, and each feature has its own file in `features`.
- Coins, stats and stocks are saved in `.json` files next to `app.py`, and levels in `levels.db`. Back them up if you care about them.
- `voice_fix.py` makes voice work with discord.py 2.7.1, which is why `requirements.txt` asks for that exact version.
- You are responsible for following the terms of the sites you play music from.

# License
[MIT](LICENSE)
