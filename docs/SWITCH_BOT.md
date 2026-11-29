# Switching to a new bot

How to move a running install from the old bot to your new bot (written as
@YourNewBot below) with the same database and settings. Commands run from the
repository root with the project's virtual environment.

## Why the order matters

Telegram file IDs only work for the bot that received them. Every file in the library
was saved with the old bot's file IDs, so the new bot cannot send them until it has
**rebound** them: it reads your storage channel again and writes its own file ID into
each existing row.

- Each row records which bot its file ID belongs to (`file_bot`). Rows saved before this
  field existed count as the old bot's while `OLD_BOT_TOKEN` is set in `.env`. **Keep
  `OLD_BOT_TOKEN` in `.env`**, even after the old bot is shut down.
- While the rebind runs, a file that is not rebound yet is never tried with the old ID.
  If the row knows its message in the storage channel, the bot copies it from there;
  otherwise the user is told the file is being refreshed and to try again later.
- If Telegram ever refuses a file ID, the row is hidden from search (`needs_rebind`) and
  is **not deleted**; the next rebind run fixes it.
- `bot.py` names its Telegram session after the bot id in `BOT_TOKEN`
  (`runtime/moviehub-<bot id>.session`). An older `runtime/*-all-in-one.session` is used
  only while the bot id stored inside it matches, so a new token always logs in fresh.
- `tools/moved_bot.py` runs the old bot as a "we moved" notice only, with its own session
  `runtime/moved-<old bot id>.session`. `--broadcast` uses a **separate** session,
  `runtime/moved-<old bot id>-broadcast.session`, which receives no updates, so the notice
  bot and the broadcast can run at the same time. Both only read the database (users,
  groups).

## Steps

1. **Give the new bot admin in your storage channel first.** In Telegram, add @YourNewBot
   as administrator of the channel your files are indexed from, so it can read every
   message. Also add it, with the old bot's rights, to the log channel, request channel,
   New Releases channel and every verification (force-subscribe) channel.
2. **Stop the bot.** Stop `python run.py` (Ctrl+C in its window) and wait until it has
   exited.
3. **Edit `.env`** (do not paste tokens into chats or logs):
   - `OLD_BOT_TOKEN=<the current BOT_TOKEN value>`
   - `BOT_TOKEN=<the new bot's token>`
   - `NEW_BOT_USERNAME=<the new bot's username, without @>` (required by the notice bot)
   - optional: `NEW_BOT_NAME=<display name shown in the announcement>` (default: the
     username)
   Keep `API_ID`, `API_HASH`, `BOT_NAME`, the database URIs and everything else unchanged.
4. **Start the main bot:** `python run.py`. In `runtime/bot.log` look for
   `started as @YourNewBot`. A new file `runtime/moviehub-<new bot id>.session` appears;
   the old `*-all-in-one.session` stays untouched.
5. **Start the notice bot** in a second window: `python tools/moved_bot.py`, and keep it
   running. It answers private messages to the old bot with the move card, and in groups
   answers a search at most once per group every 6 hours (the reply deletes itself after
   10 minutes). Do not broadcast yet.
6. **Rebind your storage channel.** In a private chat with @YourNewBot (as an admin),
   forward the **latest** message of the storage channel. In the indexer menu tap
   **🔁 Rebind (after a bot switch)**. The live status shows scanned messages, rebound
   rows, new files saved and the ETA, with Pause / Resume / Safe stop. Progress is saved
   after every 50 messages in a checkpoint kept per bot and channel; to continue after a
   restart or a stop, forward the latest message again and tap Rebind: it resumes there.
   While a rebind is queued or running, Super-Index and Reset are refused for that
   channel (the menu shows the active job), so they cannot replace it.
   - **Re-running a finished rebind:** forward the latest message, tap Rebind; the bot
     answers "Rebind already done" with a **🔁 Rebind again from message 1** button. Use
     it after a rollback, or to fix rows hidden as `needs_rebind` in a range that was
     already scanned. ("Reset & Start Fresh" also clears the rebind checkpoints of that
     channel, but it then runs a normal index, not a rebind.)
   - Expect about **40-50 minutes per 100,000 channel messages** (longer if Telegram asks
     the bot to slow down; that is handled automatically). The ETA in the status message
     is based on the measured speed.
   - When it finishes, the log channel gets `#RebindComplete` with the number of rows on
     the new bot and the number still on another bot.
   - Only a Rebind of the channel a file was posted in fixes that file. A normal index
     or Super-Index never replaces an existing row's file ID (duplicates are skipped).
     Rows whose file is not in this channel (from another channel, or saved without a
     source message) need a Rebind of their own channel; if that channel is gone they
     keep showing "being refreshed".
7. **Verify a few deliveries:** open @YourNewBot, tap Start, search 3-5 titles (old and
   new) and get the files. Each must arrive as a normal file. "This file is being
   refreshed" means that file was not rebound yet: check the rebind finished.
8. **Broadcast once:** first `python tools/moved_bot.py --dry-run` (counts the users and
   groups), then `python tools/moved_bot.py --broadcast`. It sends at most about 20
   messages a second, waits out Telegram flood limits, skips banned users, counts blocked
   and unreachable chats, and prints
   `broadcast done: ... sent=N failed=N blocked=N unreachable=N uncertain=N`. Progress is
   kept in `runtime/moved_broadcast_progress.jsonl`. Running it again never resends to
   sent, blocked or unreachable chats; chats Telegram refused (`failed`) are retried;
   `uncertain` chats (a timeout, so the message may have arrived) are skipped unless you
   add `--retry-uncertain`. Delete that file only to announce again.
9. **Final check:** `/start` on the old bot shows the move card with both buttons; the
   "Open ..." button opens @YourNewBot and shows the normal welcome; a test group with
   @YourNewBot gets results; `runtime/bot.log` has no errors. In @BotFather, copy the old
   bot's description, about text, picture, commands, group privacy and mini app domain to
   the new bot.

## Rolling back

Stop `tools/moved_bot.py` and `run.py`, put the old token back in `BOT_TOKEN`, remove
`OLD_BOT_TOKEN`, and start `run.py` again. The old `*-all-in-one.session` is picked up
again because its bot id matches. Rows already rebound now belong to the new bot, so the
old bot shows "being refreshed" for them (or copies them from the channel) until you run
a Rebind with the old bot. Its checkpoint is separate from the new bot's, so it starts at
message 1.
