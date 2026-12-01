"""Expose the mini app through a Cloudflare quick tunnel.

Starts cloudflared, reads the random ``https://*.trycloudflare.com`` URL from
its output, stores it in ``bot_config.webapp_url`` (the bot re-points its
menu button to it), clears it again when cloudflared exits (so the buttons
reset instead of pointing at a dead tunnel) and restarts cloudflared with
backoff.

Run from the repository root:  python -m webapp.run_tunnel
"""

import asyncio
import logging
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

TUNNEL_ARGS = ("tunnel", "--url", "http://127.0.0.1:8080", "--no-autoupdate")  # server binds 127.0.0.1
BACKOFF_START, BACKOFF_MAX = 2, 300
HEALTHY_RUN_SECONDS = 120   # a run this long resets the backoff

_URL_RE = re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com\b")

logger = logging.getLogger("webapp.tunnel")


def cloudflared_path() -> str:
    """The cloudflared binary: CLOUDFLARED_PATH env, else ``cloudflared`` on PATH."""
    return os.getenv("CLOUDFLARED_PATH", "").strip() or "cloudflared"


def parse_tunnel_url(line: str):
    """The quick-tunnel URL in one line of cloudflared output, or None."""
    for match in _URL_RE.finditer(str(line or "")):
        if match.group(1) != "api":
            return match.group(0)
    return None


async def save_url(url: str) -> bool:
    """Store the URL ('' clears it); True only when the config write happened."""
    from database.db import db

    return bool(await db.update_config_fields({
        "webapp_url": url,
        "webapp_url_updated_at": datetime.now(timezone.utc),
    }))


async def _write_url(save, url: str) -> bool:
    try:
        ok = await save(url)
    except Exception as error:
        logger.error("Could not %s webapp_url (%s)", "save" if url else "clear", type(error).__name__)
        return False
    if ok:
        logger.info("webapp_url %s", f"set to {url}" if url else "cleared")
    else:
        logger.error("webapp_url not %s: config database unavailable", "saved" if url else "cleared")
    return bool(ok)


_TUNNEL_ENV = {
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
}


async def run_once(save=save_url) -> int:
    """One cloudflared run; returns its exit code."""
    process = await asyncio.create_subprocess_exec(
        cloudflared_path(), *TUNNEL_ARGS,
        # It needs no token or database address.
        env={k: v for k, v in os.environ.items() if k.upper() in _TUNNEL_ENV},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    saved = None
    try:
        async for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            print(f"[cloudflared] {line}", flush=True)
            url = parse_tunnel_url(line)
            if url and url != saved and await _write_url(save, url):
                saved = url
        return await process.wait()
    finally:
        if process.returncode is None:
            try:
                process.terminate()
                await asyncio.wait_for(process.wait(), 10)
            except ProcessLookupError:
                pass
            except TimeoutError:
                process.kill()
        if saved:  # the tunnel is gone: reset the buttons
            await _write_url(save, "")


async def run_forever():
    backoff = BACKOFF_START
    while True:
        started = time.monotonic()
        try:
            code = await run_once()
            logger.warning("cloudflared exited with code %s", code)
        except FileNotFoundError:
            logger.error("cloudflared not found at %s (set CLOUDFLARED_PATH)", cloudflared_path())
        except Exception as error:
            logger.error("cloudflared run failed (%s)", type(error).__name__)
        if time.monotonic() - started >= HEALTHY_RUN_SECONDS:
            backoff = BACKOFF_START
        logger.info("Restarting cloudflared in %s s", backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, BACKOFF_MAX)


def install_stop_handlers(task, loop) -> list:
    """SIGTERM (POSIX, from run.py / docker stop) and SIGBREAK (Windows,
    run.py's CTRL_BREAK) cancel ``task``, so run_once's finally stops
    cloudflared and clears webapp_url instead of leaving an orphan."""
    def stop(signum, _frame=None):
        logger.info("Stop signal %s received; stopping cloudflared", signum)
        loop.call_soon_threadsafe(task.cancel)

    installed = []
    for name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, stop)
            installed.append(sig)
    return installed


async def _main():
    install_stop_handlers(asyncio.current_task(), asyncio.get_running_loop())
    try:
        await run_forever()
    except asyncio.CancelledError:
        logger.info("Tunnel runner stopped")


def main():
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
