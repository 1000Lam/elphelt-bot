# elphelt-bot
A bot for my server but i put it here so i can git pull

# Feature
- /achievement check for achievement and reward role for those who complete it
- /balance check user balance for coins and dailies
- /blackjack bet and play blackjack
- /blackjackstats a command for checking how much you far gone
- /daily collect reward reset every 24 hour
- /leaderboard show the top 10 richest user
- /music show the music player and queue
- /play play a song by name, YouTube link or SoundCloud link. Songs are saved in music_cache (up to 2 GB), which is cleared when the bot starts, every 3 hours, and past 100 songs
- /stocks virtual stocks for money-making, trade with !stockbuy and !stocksell
- /tempvc open a panel to create a voice channel (size, name), then edit, lock or delete it. Empty channels are deleted automatically

# Setup
- copy .env.example to .env and fill it in
- pip install -r requirements.txt
- for music, also install FFmpeg and Deno or Node.js
- python app.py
