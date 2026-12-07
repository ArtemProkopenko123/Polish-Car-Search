# Car Finder PL

A Telegram bot that watches [otomoto.pl](https://www.otomoto.pl) and [olx.pl](https://www.olx.pl) for you and sends new car listings to your chat a few minutes after they appear.

Good deals on Polish car sites can sell within hours. Refreshing the same filtered search all day gets old fast, so this bot does it for you. Set up a search on the site, send the link to the bot, and every new listing that matches shows up in Telegram with the title, price, year, mileage, engine and location. A message looks like this (example data):

```
🚗 Toyota Corolla 1.8 Hybrid
💰 89 900 PLN
⚙️ 2021 • 45 000 km • Hybryda • Automatyczna
📍 Kraków (Małopolskie)
🔎 Otomoto: toyota/corolla
Open listing
```

## How it works

- You manage searches from Telegram. Send any otomoto or OLX search URL and the bot adds it.
- When you add a search, the bot records the listings already in it and stays quiet. After that, you only get listings that are new.
- It always sorts results newest first, even if your link sorts by price, so fresh listings never fall off page one.
- It sends at most `max_messages_per_run` messages per check (15 by default). Anything over the limit goes out on the next check.
- If a search fails 3 times in a row (blocked request, site layout change), the bot warns you in the chat.
- It only answers commands from your own chat ID, so nobody else can change your searches.
- It is a plain Python scraper with two dependencies (`requests`, `beautifulsoup4`). No paid APIs, no LLM.

## Bot commands

| Command | What it does |
|---|---|
| *(paste a link)* | Add a search with an auto-generated name |
| `/add <link> My name` | Add a search with your own name |
| `/list` | Show your searches |
| `/remove 2` | Delete search #2 |
| `/check` | Check all searches right now |
| `/help` | Show the command list |

## Setup

### 1. Create a Telegram bot

1. Open [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the **token**.
2. Send any message to your new bot.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and find `"chat":{"id":...}`. That number is your **chat ID**.

Never commit the token. Pass it through environment variables:

```
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

### 2. Configure

`config.json` holds the defaults:

- `check_interval_minutes`: how often to check the searches
- `max_messages_per_run`: message cap per check
- `searches`: an optional starting list of `{"name": ..., "url": ...}` entries, used only on first launch. It is empty by default. After that the list lives in `searches.json` and you edit it from Telegram.

### 3. Run it

**Locally or on a VPS / Raspberry Pi**

```
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...
python main.py
```

The bot runs until you stop it. To run a single check and exit (for cron), set `RUN_ONCE=1`. Telegram commands do not work in this mode.

**On Railway**

1. Push the repo to GitHub and create a Railway project from it. `railway.json` already sets the start command and restarts the bot if it crashes.
2. Under Variables, add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
3. Add a Volume (for example at `/data`). The bot finds it through `RAILWAY_VOLUME_MOUNT_PATH` and keeps `seen.json` and `searches.json` there, so a redeploy doesn't wipe your searches.

To store state somewhere else, set `STATE_PATH`.

## Limitations

- The parsers depend on the current HTML of otomoto and OLX. If either site changes its layout, the parser needs an update (the bot will tell you when it breaks).
- Both sites may block requests from data-center IPs. If that happens, run the bot from a home machine.
- A car listed on both sites arrives twice.
