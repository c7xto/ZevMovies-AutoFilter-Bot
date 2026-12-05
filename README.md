<p align="center">
  <img src="assets/movie_hub_start_preview.gif" width="100%" alt="Zev Movies pixel-art banner: a drive-in cinema beside a koi pond at night">
</p>

<h1 align="center">🎬 Zev Movies Auto-Filter Bot</h1>

<p align="center">
  <b>A self-hosted Telegram movie and series search bot with its own mini app.</b><br>
  Index your storage channel once, and users find any file by name in seconds.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.13%2B-3776AB?logo=python&logoColor=white" alt="Python 3.13+">
  <img src="https://img.shields.io/badge/Kurigram-Pyrogram-2CA5E0?logo=telegram&logoColor=white" alt="Kurigram / Pyrogram">
  <img src="https://img.shields.io/badge/MongoDB-Atlas_free_tier-47A248?logo=mongodb&logoColor=white" alt="MongoDB Atlas free tier">
  <img src="https://img.shields.io/badge/Telegram-Mini_App-26A5E4?logo=telegram&logoColor=white" alt="Telegram Mini App">
  <img src="https://img.shields.io/badge/updates-self--updating-orange.svg" alt="Self-updating">
</p>

<p align="center">
  <a href="#-quick-start">Quick start</a> ·
  <a href="#-features">Features</a> ·
  <a href="#-screenshots">Screenshots</a> ·
  <a href="#%EF%B8%8F-deploy">Deploy</a> ·
  <a href="#-admin-commands">Commands</a> ·
  <a href="#-faq">FAQ</a>
</p>

---

## 🍿 What is Zev Movies?

Zev Movies is an **auto-filter bot**: you upload movies and series to a private Telegram
channel, the bot indexes them into MongoDB, and anyone can search by title in a private
chat, a group or a Telegram mini app. The bot sends the file straight into the chat.

It runs on free tiers (MongoDB Atlas M0, optional TMDB key), updates itself from Git with
`/update`, and keeps every private value (tokens, database URIs, channel IDs) in your own
`.env` and database, never in the code.

## ✨ Features

<table>
<tr>
<td width="50%" valign="top">

**🔎 Search**
- Typo-tolerant title search
- Series grouped by season and episode (`S01E05`)
- Language and quality filters, e.g. `Leo Malayalam 1080p`
- Up to 1,000 matches per search, paged
- Works in private chat and in groups; new groups stay quiet until the bot is mentioned (`@YourBot Leo 2023`)
- Group admins choose how it behaves with `/settings`

</td>
<td width="50%" valign="top">

**📦 Delivery**
- Auto-delete timer, then a **📥 GET FILE** button to get it again
- Send all episodes of a season in one tap
- Force-join gates; with request-to-join channels the file is sent as soon as the join request arrives
- Missing title? `/request` it and get told when it lands

</td>
</tr>
<tr>
<td valign="top">

**📱 Mini App**
- Home screen with poster rows per language
- Search with language and quality chips
- Title pages listing every file
- Tick the files you want and send them to the chat

</td>
<td valign="top">

**📚 Library**
- Up to 5 MongoDB clusters; new files go to the first with space
- Live indexing of your storage channels
- Resumable bulk indexer with speed, ETA and counters
- Duplicate-safe file registry and re-indexing

</td>
</tr>
<tr>
<td valign="top">

**📰 Release posts**
- One post per movie or series season in your New Releases channel
- TMDB posters, ratings and descriptions
- **🎬 DOWNLOAD NOW** button deep-links into the bot
- Review queue for unclear matches ([details](docs/AUTOMATIC_LIBRARY.md))

</td>
<td valign="top">

**🛠 Admin**
- `/admin` Control Center, all inside Telegram
- Broadcasts with pause, resume and restart-safe checkpoints
- Weekly summary, health and channel checks, config backup
- `/update` from Git with automatic rollback

</td>
</tr>
</table>

Interface in English and Malayalam. The bot name is configurable with `BOT_NAME`.

## 🆕 New features: quick guide

**🔔 "Tell me when it arrives"**
- If a search finds nothing, the bot remembers who searched (the last 50 people, for 90 days).
- When that title is uploaded to one of your source channels, each of them gets one private message with the qualities, the sizes and a **🔍 Get it** button. Files added by the bulk indexer don't send this message.
- Nobody has to type `/request`. People who did request it get the request notice instead, not both.

**👥 Groups**
1. Add the bot to your group and make it an admin.
2. It stays quiet while people chat. To search, mention it: `@YourBot Leo 2023`.
3. A group admin sends `/settings` in the group to change:
   - **Search**: only when mentioned, or every message
   - **Welcome message** on or off
   - **Delete join and leave notices**
   - **Delete chat words** (hi, ok), in every-message mode only
   - **Delete results after** a set time
   - **Group join channel**: people searching from this group must also join your channel before they get a file. Reply with the channel's @username or ID. You and the bot must both be admins there.

**🎬 Browse movies**
- When the mini app is turned on (see [Mini app](#-mini-app)), the private-chat home screen has a **🎬 Browse movies** button that opens it in one tap.
- The mini app shows your `BOT_NAME`. The home screen's **✉️ Contact** button goes to `CONTACT_LINK`.

## 📸 Screenshots

<table>
<tr>
<td align="center" width="25%"><img src="docs/images/01-home-dark.png" alt="Mini app home screen with poster rows"><br><sub><b>Home</b>: new titles per language</sub></td>
<td align="center" width="25%"><img src="docs/images/02-search-chips-dark.png" alt="Mini app search with language and quality chips"><br><sub><b>Search</b>: language and quality chips</sub></td>
<td align="center" width="25%"><img src="docs/images/03-title-selection-dark.png" alt="Mini app title page with files ticked for sending"><br><sub><b>Title</b>: tick files, then send</sub></td>
<td align="center" width="25%"><img src="docs/images/04-title-series-light.png" alt="Mini app series page in light theme"><br><sub><b>Series</b>: light theme</sub></td>
</tr>
</table>

<sub>Screenshots use made-up demo titles from the mini app's dev fixtures.</sub>

## 🚀 Quick start

You need Python 3.13, Git, and about 15 minutes.

**1. Create the bot.** Open [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the **bot token**.

**2. Get your API keys.** Log in at [my.telegram.org](https://my.telegram.org) → **API development tools**, create an app, and copy **API ID** and **API hash**.

**3. Create a free database.** At [mongodb.com/atlas](https://www.mongodb.com/atlas) create an **M0 (free)** cluster, add a database user, and under **Network Access** allow your server's IP (or `0.0.0.0/0`). Copy the `mongodb+srv://...` string from **Connect → Drivers**. Want more space? Repeat for up to 4 more clusters.

**4. (Optional) TMDB.** For posters, copy the API Read Access Token or v3 key from [themoviedb.org/settings/api](https://www.themoviedb.org/settings/api).

**5. Download and install.**

```bash
git clone https://github.com/c7xto/ZevMovies-AutoFilter-Bot.git
cd ZevMovies-AutoFilter-Bot
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

**6. Configure.** Copy the example file (Windows: `copy .env.example .env`) and fill in these lines:

```bash
cp .env.example .env
```

```ini
API_ID=1234567
API_HASH=your_api_hash
BOT_TOKEN=123456:your-bot-token
ADMIN_ID=111111111                     # your numeric Telegram user ID
DATABASE_URI=mongodb+srv://<user>:<password>@<cluster-host>/
DATABASE_CHANNEL_ID=-1001234567890     # your storage channel
```

The first five are required; the bot stops at startup with a clear error if one is missing.

**7. Add the bot to your channel.** Make the bot an **administrator** of your private storage channel.

**8. Start it.**

```bash
python run.py
```

**9. Try it.** Send `/start` to your bot. To index files already in the channel, forward any message from it to the bot. New uploads are indexed automatically. Then search for a title.

> [!TIP]
> Open `/admin` to set the log channel, force-join channels, the New Releases channel and the home-screen image.

<details>
<summary><b>⚙️ All settings (<code>.env</code>)</b></summary>

<br>

| Variable | Required | What it does |
|---|:---:|---|
| `API_ID`, `API_HASH` | ✅ | Telegram API credentials from my.telegram.org |
| `BOT_TOKEN` | ✅ | Bot token from @BotFather |
| `ADMIN_ID` | ✅ | Comma-separated numeric user IDs allowed to use admin commands |
| `BOT_NAME` | | Name shown in messages and buttons (default `Zev Movies`) |
| `CONTACT_LINK` | | Your @username or a link for the ✉️ Contact button (default: the author, `@meencurry`). Set it to yours |
| `SESSION_WORKDIR` | | Folder for session, lock and readiness files (default `runtime`) |
| `DATABASE_URI` | ✅ | Primary MongoDB movie cluster |
| `DATABASE_URI_2` … `_5` | | Extra movie clusters; new files go to the first with free space |
| `OPERATIONS_DATABASE_URI` | | Separate database for settings, users and registry (default: `DATABASE_URI`) |
| `DB_NAME_PREFIX` | | Database name prefix (default `MovieHub`). Set once; changing it later means new, empty databases |
| `MONGODB_TLS_CA_FILE` | | Custom CA bundle for MongoDB TLS |
| `ALLOW_INSECURE_MONGODB_FOR_DEVELOPMENT` | | Development only; never enable against real data |
| `MOVIE_MONGO_SELECTION_TIMEOUT_MS`, `MOVIE_MONGO_SOCKET_TIMEOUT_MS`, `SHARD_OPERATION_TIMEOUT_SECONDS`, `MAX_SEARCH_CATALOG_TITLES`, `SEARCH_CONCURRENCY_PER_PROCESS` | | Database and search tuning (defaults in `.env.example`) |
| `LOG_CHANNEL_ID` | | System log channel (also settable in `/admin`) |
| `REQUEST_CHANNEL_ID` | | Where `/request` tickets go |
| `DATABASE_CHANNEL_ID` | | Storage channel indexed live |
| `UPDATE_CHANNEL`, `UPDATE_CHANNEL_LINK` | | New Releases channel ID and its join link |
| `MAIN_GROUP_LINK` | | Group opened by the Request Group button |
| `MAIN_CHANNEL_LINK` | | Channel button under every delivered file (empty = no button) |
| `TMDB_BEARER_TOKEN` / `TMDB_API_KEY` | | TMDB access for posters and descriptions; the token wins if both are set |
| `CLOUDFLARED_PATH` | | Path to `cloudflared` if it is not on your `PATH` |
| `UPDATE_REPO`, `UPDATE_BRANCH`, `UPDATE_REMOTE` | | Where `/update` pulls from (defaults: existing remote, `main`, `origin`) |
| `UPDATE_TOKEN` | | Read-only token, only for a private repo |
| `UPDATE_RUN_TESTS`, `UPDATE_TEST_TIMEOUT` | | Also run the test suite during the update self-check |
| `UPDATE_READY_TIMEOUT` | | Seconds the updated bot gets to become ready before rollback (default `300`) |
| `WEBAPP_ENABLED` | | `true` = `run.py` also runs the mini app server |
| `WEBAPP_TUNNEL` | | `quick` = `run.py` also runs a Cloudflare quick tunnel |
| `RUN_BACKOFF_CAP`, `RUN_STOP_TIMEOUT`, `RUN_LOG_MAX_BYTES`, `RUN_LOG_BACKUPS` | | Restart backoff, stop timeout and log rotation for `run.py` |
| `BOT_IMAGE` | | Image tag for `docker-compose.yml` (default `moviehub-bot:local`) |

Every variable is also commented in [.env.example](.env.example).

</details>

## ☁️ Deploy

Use `python run.py` as the start command everywhere. It restarts crashed processes, writes
logs to `runtime/`, and is required for `/update`. Deploy from a **git clone** so `/update` works.

### 🖥 VPS (Ubuntu / Debian)

Clone and configure as in the quick start, then create `/etc/systemd/system/moviehub.service`:

```ini
[Unit]
Description=Zev Movies bot
After=network-online.target
Wants=network-online.target

[Service]
User=moviehub
WorkingDirectory=/home/moviehub/ZevMovies-AutoFilter-Bot
ExecStart=/home/moviehub/ZevMovies-AutoFilter-Bot/.venv/bin/python run.py
Restart=always
KillSignal=SIGTERM
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now moviehub
journalctl -u moviehub -f
```

### 🐳 Docker

```bash
cp .env.example .env      # fill it in
docker compose up -d --build
docker compose logs -f
```

The image runs `python run.py` as a non-root user, with a built-in health check.
It does not include `cloudflared`, so the mini app tunnel needs a custom image.

### 🦖 Panel hosts (OptikLink, Pterodactyl)

Use a Python egg: set the Git repo (or upload the files), put your values in `.env`
or the panel variables, make sure `requirements.txt` is installed, and set the start
command to `python run.py`.

### 🚢 Koyeb

Create a **Worker** service from your fork (the bot needs no public port), build with
the Dockerfile, and add each `.env` value as an environment variable or secret.
For the mini app see below: the server listens on `127.0.0.1:8080` only, so it is
reached through the tunnel, not through a Koyeb public URL.

### 📱 Mini app

The mini app (`webapp/`) is a small aiohttp server that reads the movie databases and
checks Telegram's signed `initData` on every request. To turn it on:

```ini
WEBAPP_ENABLED=true
WEBAPP_TUNNEL=quick
```

`run.py` then starts the server and a [Cloudflare quick tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/)
(install [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)
first). The tunnel saves its public `https://` URL in the bot's settings, and the bot points
its menu button and 🎬 Movies button at it. Quick-tunnel URLs change on every start; the
buttons follow automatically and are removed while the tunnel is down.

## 🔄 Updating

- Send `/update` in a private chat: it shows the new commits and whether requirements changed.
- Tap **✅ Update**: the bot pulls exactly that commit, reinstalls requirements if needed, and runs a self-check (compile and import every module) before restarting.
- If the new version is not ready within `UPDATE_READY_TIMEOUT` seconds, `run.py` rolls back to the previous commit and tells the admins why.
- `/update rollback` goes back to the commit before the last update.

Full details: [docs/UPDATE.md](docs/UPDATE.md).

## 🛠 Admin commands

| Command | Who | What it does |
|---|---|---|
| `/start` | Everyone | Open the home screen |
| `/help` | Everyone | How to search |
| `/request <title>` | Everyone | Request a missing title |
| `/settings` | Group admins | In a group: search mode, welcome, clean-up and delete timer |
| `/admin` | Admin | Open the Control Center (library, appearance, access gates, preferences, health) |
| `/stats` | Admin | Quick statistics |
| `/filesearch <query>` | Admin | Find and manage indexed files |
| `/broadcast` | Admin | Reply to a message to preview and send a broadcast |
| `/broadcast_status` | Admin | Pause, resume or stop broadcasts |
| `/weekly` | Admin | Weekly summary |
| `/update` | Admin | Update from Git (`/update rollback` to undo) |
| `/ban <user_id>`, `/unban <user_id>` | Admin | Block or unblock a user |
| `/release_match`, `/release_link`, `/release_retry`, `/release_preview` | Admin | Review tools for release posts |
| `/reset_index_progress [channel_id]` | Admin | Clear saved bulk-index progress before re-indexing |
| `/reset_db`, `/confirm_reset` | Admin | Wipe all files, users and bans (asks for confirmation) |
| `/cancel` | Admin | Cancel the current admin input |

## 🧭 How it works

```mermaid
flowchart LR
    A[📁 Storage channel] -->|new upload or bulk index| B[⚙️ Indexer]
    B --> C[(MongoDB clusters 1-5)]
    B --> D[(Registry and settings)]
    B -->|new movie or season| E[📰 New Releases post]
    U[👤 User] -->|title search| F[🔎 Search]
    M[📱 Mini app] --> F
    F --> C
    F -->|file| G[💬 User's chat]
```

Files stay in Telegram; MongoDB stores only file references and metadata, so a free
512 MB cluster holds a large library.

## ❓ FAQ

<details>
<summary><b>Is the free MongoDB tier enough?</b></summary>

Each free M0 cluster holds 512 MB of data, and Atlas allows one free cluster per project.
Create clusters in separate projects and add them as `DATABASE_URI_2` … `DATABASE_URI_5`.
</details>

<details>
<summary><b>How do I add a cluster later?</b></summary>

Add the connection string as the next `DATABASE_URI_N` in `.env` and restart. New files go
to the first cluster with free space; existing files stay where they are.
</details>

<details>
<summary><b>How do I make users join my channel first?</b></summary>

Make the bot an admin of that channel, then add it in `/admin` → **Users, Groups & Access**
→ **Access Gates**. For request-to-join channels the bot sends the file as soon as the user's
join request arrives; it never approves requests itself.
</details>

<details>
<summary><b>The mini app URL keeps changing. Is that a problem?</b></summary>

No. Quick-tunnel URLs change on every start, and the bot updates its buttons with the new
URL each time.
</details>

<details>
<summary><b>How do I back up?</b></summary>

`/admin` → **Preferences & Backup** → **Export Backup** saves your bot settings, and
**Restore Backup** loads them. For the file index itself use `mongodump` on each cluster
(free M0 clusters do not include Atlas cloud backups). Keep a copy of `.env` too.
</details>

<details>
<summary><b>Search finds nothing.</b></summary>

The bot only knows files it has indexed. Check that it is an admin of the storage channel,
then forward a message from that channel to the bot to start a bulk index.
</details>

<details>
<summary><b>How do I update?</b></summary>

Send `/update` to the bot (it must run under `python run.py` from a git clone). On a
manual install, `git pull`, `pip install -r requirements.txt` and restart also work.
</details>

## 🤝 Contributing

Pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) and run the checks first:

```bash
pip install -r requirements-dev.txt
python tools/quality.py --skip-install   # compile, Ruff, tests, dependency audit
python tools/secret_scan.py              # no secrets before you push
```

## 🙏 Credits

Built by the **Zev Movies** project. The home screen shows a permanent
**📢 Zev Movies** button (`plugins/start.py`) that links to the project channel.
It is intentionally always on and not exposed in the admin panel. If you deploy
this bot, please leave it in place as credit to the author — you are of course
free to add your own channels and buttons alongside it.

## ✉️ Contact

Questions, bugs or ideas: [@meencurry](https://t.me/meencurry) on Telegram, or the
[Zev Movies channel](https://t.me/zevmoviesupdates). When you run your own copy, set
`BOT_NAME` and `CONTACT_LINK` so your users reach you.

## 📜 License

Released under the [MIT License](LICENSE).

This product uses the TMDB API but is not endorsed or certified by TMDB.

**Responsible use:** operators are responsible for the content they index and share.
Only distribute media you have the right to distribute, and respect copyright and
Telegram's terms of service.
