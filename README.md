<div align="center">

# 🎬 Movie Hub Auto-Filter Bot

A fast, self-hosted Telegram movie and series auto-filter bot with a built-in mini app.

**Kurigram · PyMongo Async · MongoDB (multi-cluster) · TMDB · aiohttp mini app · Docker**

</div>

Run your own copy: index the files in your Telegram storage channel, and users
search them by name in private chat, in groups, or in a Telegram mini app. The
bot sends the file straight into the chat. Everything private (tokens, database
URIs, channel IDs, links) lives in your own `.env` and database, never in the code.

## Features

- **Search** across up to five MongoDB clusters (free Atlas M0 clusters work), with
  title, language and quality terms such as `Leo Malayalam 1080p`, typo
  correction and series grouping by season and episode.
- **Mini app**: a Telegram Web App with posters, a home screen of new titles
  per language, title pages with every file, and one-tap "send to chat".
- **Delivery** of cached Telegram files in private chat, with durable auto-delete.
- **Groups**: search in a group, get the file in private chat.
- **Indexing** in real time from your storage channels, or with the resumable
  bulk indexer (live speed, ETA and counters).
- **Automatic Library**: new uploads are indexed automatically and announced
  once per movie or series season in your New Releases channel
  (see [docs/AUTOMATIC_LIBRARY.md](docs/AUTOMATIC_LIBRARY.md)).
- **Access gates**: required-subscription and join-request channels, with a
  verification cache and grace window.
- **Requests**: users request missing titles and are told when they arrive.
- **Control Center** (`/admin`): files, groups, channels, gates, broadcasts,
  analytics, health checks, duplicate scans and config backup/restore, all in Telegram.
- **Broadcasts** with pause, resume, safe stop and restart-safe checkpoints.
- **Self-update** with `/update` from your Git repository.
- Interface in English and Malayalam; the bot name is configurable (`BOT_NAME`).

## Requirements

- Python 3.13 (3.12+ should work)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- `API_ID` and `API_HASH` from [my.telegram.org](https://my.telegram.org)
- At least one MongoDB database ([MongoDB Atlas](https://www.mongodb.com/atlas) free tier is fine)
- Optional: a [TMDB](https://www.themoviedb.org/settings/api) API key for posters and descriptions
- Optional: [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) for the mini app tunnel

## Setup

### 1. Telegram

1. Open [@BotFather](https://t.me/BotFather), send `/newbot` and keep the **bot token**.
2. Log in at [my.telegram.org](https://my.telegram.org) → **API development tools** and
   create an app. Keep the **API ID** and **API hash**.
3. Find your numeric user ID (for example with [@userinfobot](https://t.me/userinfobot));
   this is `ADMIN_ID`.
4. Create a private **storage channel** for your files and a **log channel**, and add the
   bot as an administrator to both. Channel IDs look like `-1001234567890`.

### 2. MongoDB Atlas (free)

1. Create a free **M0** cluster at [cloud.mongodb.com](https://cloud.mongodb.com).
2. **Database Access** → add a database user with a strong password.
3. **Network Access** → allow your server's IP (or `0.0.0.0/0` if your host has no fixed IP).
4. **Connect → Drivers** → copy the `mongodb+srv://...` connection string into `DATABASE_URI`.
5. Need more space? Create more free clusters (each one is a separate Atlas project) and
   add them as `DATABASE_URI_2` … `DATABASE_URI_5`. Optionally use one more for
   `OPERATIONS_DATABASE_URI` so settings and users never compete with movie storage.

### 3. TMDB (optional)

Create an account at [themoviedb.org](https://www.themoviedb.org), open
**Settings → API**, and copy either the API Read Access Token (`TMDB_BEARER_TOKEN`)
or the v3 API key (`TMDB_API_KEY`).

This product uses the TMDB API but is not endorsed or certified by TMDB.

### 4. Configure

```bash
git clone https://github.com/your-name/MovieHub-AutoFilter-Bot.git
cd MovieHub-AutoFilter-Bot
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env      # Windows: copy .env.example .env
```

Edit `.env`. Required: `API_ID`, `API_HASH`, `BOT_TOKEN`, `ADMIN_ID`, `DATABASE_URI`.
Every variable is explained in [.env.example](.env.example).

### 5. Run

```bash
python run.py
```

`run.py` starts the bot, restarts it if it exits, and rolls back a failed
`/update` (details and settings: [docs/UPDATE.md](docs/UPDATE.md)). (`python bot.py` runs the bot once, without the supervisor.) The bot
stops at startup with a clear error if a required setting or the primary
database is missing.

### 6. First steps in Telegram

1. Send `/admin` to the bot and open **System → Telegram Channels**: set the log
   channel and add your storage channel as a source.
2. Forward a message from the storage channel to the bot to start a bulk index.
3. Optionally set required-subscription channels, the New Releases channel and the
   request group, and upload a home-screen image or video (Catbox or any direct link).
4. Search for a title in private chat to test.

If you upgrade an older database, run `python tools/rebuild_registry.py` (dry run,
then `--apply`) and `python tools/migrate_search_tokens.py --apply` once.

## Mini app

The mini app is an aiohttp server (`webapp/`) that only reads the movie
databases and verifies Telegram `initData` on every API call.

```bash
python -m webapp.server        # serves on 127.0.0.1:8080
python -m webapp.run_tunnel    # Cloudflare quick tunnel to that port
```

The tunnel script starts `cloudflared` (set `CLOUDFLARED_PATH` if it is not on
your `PATH`), saves the public `https://` URL in the bot's settings, and the bot
points its menu button and 🎬 Movies button at it. When the tunnel stops, the
buttons are removed again. Quick-tunnel URLs change on every start; for a fixed
address use a named Cloudflare tunnel or any HTTPS reverse proxy to port 8080.

## Deploy

- **VPS (Ubuntu, Debian, …)**: install Python 3.13, clone, create `.env`, then run
  `python run.py` under `systemd`, `tmux` or `screen`. Run the mini app server and
  tunnel as two more services if you want the mini app. Docker also works:
  `docker compose up -d --build` (see `docker-compose.yml`).
- **OptikLink (Pterodactyl Python egg)**: upload the repository (or set the Git repo
  in the startup tab), put your values in `.env` or the panel's variables, set the
  start command / startup file to `run.py`, and make sure `requirements.txt` is installed.
- **Koyeb**: create a **Worker** service from your GitHub fork (the bot needs no
  public port), use the Dockerfile or the Python buildpack with run command
  `python run.py`, and add every `.env` variable as a Koyeb secret/environment variable.

Never commit `.env`, `*.session` files or the `runtime/` folder.

## Commands

| Command | Who | Purpose |
|---|---|---|
| `/start` | Everyone | Open the home screen |
| `/help` | Everyone | How to search |
| `/request <title>` | Everyone | Request a missing title |
| `/admin` | Admin | Open the Control Center |
| `/stats` | Admin | Quick statistics |
| `/update` | Admin | Show new commits on the update branch and update the bot |
| `/broadcast` | Admin | Preview and send a broadcast (reply to a message) |
| `/broadcast_status` | Admin | Pause, resume or stop broadcasts |
| `/filesearch <query>` | Admin | Find and manage indexed files |
| `/ban <user_id>` / `/unban <user_id>` | Admin | Block or unblock a user |
| `/weekly` | Admin | Weekly summary |
| `/release_match`, `/release_link`, `/release_retry`, `/release_preview` | Admin | Automatic Library review tools |
| `/reset_index_progress [channel_id]` | Admin | Clear saved bulk-index progress before re-indexing |
| `/reset_db`, `/confirm_reset` | Admin | Wipe all files, users and bans (asks for confirmation) |
| `/cancel` | Admin | Cancel the current admin input |

## FAQ

**The bot does not answer.** Check the console: a missing variable or an
unreachable `DATABASE_URI` stops startup with a message. On Atlas, check
Network Access allows your server's IP.

**Search finds nothing.** The bot only knows files it has indexed. Add the
storage channel as a source in `/admin` and forward a message from it to start
a bulk index; make sure the bot is an admin in that channel.

**A cluster is full.** Free Atlas clusters hold 512 MB. Add another cluster as
`DATABASE_URI_2` (up to `_5`) and restart; new files go to clusters with space.

**Can I rename the bot?** Set `BOT_NAME` in `.env`. Use `DB_NAME_PREFIX` only on a
fresh install: changing it later points the bot at new, empty databases.

**Posters are missing.** Set `TMDB_BEARER_TOKEN` or `TMDB_API_KEY`.

**Is it legal?** Only index and share media you have the right to distribute,
and follow Telegram's and your host's terms.

## Development

```bash
pip install -r requirements-dev.txt
python tools/quality.py --skip-install   # compile, Ruff, full test suite, dependency audit
python tools/secret_scan.py              # check for secrets before you push
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
