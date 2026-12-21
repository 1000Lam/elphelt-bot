# elphelt-bot
A Discord bot with music, temporary voice channels, blackjack and a small coin economy.

# Features
**Music**
- `/play` play a song by name, YouTube link or SoundCloud link
- `/music` show the player and queue, with buttons to pause, skip, loop, shuffle and stop

The bot leaves when the queue stays empty for 3 minutes, or 15 seconds after everyone has left or deafened themselves. Songs are saved in `music_cache` (up to 2 GB), which is cleared when the bot starts, every 3 hours, and past 100 songs.

**Voice channels**
- `/tempvc` open a panel to create a voice channel (size, name), then edit, lock or delete it. Channels left empty for 5 minutes are deleted automatically

**Coins and games**
- `/daily` claim a reward every 24 hours
- `/balance` check your coins and dailies
- `/leaderboard` show the 10 richest users
- `/blackjack` bet coins on a game of blackjack
- `/blackjackstats` see your wins, losses and profit
- `/stocks` view the virtual stock market. Trade with `!stockbuy <number or name> <amount>` and `!stocksell <number or name> <amount>`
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
- Coins, stats and stocks are saved in `.json` files next to `app.py`. Back them up if you care about them.
- `voice_fix.py` makes voice work with discord.py 2.7.1, which is why `requirements.txt` asks for that exact version.
- You are responsible for following the terms of the sites you play music from.

# License
[MIT](LICENSE)
