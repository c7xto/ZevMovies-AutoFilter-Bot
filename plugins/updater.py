"""Admin-only /update: pull the bot's repository, self-check and restart.

/update            fetch UPDATE_REMOTE/UPDATE_BRANCH, show what would change,
                   [✅ Update] fast-forwards, reinstalls requirements if they
                   changed, runs a self-check and restarts through run.py.
/update rollback   go back to the commit before the last update.

The restart is a request to run.py: write runtime/update_state.json, stop the
client, exit with run.RESTART_CODE.  run.py rolls back by itself when the new
version never becomes ready.  All git/pip work runs in asyncio subprocesses
with timeouts, so the event loop never blocks.  See docs/UPDATE.md.
"""

from __future__ import annotations

import asyncio
import base64
import html
import logging
import os
import re
import signal
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import run as launcher
from plugins.callbacks import answer_callback_safely
from utils import ADMIN_ID

logger = logging.getLogger(__name__)

ROOT = launcher.ROOT
MAX_LISTED_COMMITS = 15
CALLBACK_PREFIX = "upd:"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_CALLBACK_RE = re.compile(r"^upd:(go|rb):([0-9a-f]{40})$")
_lock = asyncio.Lock()
_exit_code = 0
WATCHDOG_SECONDS = 90
_watchdog_timer = threading.Timer

SMOKE_CODE = (
    "import asyncio, importlib, os, pkgutil\n"
    "asyncio.set_event_loop(asyncio.new_event_loop())\n"
    "names = ['utils', 'tmdb', 'database.db']\n"
    "names += ['plugins.' + m.name for m in pkgutil.iter_modules(['plugins'])]\n"
    "if os.path.isfile(os.path.join('webapp', 'server.py')): names.append('webapp.server')\n"
    "for name in names: importlib.import_module(name)\n"
    "print('imported', len(names), 'modules')\n"
)


# ── configuration ───────────────────────────────────────────────────────────

def update_remote() -> str:
    return (os.getenv("UPDATE_REMOTE") or "origin").strip()


def update_branch() -> str:
    return (os.getenv("UPDATE_BRANCH") or "main").strip()


def state_path() -> Path:
    return launcher.runtime_dir() / launcher.STATE_FILE_NAME


def is_supervised() -> bool:
    return os.environ.get(launcher.SUPERVISOR_ENV) == "1"


def _token_env() -> dict:
    """Auth header for a private repo, passed through git's env config so the
    token never appears in argv, remote URLs or logs."""
    token = (os.getenv("UPDATE_TOKEN") or "").strip()
    if not token:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


def _redact(text: str) -> str:
    token = (os.getenv("UPDATE_TOKEN") or "").strip()
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        text = text.replace(token, "***").replace(basic, "***")
    return text


# ── subprocesses ────────────────────────────────────────────────────────────

async def run_cmd(args, *, cwd: Path = ROOT, timeout: float = 120, extra_env=None):
    """(returncode, combined output) of a command; never blocks the loop."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    env.update(extra_env or {})
    try:
        proc = await asyncio.create_subprocess_exec(
            *[str(a) for a in args], cwd=str(cwd), env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as error:
        return 127, _redact(str(error))
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"timed out after {int(timeout)}s"
    return proc.returncode, _redact(out.decode("utf-8", "replace").strip())


_verified_roots: set = set()


def _same_path(a, b) -> bool:
    return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))


async def git(root: Path, *args, timeout: float = 60, extra_env=None):
    """git in ``root``, refused unless ``root`` is the top of its checkout
    (never touch a parent repository the bot folder happens to sit in)."""
    key = str(root)
    if key not in _verified_roots:
        code, top = await run_cmd(["git", "rev-parse", "--show-toplevel"], cwd=root, timeout=30)
        if code != 0 or not _same_path(top.strip(), root):
            return 128, (f"{root} is not the top folder of a git checkout "
                         f"(git reports: {top.strip()[-200:] or 'nothing'}); refusing to run git.")
        _verified_roots.add(key)
    return await run_cmd(["git", *args], cwd=root, timeout=timeout, extra_env=extra_env)


# ── version info ────────────────────────────────────────────────────────────

def parse_commit_line(line: str) -> dict:
    """``%H%x1f%h%x1f%ci%x1f%s`` → {hash, short, date, subject}."""
    parts = (line or "").strip().split("\x1f")
    parts += [""] * (4 - len(parts))
    return {"hash": parts[0], "short": parts[1], "date": parts[2][:16], "subject": parts[3]}


def parse_ahead_behind(text: str) -> tuple[int, int]:
    """``git rev-list --left-right --count HEAD...X`` → (ahead, behind)."""
    left, right = (text or "0 0").split()[:2]
    return int(left), int(right)


async def commit_info(root: Path, rev: str = "HEAD") -> dict:
    code, out = await git(root, "log", "-1", "--format=%H%x1f%h%x1f%ci%x1f%s", rev)
    return parse_commit_line(out) if code == 0 else {"hash": "", "short": "?", "date": "", "subject": out}


async def dirty_files(root: Path) -> list[str]:
    code, out = await git(root, "status", "--porcelain", "--untracked-files=no")
    if code != 0:
        return [out or "git status failed"]
    return [line for line in out.splitlines() if line.strip()]


@dataclass
class UpdateCheck:
    current: dict = field(default_factory=dict)
    local_branch: str = ""
    remote: str = ""
    branch: str = ""
    target: str = ""
    ahead: int = 0
    behind: int = 0
    commits: list = field(default_factory=list)
    changed_files: list = field(default_factory=list)
    requirements_changed: bool = False
    dirty: list = field(default_factory=list)
    error: str = ""
    note: str = ""

    @property
    def refusal(self) -> str:
        if self.error:
            return self.error
        if self.dirty:
            return ("The working tree has local changes, so it cannot be updated safely:\n"
                    + "\n".join(self.dirty[:10]))
        if self.ahead and self.behind:
            return (f"The local branch has diverged from {self.remote}/{self.branch} "
                    f"({self.ahead} local commit(s) not on the remote); a fast-forward is impossible.")
        if self.ahead:
            return f"The local branch is {self.ahead} commit(s) ahead of {self.remote}/{self.branch}; nothing to update."
        if not self.behind:
            return "Already up to date."
        return ""


async def _ensure_remote(root: Path, remote: str, url: str) -> str:
    if re.search(r"://[^/]*@", url):
        raise ValueError("UPDATE_REPO must not contain credentials; use UPDATE_TOKEN for a private repo.")
    code, current = await git(root, "remote", "get-url", remote)
    if code != 0:
        code, out = await git(root, "remote", "add", remote, url)
        if code != 0:
            raise ValueError(f"Could not add remote {remote}: {out}")
        return f"Remote {remote} added."
    if current.rstrip("/").removesuffix(".git") != url.rstrip("/").removesuffix(".git"):
        code, out = await git(root, "remote", "set-url", remote, url)
        if code != 0:
            raise ValueError(f"Could not set remote {remote}: {out}")
        return f"Remote {remote} now points to UPDATE_REPO."
    return ""


async def check_updates(root: Path = ROOT, remote: str | None = None, branch: str | None = None,
                        repo_url: str | None = None) -> UpdateCheck:
    remote = remote or update_remote()
    branch = branch or update_branch()
    repo_url = (os.getenv("UPDATE_REPO") or "").strip() if repo_url is None else repo_url
    check = UpdateCheck(remote=remote, branch=branch)
    if not (_NAME_RE.match(remote) and _NAME_RE.match(branch)):
        check.error = "UPDATE_REMOTE / UPDATE_BRANCH contain unsupported characters."
        return check
    check.current = await commit_info(root)
    if not check.current["hash"]:
        check.error = f"Not a git checkout: {check.current['subject']}"
        return check
    _, check.local_branch = await git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if repo_url:
        try:
            check.note = await _ensure_remote(root, remote, repo_url)
        except ValueError as error:
            check.error = str(error)
            return check
    code, out = await git(root, "fetch", "--quiet", "--no-tags", remote,
                          f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
                          timeout=180, extra_env=_token_env())
    if code != 0:
        check.error = f"git fetch {remote} {branch} failed:\n{out[-500:]}"
        return check
    code, target = await git(root, "rev-parse", "--verify", f"refs/remotes/{remote}/{branch}^{{commit}}")
    if code != 0:
        check.error = f"Branch {remote}/{branch} not found."
        return check
    check.target = target.strip()
    code, out = await git(root, "rev-list", "--left-right", "--count", f"HEAD...{check.target}")
    if code != 0:
        check.error = f"Could not compare with {remote}/{branch}: {out}"
        return check
    check.ahead, check.behind = parse_ahead_behind(out)
    check.dirty = await dirty_files(root)
    if check.behind:
        _, log = await git(root, "log", "--format=%h%x1f%s", f"-n{MAX_LISTED_COMMITS}", f"HEAD..{check.target}")
        check.commits = [tuple((line.split("\x1f") + [""])[:2]) for line in log.splitlines() if line]
        _, diff = await git(root, "diff", "--name-only", "HEAD", check.target)
        check.changed_files = [line for line in diff.splitlines() if line.strip()]
        check.requirements_changed = launcher.requirements_changed(check.changed_files)
    return check


def _esc(value) -> str:
    return html.escape(str(value or ""), quote=False)


def format_commit(info: dict) -> str:
    return f"<code>{_esc(info.get('short'))}</code> {_esc(info.get('date'))} — {_esc(info.get('subject'))}"


def format_check(check: UpdateCheck, active_indexes: int = 0) -> str:
    lines = ["<b>🔄 Update</b>", f"Current: {format_commit(check.current)}"]
    if check.local_branch:
        lines.append(f"Branch: <code>{_esc(check.local_branch)}</code> ← "
                     f"<code>{_esc(check.remote)}/{_esc(check.branch)}</code>")
    if check.note:
        lines.append(_esc(check.note))
    if check.refusal:
        lines += ["", f"⛔ {_esc(check.refusal)}"]
        return "\n".join(lines)
    lines += ["", f"<b>{check.behind} new commit(s):</b>"]
    lines += [f"• <code>{_esc(short)}</code> {_esc(subject)}" for short, subject in check.commits]
    if check.behind > len(check.commits):
        lines.append(f"… and {check.behind - len(check.commits)} more")
    lines.append(f"\n{len(check.changed_files)} file(s) changed.")
    lines.append("📦 Requirements changed: they will be reinstalled."
                 if check.requirements_changed else "Requirements unchanged.")
    if active_indexes:
        lines.append(f"\n⚠️ {active_indexes} bulk index job(s) running. Updating restarts the bot; "
                     "the job resumes from its checkpoint. Update anyway?")
    return "\n".join(lines)


def active_bulk_indexes() -> int:
    try:
        from plugins import bulk_indexer

        return len(bulk_indexer._active_indexes)
    except Exception:
        return 0


# ── apply ───────────────────────────────────────────────────────────────────

async def self_check(root: Path = ROOT, python: str = sys.executable,
                     run_tests: bool | None = None, smoke_code: str = SMOKE_CODE) -> tuple[bool, str]:
    """Compile every tracked Python path, import-smoke the bot without
    starting a client and optionally run pytest.  Runs in subprocesses."""
    code, tracked = await git(root, "ls-files", "--", "*.py")
    targets = sorted({line.split("/")[0] for line in tracked.splitlines() if line.strip()})
    if targets:
        code, out = await run_cmd([python, "-m", "compileall", "-q", *targets], cwd=root, timeout=300)
        if code != 0:
            return False, f"compile failed:\n{out[-800:]}"
    code, out = await run_cmd([python, "-c", smoke_code], cwd=root, timeout=180)
    if code != 0:
        return False, f"import smoke failed:\n{out[-800:]}"
    if run_tests is None:
        run_tests = launcher.env_flag("UPDATE_RUN_TESTS", False)
    if run_tests:
        timeout = launcher.env_number("UPDATE_TEST_TIMEOUT", 900)
        code, out = await run_cmd([python, "-m", "pytest", "-q", "-x", "tests/"], cwd=root, timeout=timeout)
        if code != 0:
            return False, f"tests failed:\n{out[-800:]}"
    return True, "self-check passed"


async def _pip_install(root: Path, python: str) -> tuple[int, str]:
    req = launcher.requirements_file(root)
    return await run_cmd([python, "-m", "pip", "install", "-r", str(req)], cwd=root, timeout=1200)


async def restore_previous(root: Path, previous: str, requirements: bool, python: str = sys.executable) -> str:
    """Reset to ``previous`` (reinstalling requirements when they differed);
    returns a message that says honestly whether that worked."""
    code, out = await git(root, "reset", "--hard", previous, timeout=120)
    if code != 0:
        return f"⚠️ Could not restore {previous[:7]} (git: {out[-300:]}); check the server. No restart."
    if requirements:
        code, out = await _pip_install(root, python)
        if code != 0:
            return (f"⚠️ Restored {previous[:7]}, but reinstalling its requirements failed "
                    f"({out[-300:]}); check the server before restarting. No restart.")
    return f"Restored {previous[:7]}; no restart."


async def switch_to(target: str, *, mode: str, root: Path = ROOT, python: str = sys.executable,
                    checker=None) -> tuple[bool, str, dict | None]:
    """Move the checkout to ``target`` ("update": fast-forward only,
    "rollback": hard reset), reinstall requirements if they differ and
    self-check.  Any failure restores the previous commit.  Returns
    (ok, message, state-to-write)."""
    if not launcher.is_commit(target):
        return False, "Invalid target commit.", None
    checker = checker or self_check
    dirty = await dirty_files(root)
    if dirty:
        return False, "The working tree has local changes; refusing:\n" + "\n".join(dirty[:10]), None
    code, previous = await git(root, "rev-parse", "HEAD")
    previous = previous.strip()
    if code != 0 or not launcher.is_commit(previous):
        return False, "Could not read the current commit.", None
    if previous == target:
        return False, "Already at that commit.", None
    if mode == "update":
        code, _ = await git(root, "merge-base", "--is-ancestor", "HEAD", target)
        if code != 0:
            return False, "The target is no longer a fast-forward of the current commit; run /update again.", None
    _, diff = await git(root, "diff", "--name-only", previous, target)
    requirements = launcher.requirements_changed(diff.splitlines())
    if mode == "update":
        code, out = await git(root, "merge", "--ff-only", target, timeout=120)
    else:
        code, out = await git(root, "reset", "--hard", target, timeout=120)
    if code != 0:
        await git(root, "reset", "--hard", previous, timeout=120)
        return False, f"git failed:\n{out[-500:]}", None

    async def restore(reason: str) -> tuple[bool, str, None]:
        return False, f"{reason}\n{await restore_previous(root, previous, requirements, python)}", None

    if requirements:
        code, out = await _pip_install(root, python)
        if code != 0:
            return await restore(f"pip install failed:\n{out[-500:]}")
    ok, detail = await checker(root=root, python=python)
    if not ok:
        return await restore(f"Self-check failed: {detail}")
    state = {
        "kind": mode,
        "previous_commit": previous,
        "new_commit": target,
        "requirements_changed": requirements,
        "started_at": launcher.utc_now(),
        "result": "pending",
    }
    return True, detail, state


def request_restart(delay: float = 1.5) -> None:
    """Ask run.py for a restart: stop the client gracefully (Kurigram's idle()
    returns on SIGTERM and run() calls stop()), then bot.py exits with
    RESTART_CODE via requested_exit_code()."""
    global _exit_code
    _exit_code = launcher.RESTART_CODE
    asyncio.get_running_loop().call_later(delay, signal.raise_signal, signal.SIGTERM)
    # Watchdog: if the graceful stop hangs, exit anyway so run.py restarts us.
    timer = _watchdog_timer(delay + WATCHDOG_SECONDS, _force_restart_exit)
    timer.daemon = True
    timer.start()


def _force_restart_exit() -> None:
    logger.error("Graceful stop did not finish in time; forcing exit %s", launcher.RESTART_CODE)
    os._exit(launcher.RESTART_CODE)


def requested_exit_code() -> int:
    return _exit_code


# ── rollback target / startup report ────────────────────────────────────────

async def rollback_target(root: Path = ROOT, state: dict | None = None) -> str:
    """The commit before the last update/rollback, else HEAD@{1}; '' if none.

    After an automatic rollback HEAD@{1} is the broken commit, so there is
    nothing to roll back to."""
    if state and state.get("result") == "rolled_back":
        return ""
    _, head = await git(root, "rev-parse", "HEAD")
    head = head.strip()
    if state and state.get("new_commit") == head and launcher.is_commit(state.get("previous_commit")):
        return state["previous_commit"]
    code, out = await git(root, "rev-parse", "--verify", "--quiet", "HEAD@{1}")
    out = out.strip()
    return out if code == 0 and launcher.is_commit(out) and out != head else ""


def format_result(state: dict, head: dict | None = None) -> str:
    new = str(state.get("new_commit") or "")[:7]
    prev = str(state.get("previous_commit") or "")[:7]
    result = state.get("result")
    reason = _esc(state.get("reason"))
    now = f"\nNow running: {format_commit(head)}" if head and head.get("hash") else ""
    if result == "ok":
        if state.get("kind") == "rollback":
            return f"↩️ Rolled back to <code>{new}</code>.{now}"
        return f"✅ Updated <code>{prev}</code> → <code>{new}</code>.{now}"
    if result == "rolled_back":
        return (f"⚠️ The update to <code>{new}</code> failed and was rolled back to "
                f"<code>{prev}</code>.\nReason: {reason}{now}")
    if result == "rollback_failed":
        return (f"❌ The update to <code>{new}</code> failed and the automatic rollback "
                f"failed too.\nReason: {reason}\nCheck the server.{now}")
    if result == "pending":
        return f"ℹ️ Switched to <code>{new}</code>, but run.py did not confirm it.{now}"
    return ""


async def report_update_result(client, wait_seconds: float = 60, poll: float = 2) -> None:
    """Tell the admins how the last update/rollback ended (once)."""
    path = state_path()
    state = launcher.read_state(path)
    if not state or state.get("reported_at"):
        return
    waited = 0.0
    while state.get("result") == "pending" and is_supervised() and waited < wait_seconds:
        await asyncio.sleep(poll)
        waited += poll
        state = launcher.read_state(path) or state
    text = format_result(state, await commit_info(ROOT))
    if not text:
        return
    for admin in ADMIN_ID:
        if not admin:
            continue
        try:
            await client.send_message(admin, text, parse_mode=ParseMode.HTML)
        except Exception as error:
            logger.warning("Could not send the update report to an admin: %s", type(error).__name__)
    state["reported_at"] = launcher.utc_now()
    launcher.write_state(path, state)


# ── handlers ────────────────────────────────────────────────────────────────

NOT_SUPERVISED = "⛔ /update needs the launcher. Start the bot with <code>python run.py</code>."


def _buttons(action: str, target: str, label: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(label, callback_data=f"{CALLBACK_PREFIX}{action}:{target}"),
        InlineKeyboardButton("✖ Cancel", callback_data=f"{CALLBACK_PREFIX}no"),
    ]])


async def _edit(message, text: str, markup=None) -> None:
    try:
        await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except Exception as error:
        logger.warning("Update message edit failed: %s", type(error).__name__)


@Client.on_message(filters.command("update") & filters.private & filters.user(ADMIN_ID))
async def update_command(client: Client, message):
    args = [a.lower() for a in (message.command or [])[1:]]
    if not is_supervised():
        await message.reply_text(NOT_SUPERVISED, parse_mode=ParseMode.HTML)
        return
    if _lock.locked() or _exit_code:
        await message.reply_text("⏳ An update is already running.")
        return
    status = await message.reply_text("🔎 Checking…")
    if args[:1] == ["rollback"]:
        dirty = await dirty_files(ROOT)
        target = await rollback_target(ROOT, launcher.read_state(state_path()))
        current = await commit_info(ROOT)
        if dirty:
            await _edit(status, "⛔ The working tree has local changes; refusing to roll back.")
        elif not target:
            await _edit(status, "⛔ No previous commit to roll back to.")
        else:
            info = await commit_info(ROOT, target)
            text = (f"<b>↩️ Roll back</b>\nCurrent: {format_commit(current)}\n"
                    f"Back to: {format_commit(info)}")
            await _edit(status, text, _buttons("rb", target, "↩️ Roll back"))
        return
    check = await check_updates(ROOT)
    text = format_check(check, active_bulk_indexes())
    if check.refusal:
        await _edit(status, text)
        return
    await _edit(status, text, _buttons("go", check.target, "✅ Update"))


@Client.on_callback_query(filters.regex(r"^upd:") & filters.user(ADMIN_ID))
async def update_callback(client: Client, callback):
    # "upd:" is not in readiness.SELF_ANSWERING_CALLBACKS, so the readiness
    # gate has already answered this callback; answer_callback_safely sees
    # that and makes no second request.  All feedback goes through edits.
    await answer_callback_safely(callback)
    data = str(callback.data or "")
    message = callback.message
    if data == f"{CALLBACK_PREFIX}no":
        await _edit(message, "✖ Update cancelled.")
        return
    match = _CALLBACK_RE.match(data)
    if not match:
        return
    if not is_supervised():
        await _edit(message, NOT_SUPERVISED)
        return
    if _lock.locked() or _exit_code:
        await _edit(message, "⏳ An update is already running.")
        return
    mode = "update" if match.group(1) == "go" else "rollback"
    target = match.group(2)
    async with _lock:
        await _edit(message, "⏳ Working… (git, requirements, self-check)")
        ok, detail, state = await switch_to(target, mode=mode)
        if not ok:
            await _edit(message, f"❌ {_esc(detail)}")
            return
        try:
            launcher.write_state(state_path(), state)
        except OSError as error:
            # Without the state run.py would neither watch nor roll back.
            restored = await restore_previous(ROOT, state["previous_commit"], state["requirements_changed"])
            logger.error("Could not write the update state (%s); %s", type(error).__name__, restored)
            await _edit(message, f"❌ Could not record the update state ({_esc(type(error).__name__)}).\n"
                                 f"{_esc(restored)}")
            return
        verb = "Updated" if mode == "update" else "Rolled back"
        await _edit(message, f"✅ {verb} to <code>{target[:7]}</code>; {_esc(detail)}.\n🔁 Restarting…")
        logger.info("%s to %s; restarting via run.py", verb, target[:12])
        request_restart()
