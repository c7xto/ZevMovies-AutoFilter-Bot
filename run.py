"""Launcher and supervisor: the one start command for every host.

    python run.py

Starts the bot (and, with WEBAPP_ENABLED=true, the mini app server and the
quick-tunnel runner), restarts any process that exits (with capped backoff),
writes each process's output to runtime/<name>.log (rotated by size) and stops
everything cleanly on Ctrl+C / SIGTERM.

Update protocol (see docs/UPDATE.md): /update writes runtime/update_state.json
with result "pending" and the bot exits with RESTART_CODE.  run.py then
restarts everything and watches the new bot: if it does not become ready
within UPDATE_READY_TIMEOUT seconds, or exits twice before becoming ready,
run.py resets the checkout to previous_commit (reinstalling requirements when
they differ), records result "rolled_back" with the reason and starts again.
The bot reports the result to the admins on its next start.

This file must stay importable without side effects: plugins/updater.py and
the tests import its helpers.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESTART_CODE = 75
SUPERVISOR_ENV = "BOT_SUPERVISED"
STATE_FILE_NAME = "update_state.json"
READY_FILE_NAME = "ready"  # written and refreshed by bot.py once fully ready
MAX_CRASHES_BEFORE_READY = 2
HEALTHY_RUN_SECONDS = 60  # a run this long resets the restart backoff
_COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")

logger = logging.getLogger("run")


# ── helpers shared with plugins/updater.py ──────────────────────────────────

def env_flag(name: str, default: bool = False, env=None) -> bool:
    value = (env if env is not None else os.environ).get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_number(name: str, default: float, env=None) -> float:
    try:
        return float((env if env is not None else os.environ).get(name) or default)
    except ValueError:
        return default


def runtime_dir(env=None) -> Path:
    """Same directory bot.py uses for its lock, session and ready marker."""
    value = (env if env is not None else os.environ).get("SESSION_WORKDIR")
    return ROOT / Path(value).expanduser() if value else ROOT / "runtime"


def is_commit(value) -> bool:
    return isinstance(value, str) and bool(_COMMIT_RE.match(value))


def requirements_changed(paths) -> bool:
    """True when any requirements*.txt / requirements*.lock file is listed."""
    for raw in paths:
        name = Path(str(raw).strip()).name
        if name.startswith("requirements") and name.endswith((".txt", ".lock")):
            return True
    return False


def requirements_file(root: Path = ROOT) -> Path:
    lock = root / "requirements.lock"
    return lock if lock.is_file() else root / "requirements.txt"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_state(path: Path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        logger.error("update state unreadable (%s): no rollback protection for this update", type(error).__name__)
        return None
    return data if isinstance(data, dict) else None


def write_state(path: Path, data: dict, *, attempts: int = 20, delay: float = 0.1) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    for attempt in range(attempts):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # Windows refuses the replace while another process has the file open.
            if attempt + 1 >= attempts:
                raise
            time.sleep(delay)


def load_settings(env_file: Path, environ=None) -> dict:
    """run.py's own settings: .env values overridden by the real environment.

    os.environ is not modified, so every child started later reads .env
    itself and picks up edits made since run.py started."""
    try:
        from dotenv import dotenv_values

        values = {k: v for k, v in dotenv_values(env_file).items() if v is not None}
    except ImportError:
        logger.error("python-dotenv is missing: .env is ignored, so the mini app will not start")
        values = {}
    values.update(environ if environ is not None else os.environ)
    return values


# ── pure decisions (unit-tested) ────────────────────────────────────────────

def watch_decision(*, ready: bool, exited: bool, crashes: int, elapsed: float,
                   timeout: float, max_crashes: int = MAX_CRASHES_BEFORE_READY) -> str:
    """Next step for a bot started after an update (state result "pending").

    ``crashes`` counts earlier exits before ready in this update window.
    Returns "confirm", "retry", "rollback" or "wait".
    """
    if ready:
        return "confirm"
    if exited:
        return "rollback" if crashes + 1 >= max_crashes else "retry"
    if elapsed >= timeout:
        return "rollback"
    return "wait"


def backoff_delay(failures: int, cap: float) -> float:
    """Seconds before restart number ``failures`` (1, 2, 4, ... capped)."""
    if failures <= 0:
        return 0.0
    return float(min(cap, 2 ** min(failures - 1, 16)))


# ── git / pip ───────────────────────────────────────────────────────────────

def run_cmd(args, *, cwd: Path = ROOT, timeout: float = 120):
    """Run a command; returns (returncode, combined output). Never raises."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        done = subprocess.run(
            list(args), cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {int(timeout)}s"
    except OSError as error:
        return 127, str(error)
    return done.returncode, done.stdout.decode("utf-8", "replace").strip()


def perform_rollback(state: dict, reason: str, *, root: Path = ROOT,
                     runner=run_cmd, python: str = sys.executable) -> dict:
    """Reset the checkout to state["previous_commit"]; returns the new state."""
    state = dict(state)
    previous = state.get("previous_commit")
    state["finished_at"] = utc_now()
    if not is_commit(previous):
        state.update(result="rollback_failed",
                     reason=f"{reason}; no valid previous commit recorded")
        return state
    code, changed = runner(["git", "diff", "--name-only", previous, "HEAD"], cwd=root, timeout=60)
    reinstall = code != 0 or requirements_changed(changed.splitlines())
    code, output = runner(["git", "reset", "--hard", previous], cwd=root, timeout=120)
    if code != 0:
        state.update(result="rollback_failed",
                     reason=f"{reason}; git reset failed: {output[-300:]}")
        return state
    note = ""
    if reinstall:
        req = requirements_file(root)
        code, output = runner([python, "-m", "pip", "install", "-r", str(req)], cwd=root, timeout=1200)
        if code != 0:
            note = f"; pip reinstall failed: {output[-300:]}"
            logger.error("rolled back, but the old packages could not be installed again")
    state.update(result="rolled_back", reason=reason + note)
    return state


# ── child processes ─────────────────────────────────────────────────────────

class Child:
    def __init__(self, name: str, argv, log_dir: Path, *, max_bytes: int, backups: int, echo: bool = True):
        self.name = name
        self.argv = list(argv)
        self.echo = echo
        self.proc = None
        self.started_mono = 0.0
        self.started_wall = 0.0
        self.failures = 0
        self.next_start = 0.0
        self.log = logging.getLogger(f"run.child.{name}")
        self.log.propagate = False
        self.log.setLevel(logging.INFO)
        if not self.log.handlers:
            log_dir.mkdir(parents=True, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(
                log_dir / f"{name}.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8", delay=True)
            handler.setFormatter(logging.Formatter("%(message)s"))
            self.log.addHandler(handler)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        env[SUPERVISOR_ENV] = "1"
        # Each child leads its own process group/session, so run.py can stop
        # the whole tree (e.g. the tunnel runner and its cloudflared).
        group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                 else {"start_new_session": True})
        self.proc = subprocess.Popen(
            self.argv, cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **group,
        )
        self.started_mono = time.monotonic()
        self.started_wall = time.time()
        logger.info("started %s (pid %s)", self.name, self.proc.pid)
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True,
                         name=f"pump-{self.name}").start()

    def _pump(self, proc) -> None:
        for raw in iter(proc.stdout.readline, b""):
            self.log.info(raw.decode("utf-8", "replace").rstrip("\r\n"))
            if self.echo:
                try:
                    sys.stdout.buffer.write(raw)
                    sys.stdout.buffer.flush()
                except (OSError, ValueError, AttributeError):
                    pass
        proc.stdout.close()

    def request_stop(self) -> bool:
        """Ask the child's process group to stop gracefully (SIGTERM on POSIX,
        CTRL_BREAK on Windows, which the children map to their clean
        shutdown).  False when the request could not be sent."""
        if not self.alive():
            return True
        try:
            if os.name == "nt":
                os.kill(self.proc.pid, signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(self.proc.pid, signal.SIGTERM)
            return True
        except (OSError, AttributeError):
            return False

    def kill_tree(self) -> None:
        """Last resort: kill the child and everything it started."""
        if self.proc is None:
            return
        if os.name == "nt":
            run_cmd(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], timeout=30)
        else:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass
        if self.alive():
            try:
                self.proc.kill()
            except OSError:
                pass

    def wait_or_kill(self, timeout: float) -> None:
        if self.proc is None:
            return
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            logger.warning("%s did not stop in %ss; killing its process tree", self.name, int(timeout))
            self.kill_tree()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                pass
        if os.name != "nt":
            # The child is gone; make sure nothing it started outlives it.
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass

    def stop(self, timeout: float) -> None:
        if not self.alive():
            return
        self.wait_or_kill(timeout if self.request_stop() else 0)


class Supervisor:
    def __init__(self, env=None):
        self.env = env if env is not None else os.environ
        self.runtime = runtime_dir(self.env)
        self.state_path = self.runtime / STATE_FILE_NAME
        self.ready_path = self.runtime / READY_FILE_NAME
        self.ready_timeout = env_number("UPDATE_READY_TIMEOUT", 300, self.env)
        self.backoff_cap = env_number("RUN_BACKOFF_CAP", 60, self.env)
        self.stop_timeout = env_number("RUN_STOP_TIMEOUT", 30, self.env)
        log_kwargs = dict(max_bytes=int(env_number("RUN_LOG_MAX_BYTES", 5_000_000, self.env)),
                          backups=int(env_number("RUN_LOG_BACKUPS", 3, self.env)))
        self.children = [Child("bot", [sys.executable, "bot.py"], self.runtime, **log_kwargs)]
        if env_flag("WEBAPP_ENABLED", False, self.env):
            self.children.append(Child("webapp", [sys.executable, "-m", "webapp.server"], self.runtime, **log_kwargs))
            if (self.env.get("WEBAPP_TUNNEL") or "").strip().lower() == "quick":
                self.children.append(Child("tunnel", [sys.executable, "-m", "webapp.run_tunnel"], self.runtime, **log_kwargs))
        self.bot = self.children[0]
        self.watching = False
        self.crashes = 0
        self.stop_signal = None

    # signals
    def request_stop(self, signum, _frame=None) -> None:
        if self.stop_signal is None:
            logger.info("stop requested (signal %s)", signum)
        self.stop_signal = signum

    def install_signals(self) -> None:
        signal.signal(signal.SIGINT, self.request_stop)
        signal.signal(signal.SIGTERM, self.request_stop)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, self.request_stop)

    # state / readiness
    def bot_ready(self) -> bool:
        try:
            return self.ready_path.stat().st_mtime >= self.bot.started_wall - 2
        except OSError:
            return False

    def current_head(self) -> str:
        code, out = run_cmd(["git", "rev-parse", "HEAD"], timeout=30)
        return out.strip() if code == 0 else ""

    def load_watch(self) -> None:
        """Watch the bot when a pending update matches the checked-out commit.

        A pending state whose new_commit is not HEAD is stale (an old session,
        a manual checkout): it is marked "stale" and never rolled back."""
        state = read_state(self.state_path)
        self.watching = False
        self.crashes = 0
        if not (state and state.get("result") == "pending"):
            return
        head = self.current_head()
        new = str(state.get("new_commit") or "")
        if not is_commit(new) or head != new:
            logger.warning("ignoring a stale pending update (state expects %s, HEAD is %s)",
                           new[:12] or "?", head[:12] or "unknown")
            state.update(result="stale", finished_at=utc_now(),
                         reason=f"HEAD was {head[:12] or 'unknown'} when run.py checked it")
            write_state(self.state_path, state)
            return
        self.watching = True
        logger.info("watching update %s -> %s", str(state.get("previous_commit", "?"))[:12], new[:12])

    def finish_watch(self, result: str, reason: str = "") -> None:
        state = read_state(self.state_path) or {}
        if result == "ok":
            state.update(result="ok", finished_at=utc_now())
            write_state(self.state_path, state)
            logger.info("update confirmed: bot is ready")
        else:
            logger.error("update failed (%s); rolling back", reason)
            self.stop_all()
            state = perform_rollback(state, reason)
            write_state(self.state_path, state)
            logger.info("rollback result: %s", state.get("result"))
            self.start_all()
        self.watching = False

    # lifecycle
    def start_all(self) -> None:
        self.load_watch()
        for child in self.children:
            if not child.alive():
                child.failures = 0
                child.start()

    def stop_all(self) -> None:
        """Ask every child to stop, give them RUN_STOP_TIMEOUT seconds in
        total, then kill whatever process tree is left."""
        alive = [child for child in reversed(self.children) if child.alive()]
        requested = {child.name: child.request_stop() for child in alive}
        deadline = time.monotonic() + self.stop_timeout
        for child in alive:
            remaining = max(0.0, deadline - time.monotonic()) if requested[child.name] else 0.0
            child.wait_or_kill(remaining)

    def schedule_restart(self, child: Child, now: float) -> None:
        ran = now - child.started_mono
        child.failures = 1 if ran >= HEALTHY_RUN_SECONDS else child.failures + 1
        delay = backoff_delay(child.failures, self.backoff_cap)
        child.next_start = now + delay
        logger.warning("%s exited with code %s; restarting in %ss",
                       child.name, child.proc.returncode, int(delay))
        child.proc = None

    def tick(self) -> None:
        if self.stop_signal is not None:
            return
        now = time.monotonic()
        bot = self.bot
        if self.watching and bot.alive():
            decision = watch_decision(ready=self.bot_ready(), exited=False, crashes=self.crashes,
                                      elapsed=now - bot.started_mono, timeout=self.ready_timeout)
            if decision == "confirm":
                self.finish_watch("ok")
            elif decision == "rollback":
                self.finish_watch("rolled_back",
                                  f"the updated bot was not ready within {int(self.ready_timeout)}s")
                return
        for child in self.children:
            if child.proc is None or child.alive():
                continue
            code = child.proc.returncode
            if child is bot and not self.watching:
                if code != RESTART_CODE:
                    self.load_watch()  # an update whose restart code was lost
                if code == RESTART_CODE or self.watching:
                    logger.info("bot exited (code %s) for an update or restart; restarting all processes", code)
                    child.proc = None
                    self.stop_all()
                    self.start_all()
                    return
                self.schedule_restart(child, now)
            elif child is bot:
                decision = watch_decision(ready=self.bot_ready(), exited=True, crashes=self.crashes,
                                          elapsed=now - bot.started_mono, timeout=self.ready_timeout)
                self.crashes += 1
                if decision == "rollback":
                    self.finish_watch("rolled_back",
                                      f"the updated bot exited (code {code}) {self.crashes} times before it was ready")
                    return
                self.schedule_restart(child, now)
            else:
                self.schedule_restart(child, now)
        for child in self.children:
            if child.proc is None and now >= child.next_start:
                child.start()

    def run(self) -> int:
        self.install_signals()
        try:
            try:
                self.start_all()
            except Exception:  # tick() starts what is missing
                logger.exception("start failed; continuing")
            while self.stop_signal is None:
                try:
                    self.tick()
                except Exception:  # run.py must outlive any single failure
                    logger.exception("supervisor step failed; continuing")
                time.sleep(1)
        finally:
            # Children run in their own process groups, so Ctrl+C does not
            # reach them: stop_all() asks them and waits RUN_STOP_TIMEOUT.
            self.stop_all()
            logger.info("all processes stopped")
        return 0


def main() -> int:
    os.chdir(ROOT)
    # Read .env without exporting it: children load .env themselves on every
    # (re)start, so edits apply after /update or a crash restart.
    supervisor = Supervisor(load_settings(ROOT / ".env"))
    supervisor.runtime.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout),
                logging.handlers.RotatingFileHandler(
                    supervisor.runtime / "run.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [run] %(levelname)s %(message)s",
                        handlers=handlers)
    return supervisor.run()


if __name__ == "__main__":
    sys.exit(main())
