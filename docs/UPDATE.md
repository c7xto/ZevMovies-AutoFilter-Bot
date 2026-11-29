# Running the bot and updating it (`run.py`, `/update`)

## Start command: `python run.py`

Use `python run.py` everywhere (your PC, a VPS, OptikLink, Koyeb, Docker) instead of
`python bot.py`. It is a small supervisor that:

- starts the bot, and with `WEBAPP_ENABLED=true` also the mini app server
  (`python -m webapp.server`) and, with `WEBAPP_TUNNEL=quick`, the Cloudflare quick tunnel
  (`python -m webapp.run_tunnel`);
- restarts any of them that exits, waiting 1, 2, 4 ... seconds up to `RUN_BACKOFF_CAP`
  (the wait resets after a run of 60 seconds or more);
- copies each process's output to the console and to `runtime/<name>.log`
  (`bot.log`, `webapp.log`, `tunnel.log`; its own messages go to `run.log`), rotated by size;
- stops everything cleanly on Ctrl+C or SIGTERM (`docker stop`): each process gets up to
  `RUN_STOP_TIMEOUT` seconds to shut down, then its whole process tree is killed (Windows:
  `taskkill /T /F`; Linux: the process group), so no `cloudflared` is left behind. Each
  process runs in its own process group; `run.py` passes the stop on (SIGTERM on Linux,
  Ctrl+Break on Windows). On Windows use Ctrl+C: closing the window or killing `run.py`
  stops the processes without a clean shutdown.

`run.py` reads `.env` for its own settings but does not export it, so the bot, the mini app
and the tunnel read `.env` again every time they (re)start: edits apply after the next
restart or `/update`. `run.py`'s own settings (`WEBAPP_ENABLED`, `WEBAPP_TUNNEL`, `RUN_*`,
`UPDATE_READY_TIMEOUT`) apply when you restart `run.py` itself.

`/update` only works under `run.py`: the bot refuses it otherwise, because nothing would
start the bot again after it exits.

Changes to `run.py` itself take effect the next time you restart `run.py` by hand.

## `/update` (admins only, in a private chat with the bot)

1. `/update` fetches `UPDATE_REMOTE`/`UPDATE_BRANCH` and shows the current commit, up to 15
   new commits, how many files changed and whether the requirements changed. It refuses
   when the working tree has local changes, when the local branch has commits that are not
   on the remote (diverged), or when there is nothing new. If a bulk index job is running it
   warns you first (the job resumes from its checkpoint after the restart).
2. **✅ Update** fast-forwards to exactly the commit that was shown, reinstalls the
   requirements (`requirements.lock`, else `requirements.txt`) with the bot's own Python if
   they changed, then runs a self-check in a separate process: compile all Python files, import
   every module without starting the bot, and the test suite if `UPDATE_RUN_TESTS=true`.
   If anything fails, the checkout goes back to the previous commit and the bot keeps running.
3. On success the bot writes `runtime/update_state.json`, says "Restarting…", shuts down
   cleanly and exits with code 75. `run.py` restarts all processes.
4. When the new bot is ready it messages every admin: *Updated abc1234 → def5678*.

### Automatic rollback

After an update `run.py` watches the new bot. If it does not become ready within
`UPDATE_READY_TIMEOUT` seconds, or exits twice before becoming ready, `run.py` resets the
checkout to the previous commit (`git reset --hard`), reinstalls requirements if they
differed, and starts the old version again. The bot then tells the admins
*The update to def5678 failed and was rolled back to abc1234* with the reason.

`run.py` only watches (and only ever rolls back) when the checked-out commit is the one the
pending update moved to. A leftover pending state from an older session, or after a manual
checkout, is marked `stale` and ignored. If the bot exits with any code while a matching
update is pending, `run.py` still restarts everything and watches it. If a clean shutdown
hangs, the bot forces its own exit with the restart code 90 seconds later.

### Manual rollback

`/update rollback` offers to go back to the commit before the last update (or `HEAD@{1}`),
with a confirm button. It uses the same self-check and restart. After an automatic rollback
there is nothing to roll back (the previous commit would be the broken one).

`/update` refuses to run any git command unless the bot's folder is the top folder of its
git checkout. If writing `runtime/update_state.json` fails after the code moved, the checkout
goes back to the previous commit and nothing restarts. If reinstalling the previous
requirements fails during such a restore, the message says so: check the server before
restarting.

## Settings (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `UPDATE_REMOTE` | `origin` | git remote to update from |
| `UPDATE_BRANCH` | `main` | branch on that remote |
| `UPDATE_REPO` | (empty) | repository URL; if set, the remote is added or pointed at it. Never put a token in it |
| `UPDATE_TOKEN` | (empty) | only for a private GitHub repo; sent to git as a header, never logged or stored in the URL |
| `UPDATE_RUN_TESTS` | `false` | also run `pytest -x` in the self-check (slow) |
| `UPDATE_TEST_TIMEOUT` | `900` | seconds allowed for those tests |
| `UPDATE_READY_TIMEOUT` | `300` | seconds the updated bot gets to become ready before rollback |
| `WEBAPP_ENABLED` | `false` | let `run.py` also run the mini app server |
| `WEBAPP_TUNNEL` | (empty) | `quick` = also run the Cloudflare quick tunnel |
| `RUN_BACKOFF_CAP` | `60` | longest wait in seconds between restarts |
| `RUN_STOP_TIMEOUT` | `30` | seconds a process gets to stop before it is killed |
| `RUN_LOG_MAX_BYTES` / `RUN_LOG_BACKUPS` | `5000000` / `3` | log rotation size and number of old files |

A public repository needs no token. The deployment must be a git clone (not a copied
folder) for `/update` to work.

## Migrating an existing install

For an install that was set up before the public repository (a copied folder, another
remote, or an older private checkout).

1. **Stop the old processes first**: the bot, the mini app server, the tunnel runner and any
   `cloudflared` they started. Two bots on the same token or session conflict.
2. **Back up** `.env`, the `runtime/` folder (it holds the Telegram session file) and any
   local code changes you want to keep.
3. **Get the public code**, either:
   - re-clone: `git clone <public repo url> Zev-Movies-AutoFilter-Bot`, then copy your `.env`
     and `runtime/` (session files) into the new folder; or
   - convert the existing git checkout once, after the backup:
     `git remote add origin <public repo url>` (or `git remote set-url origin <url>`),
     `git fetch origin`, `git reset --hard origin/main`. This discards local code changes.
4. **Install requirements**: `pip install -r requirements.lock` (or `requirements.txt`).
5. **Add the new `.env` lines** (see `.env.example`):
   - `DB_NAME_PREFIX`: installs created before the database rename must set this to their
     old prefix (the part before `_Operations` / `_Cluster_N` in the database names).
     Otherwise the bot refuses to start with an error naming the prefix to set, rather than
     start on empty databases.
   - `MAIN_CHANNEL_LINK`: the main channel button link (empty hides it).
   - `CLOUDFLARED_PATH`: path to `cloudflared` if it is not on your PATH.
   - `WEBAPP_ENABLED` / `WEBAPP_TUNNEL`: let `run.py` run the mini app and the quick tunnel.
   - `UPDATE_REPO` / `UPDATE_BRANCH`: where `/update` pulls from (empty `UPDATE_REPO` keeps the
     existing `origin`).
6. **Start with `python run.py`** (not `python bot.py`).

Renamed runtime files: the session file is now `moviehub-<bot id>.session` (the number before
`:` in `BOT_TOKEN`) and the lock `moviehub.lock`. An older `*-all-in-one.session` in `runtime/`
is kept in use (and logged once) only while it belongs to the same bot id, so changing
`BOT_TOKEN` to another bot starts a fresh login for that bot. The bot also refuses to
start while another instance holds any other `*.lock` in `runtime/`, so an old instance that
is still running under the old lock name is detected.
