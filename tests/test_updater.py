"""/update plugin and run.py supervisor: git flow on temp repos, rollback rules."""

import ast
import asyncio
import os
import signal
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.enums import ChatType

import run as launcher
from plugins import updater


# ── fixtures ────────────────────────────────────────────────────────────────

def sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, name, text, message, push=True):
    (repo / name).write_text(text, encoding="utf-8")
    sh(repo, "add", name)
    sh(repo, "commit", "-q", "-m", message)
    if push:
        sh(repo, "push", "-q", "origin", "HEAD:main")
    return sh(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """A bare "remote", a seed clone that publishes commits, and the bot's clone."""
    empty = tmp_path / "gitconfig"
    empty.write_text("", encoding="utf-8")
    for key, value in {
        "GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("UPDATE_TOKEN", "UPDATE_REPO", "UPDATE_RUN_TESTS"):
        monkeypatch.delenv(key, raising=False)
    remote = tmp_path / "remote.git"
    sh(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    seed = tmp_path / "seed"
    sh(tmp_path, "clone", "-q", str(remote), str(seed))
    sh(seed, "checkout", "-q", "-b", "main")
    base = commit(seed, "app.py", "x = 1\n", "base")
    commit(seed, "requirements.txt", "a==1\n", "reqs")
    local = tmp_path / "local"
    sh(tmp_path, "clone", "-q", str(remote), str(local))
    return SimpleNamespace(remote=remote, seed=seed, local=local, base=base)


async def check(local):
    return await updater.check_updates(local, remote="origin", branch="main", repo_url="")


async def passing_checker(root, python):
    return True, "self-check passed"


# ── parsing ─────────────────────────────────────────────────────────────────

def test_parse_commit_line_and_ahead_behind():
    info = updater.parse_commit_line("a" * 40 + "\x1fabc1234\x1f2026-11-29 10:11:12 +0400\x1fFix: x | y")
    assert info == {"hash": "a" * 40, "short": "abc1234", "date": "2026-11-29 10:11", "subject": "Fix: x | y"}
    assert updater.parse_commit_line("")["short"] == ""
    assert updater.parse_ahead_behind("2\t5") == (2, 5)
    assert updater.parse_ahead_behind("0 0\n") == (0, 0)


def test_requirements_change_detection():
    assert launcher.requirements_changed(["requirements.txt"])
    assert launcher.requirements_changed(["requirements-dev.lock", "bot.py"])
    assert launcher.requirements_changed(["sub/requirements.lock"])
    assert not launcher.requirements_changed(["bot.py", "docs/requirements.md", "pyproject.toml"])


def test_token_never_in_argv_or_output(monkeypatch):
    monkeypatch.setenv("UPDATE_TOKEN", "ghp_secretvalue")
    env = updater._token_env()
    assert "ghp_secretvalue" not in " ".join(env.values())
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert updater._redact("fatal: ghp_secretvalue denied") == "fatal: *** denied"


def test_format_check_escapes_and_lists():
    c = updater.UpdateCheck(current={"short": "abc", "date": "d", "subject": "<b>x</b>"},
                            remote="origin", branch="main", target="f" * 40, behind=20,
                            commits=[("abc1234", "a & b")] * 15, changed_files=["x"] * 3,
                            requirements_changed=True)
    text = updater.format_check(c, active_indexes=1)
    assert "&lt;b&gt;x&lt;/b&gt;" in text and "a &amp; b" in text
    assert "… and 5 more" in text and "Requirements changed" in text and "bulk index" in text


# ── check / refusals on real git repos ──────────────────────────────────────

async def test_check_lists_new_commits_and_requirement_change(repos):
    assert (await check(repos.local)).refusal == "Already up to date."
    commit(repos.seed, "requirements.txt", "a==2\n", "bump a")
    target = commit(repos.seed, "app.py", "x = 2\n", "feature <two>")
    c = await check(repos.local)
    assert c.refusal == ""
    assert c.target == target and c.behind == 2 and c.ahead == 0
    assert [s for _, s in c.commits] == ["feature <two>", "bump a"]
    assert sorted(c.changed_files) == ["app.py", "requirements.txt"]
    assert c.requirements_changed
    assert c.current["subject"] == "reqs"


async def test_check_refuses_dirty_tree(repos):
    commit(repos.seed, "app.py", "x = 2\n", "new")
    (repos.local / "app.py").write_text("local edit\n", encoding="utf-8")
    c = await check(repos.local)
    assert "local changes" in c.refusal and "app.py" in c.refusal


async def test_check_refuses_diverged_branch(repos):
    commit(repos.seed, "app.py", "x = 2\n", "remote side")
    commit(repos.local, "other.py", "y = 1\n", "local side", push=False)
    c = await check(repos.local)
    assert c.ahead == 1 and c.behind == 1
    assert "diverged" in c.refusal


async def test_check_reports_fetch_failure(repos):
    c = await updater.check_updates(repos.local, remote="origin", branch="nope", repo_url="")
    assert "fetch" in c.refusal


async def test_repo_url_with_credentials_is_refused(repos):
    c = await updater.check_updates(repos.local, remote="origin", branch="main",
                                    repo_url="https://user:pw@example.invalid/x.git")
    assert "credentials" in c.refusal


# ── apply ───────────────────────────────────────────────────────────────────

async def test_update_flow_fast_forwards_and_returns_pending_state(repos, monkeypatch):
    before = sh(repos.local, "rev-parse", "HEAD")
    target = commit(repos.seed, "app.py", "x = 3\n", "three")
    pip = AsyncMock(return_value=(0, ""))
    monkeypatch.setattr(updater, "_pip_install", pip)
    await check(repos.local)
    ok, detail, state = await updater.switch_to(target, mode="update", root=repos.local,
                                                checker=passing_checker)
    assert ok, detail
    assert sh(repos.local, "rev-parse", "HEAD") == target
    assert state["previous_commit"] == before and state["new_commit"] == target
    assert state["result"] == "pending" and state["kind"] == "update"
    assert state["requirements_changed"] is False
    pip.assert_not_awaited()


async def test_requirement_change_triggers_pip(repos, monkeypatch):
    target = commit(repos.seed, "requirements.txt", "a==3\n", "bump")
    pip = AsyncMock(return_value=(0, ""))
    monkeypatch.setattr(updater, "_pip_install", pip)
    await check(repos.local)
    ok, _, state = await updater.switch_to(target, mode="update", root=repos.local, checker=passing_checker)
    assert ok and state["requirements_changed"] is True
    pip.assert_awaited_once()


async def test_self_check_failure_resets_and_does_not_restart(repos, monkeypatch):
    before = sh(repos.local, "rev-parse", "HEAD")
    target = commit(repos.seed, "app.py", "x = 4\n", "four")
    await check(repos.local)

    async def failing(root, python):
        return False, "import smoke failed"

    ok, detail, state = await updater.switch_to(target, mode="update", root=repos.local, checker=failing)
    assert not ok and state is None
    assert "Self-check failed" in detail and "Restored" in detail
    assert sh(repos.local, "rev-parse", "HEAD") == before


async def test_real_self_check_catches_syntax_error(repos):
    commit(repos.local, "broken.py", "def broken(:\n", "broken", push=False)
    ok, detail = await updater.self_check(repos.local, run_tests=False, smoke_code="pass")
    assert not ok and "compile failed" in detail
    ok, detail = await updater.self_check(repos.local, run_tests=False, smoke_code="import sys; sys.exit(3)")
    assert not ok


async def test_switch_refuses_dirty_and_non_fast_forward(repos):
    target = commit(repos.seed, "app.py", "x = 5\n", "five")
    await check(repos.local)
    (repos.local / "app.py").write_text("edit\n", encoding="utf-8")
    ok, detail, _ = await updater.switch_to(target, mode="update", root=repos.local, checker=passing_checker)
    assert not ok and "local changes" in detail
    sh(repos.local, "checkout", "--", "app.py")
    commit(repos.local, "other.py", "z = 1\n", "local only", push=False)
    ok, detail, _ = await updater.switch_to(target, mode="update", root=repos.local, checker=passing_checker)
    assert not ok and "fast-forward" in detail


async def test_rollback_target_and_switch(repos):
    before = sh(repos.local, "rev-parse", "HEAD")
    target = commit(repos.seed, "app.py", "x = 6\n", "six")
    await check(repos.local)
    ok, _, state = await updater.switch_to(target, mode="update", root=repos.local, checker=passing_checker)
    assert ok
    assert await updater.rollback_target(repos.local, state) == before
    assert await updater.rollback_target(repos.local, None) == before  # HEAD@{1}
    ok, _, rb_state = await updater.switch_to(before, mode="rollback", root=repos.local,
                                              checker=passing_checker)
    assert ok and rb_state["kind"] == "rollback"
    assert sh(repos.local, "rev-parse", "HEAD") == before


# ── restart / report ────────────────────────────────────────────────────────

async def test_request_restart_sets_code_and_raises_sigterm(monkeypatch):
    raised, timers = [], []

    class FakeTimer:
        def __init__(self, interval, function):
            timers.append((interval, function))

        def start(self):
            pass

    monkeypatch.setattr(updater.signal, "raise_signal", raised.append)
    monkeypatch.setattr(updater, "_watchdog_timer", FakeTimer)
    monkeypatch.setattr(updater, "_exit_code", 0)
    assert updater.requested_exit_code() == 0
    updater.request_restart(delay=0)
    await asyncio.sleep(0.05)
    assert raised == [signal.SIGTERM]
    assert updater.requested_exit_code() == launcher.RESTART_CODE == 75
    # watchdog: forced exit with the restart code if the graceful stop hangs
    assert timers == [(90, updater._force_restart_exit)]
    exits = []
    monkeypatch.setattr(updater.os, "_exit", exits.append)
    updater._force_restart_exit()
    assert exits == [75]


def test_format_result_messages():
    base = {"previous_commit": "a" * 40, "new_commit": "b" * 40}
    assert "Updated" in updater.format_result({**base, "result": "ok", "kind": "update"})
    assert "Rolled back" in updater.format_result({**base, "result": "ok", "kind": "rollback"})
    text = updater.format_result({**base, "result": "rolled_back", "reason": "not <ready>"})
    assert "rolled back to <code>aaaaaaa</code>" in text and "not &lt;ready&gt;" in text
    assert "failed too" in updater.format_result({**base, "result": "rollback_failed"})


async def test_report_update_result_sends_once(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_WORKDIR", str(tmp_path))
    monkeypatch.setattr(updater, "ADMIN_ID", [111, 222])
    path = updater.state_path()
    launcher.write_state(path, {"previous_commit": "a" * 40, "new_commit": "b" * 40,
                                "result": "rolled_back", "reason": "boom", "kind": "update"})
    client = SimpleNamespace(send_message=AsyncMock())
    await updater.report_update_result(client)
    assert client.send_message.await_count == 2
    assert launcher.read_state(path)["reported_at"]
    await updater.report_update_result(client)
    assert client.send_message.await_count == 2


# ── handlers: admin-only filter, callback answered once ─────────────────────

def _message(user_id, text="/update"):
    return SimpleNamespace(text=text, caption=None, from_user=SimpleNamespace(id=user_id, username=None),
                           chat=SimpleNamespace(type=ChatType.PRIVATE, id=user_id), command=None,
                           sender_chat=None, outgoing=False)


async def test_update_handlers_are_admin_only():
    from pyrogram.types import CallbackQuery, Chat, Message, User

    admin = updater.ADMIN_ID[0]
    client = SimpleNamespace(me=SimpleNamespace(username="bot", id=1))

    def message(user_id):
        return Message(id=1, chat=Chat(id=user_id, type=ChatType.PRIVATE), from_user=User(id=user_id),
                       text="/update rollback")

    def callback(user_id):
        return CallbackQuery(id="1", from_user=User(id=user_id), chat_instance="c", data="upd:no")

    msg_filter = updater.update_command.handlers[0][0].filters
    assert await msg_filter(client, message(admin))
    assert not await msg_filter(client, message(admin + 987654))
    cb_filter = updater.update_callback.handlers[0][0].filters
    assert await cb_filter(client, callback(admin))
    assert not await cb_filter(client, callback(admin + 987654))


def test_update_callback_data_fits_telegram_limit():
    markup = updater._buttons("go", "f" * 40, "✅ Update")
    for button in markup.inline_keyboard[0]:
        assert len(button.callback_data.encode()) <= 64
        assert not button.callback_data.startswith(
            __import__("plugins.readiness", fromlist=["x"]).SELF_ANSWERING_CALLBACKS)


async def test_callback_is_answered_exactly_once(monkeypatch):
    from plugins import readiness

    readiness.mark_ready()
    try:
        message = SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=1, type=ChatType.PRIVATE))
        callback = SimpleNamespace(id="cb-upd-1", data="upd:no", message=message, answer=AsyncMock(),
                                   from_user=SimpleNamespace(id=1), stop_propagation=lambda: None)
        await readiness.readiness_callback_gate(None, callback)
        await updater.update_callback(None, callback)
        assert callback.answer.await_count == 1
        message.edit_text.assert_awaited_once()
        assert "cancelled" in message.edit_text.await_args.args[0]
    finally:
        readiness.mark_not_ready()


async def test_update_refused_without_launcher(monkeypatch):
    monkeypatch.delenv(launcher.SUPERVISOR_ENV, raising=False)
    message = _message(1)
    message.command = ["update"]
    message.reply_text = AsyncMock()
    await updater.update_command(None, message)
    assert "run.py" in message.reply_text.await_args.args[0]


# ── run.py decisions and wiring ─────────────────────────────────────────────

@pytest.mark.parametrize("kw, expected", [
    (dict(ready=True, exited=False, crashes=0, elapsed=5), "confirm"),
    (dict(ready=False, exited=False, crashes=0, elapsed=5), "wait"),
    (dict(ready=False, exited=False, crashes=1, elapsed=301), "rollback"),
    (dict(ready=False, exited=True, crashes=0, elapsed=5), "retry"),
    (dict(ready=False, exited=True, crashes=1, elapsed=5), "rollback"),
])
def test_watch_decision(kw, expected):
    assert launcher.watch_decision(timeout=300, **kw) == expected


def test_backoff_is_capped():
    assert [launcher.backoff_delay(n, 60) for n in range(0, 9)] == [0, 1, 2, 4, 8, 16, 32, 60, 60]


def test_perform_rollback_resets_and_reinstalls_when_requirements_differ(repos):
    before = sh(repos.local, "rev-parse", "HEAD")
    new = commit(repos.local, "requirements.txt", "a==9\n", "bump", push=False)
    calls = []

    def runner(args, cwd, timeout):
        if "pip" in args:
            calls.append(args)
            return 0, ""
        return launcher.run_cmd(args, cwd=cwd, timeout=timeout)

    state = launcher.perform_rollback({"previous_commit": before, "new_commit": new, "result": "pending"},
                                      "not ready", root=repos.local, runner=runner, python="py")
    assert state["result"] == "rolled_back" and state["reason"] == "not ready"
    assert sh(repos.local, "rev-parse", "HEAD") == before
    assert len(calls) == 1 and calls[0][:4] == ["py", "-m", "pip", "install"]


def test_perform_rollback_without_valid_commit():
    state = launcher.perform_rollback({"previous_commit": "--force"}, "x", runner=None)
    assert state["result"] == "rollback_failed"


class FakeProc:
    pid = 1

    def __init__(self, code=None):
        self.returncode = code

    def poll(self):
        return self.returncode

    def terminate(self):
        if self.returncode is None:
            self.returncode = -15

    kill = terminate

    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def supervisor(tmp_path, monkeypatch):
    started = []

    def fake_start(child):
        child.proc = FakeProc()
        child.started_mono = launcher.time.monotonic()
        child.started_wall = launcher.time.time()
        started.append(child.name)

    monkeypatch.setattr(launcher.Child, "start", fake_start)
    # Never signal real process groups from a FakeProc.
    # FakeProc.pid is 1: on POSIX, killpg(1, SIGKILL) kills every process the user owns.
    monkeypatch.setattr(launcher.os, "killpg", lambda *args: None, raising=False)
    monkeypatch.setattr(launcher.Child, "request_stop", lambda child: child.proc.terminate() or True)
    monkeypatch.setattr(launcher.Child, "kill_tree", lambda child: child.proc.kill())
    monkeypatch.setattr(launcher.Supervisor, "current_head", lambda self: "b" * 40)
    sup = launcher.Supervisor(env={"SESSION_WORKDIR": str(tmp_path), "WEBAPP_ENABLED": "true",
                                   "WEBAPP_TUNNEL": "quick"})
    sup.started = started
    return sup


def test_supervisor_children_from_env(supervisor):
    assert [c.name for c in supervisor.children] == ["bot", "webapp", "tunnel"]
    assert [c.name for c in launcher.Supervisor(env={"SESSION_WORKDIR": str(supervisor.runtime)}).children] == ["bot"]


def test_restart_code_restarts_everything_and_watches_update(supervisor):
    supervisor.start_all()
    assert not supervisor.watching
    launcher.write_state(supervisor.state_path, {"previous_commit": "a" * 40, "new_commit": "b" * 40,
                                                 "result": "pending"})
    supervisor.bot.proc.returncode = launcher.RESTART_CODE
    supervisor.tick()
    assert supervisor.started == ["bot", "webapp", "tunnel"] * 2
    assert supervisor.watching


def test_two_crashes_before_ready_roll_back(supervisor, monkeypatch):
    launcher.write_state(supervisor.state_path, {"previous_commit": "a" * 40, "new_commit": "b" * 40,
                                                 "result": "pending"})
    rollbacks = []

    def fake_rollback(state, reason, **_):
        rollbacks.append(reason)
        return dict(state, result="rolled_back", reason=reason)

    monkeypatch.setattr(launcher, "perform_rollback", fake_rollback)
    supervisor.start_all()
    assert supervisor.watching
    supervisor.bot.proc.returncode = 1
    supervisor.tick()  # first crash: retry
    assert not rollbacks and supervisor.crashes == 1
    supervisor.bot.next_start = 0
    supervisor.tick()  # restarted
    supervisor.bot.proc.returncode = 1
    supervisor.tick()  # second crash: rollback
    assert len(rollbacks) == 1 and "2 times" in rollbacks[0]
    assert launcher.read_state(supervisor.state_path)["result"] == "rolled_back"
    assert not supervisor.watching


def test_ready_bot_confirms_update(supervisor):
    launcher.write_state(supervisor.state_path, {"previous_commit": "a" * 40, "new_commit": "b" * 40,
                                                 "result": "pending"})
    supervisor.start_all()
    supervisor.ready_path.write_text("1", encoding="ascii")
    supervisor.tick()
    assert launcher.read_state(supervisor.state_path)["result"] == "ok"
    assert not supervisor.watching


def test_ready_timeout_rolls_back(supervisor, monkeypatch):
    launcher.write_state(supervisor.state_path, {"previous_commit": "a" * 40, "new_commit": "b" * 40,
                                                 "result": "pending"})
    monkeypatch.setattr(launcher, "perform_rollback",
                        lambda state, reason, **_: dict(state, result="rolled_back", reason=reason))
    supervisor.start_all()
    supervisor.bot.started_mono -= 1000
    supervisor.tick()
    state = launcher.read_state(supervisor.state_path)
    assert state["result"] == "rolled_back" and "not ready within" in state["reason"]


# ── gate review fixes ───────────────────────────────────────────────────────

PENDING = {"previous_commit": "a" * 40, "new_commit": "b" * 40, "result": "pending"}


def test_write_state_retries_while_the_file_is_locked(tmp_path, monkeypatch):
    real, fails = launcher.os.replace, [2]

    def flaky(src, dst):
        if fails[0]:
            fails[0] -= 1
            raise PermissionError("in use by another process")
        real(src, dst)

    monkeypatch.setattr(launcher.os, "replace", flaky)
    launcher.write_state(tmp_path / "s.json", {"result": "ok"}, delay=0)
    assert launcher.read_state(tmp_path / "s.json") == {"result": "ok"} and fails == [0]


def test_run_survives_a_failing_step_and_always_stops_children(supervisor, monkeypatch):
    monkeypatch.setattr(supervisor, "install_signals", lambda: None)
    calls = []

    def tick():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        supervisor.stop_signal = signal.SIGINT

    monkeypatch.setattr(supervisor, "tick", tick)
    assert supervisor.run() == 0
    assert len(calls) == 2 and not any(c.alive() for c in supervisor.children)


def test_stop_all_asks_everyone_then_waits_the_stop_timeout(supervisor, monkeypatch):
    supervisor.start_all()
    supervisor.stop_timeout = 7
    events = []
    monkeypatch.setattr(launcher.Child, "request_stop", lambda c: events.append(("ask", c.name)) or True)
    monkeypatch.setattr(launcher.Child, "wait_or_kill", lambda c, t: events.append(("wait", c.name, round(t))))
    supervisor.stop_all()
    assert [e[0] for e in events] == ["ask"] * 3 + ["wait"] * 3
    assert events[3] == ("wait", "tunnel", 7)


def test_stale_pending_state_is_ignored_and_never_rolled_back(supervisor, monkeypatch):
    monkeypatch.setattr(launcher.Supervisor, "current_head", lambda self: "c" * 40)
    rollbacks = []
    monkeypatch.setattr(launcher, "perform_rollback", lambda *a, **k: rollbacks.append(a))
    launcher.write_state(supervisor.state_path, PENDING)
    supervisor.start_all()
    assert not supervisor.watching
    assert launcher.read_state(supervisor.state_path)["result"] == "stale"
    for _ in range(2):
        supervisor.bot.started_mono -= 1000
        supervisor.bot.proc.returncode = 1
        supervisor.tick()
        supervisor.bot.next_start = 0
        supervisor.tick()
    assert not rollbacks


def test_bot_exit_without_restart_code_still_watches_a_pending_update(supervisor):
    supervisor.start_all()
    launcher.write_state(supervisor.state_path, PENDING)
    supervisor.bot.proc.returncode = 0  # the restart code was lost
    supervisor.tick()
    assert supervisor.watching
    assert supervisor.started == ["bot", "webapp", "tunnel"] * 2


def test_load_settings_reads_env_file_without_exporting_it(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("RUN_TEST_ONLY_FLAG=true\nRUN_STOP_TIMEOUT=5\n", encoding="utf-8")
    monkeypatch.delenv("RUN_TEST_ONLY_FLAG", raising=False)
    settings = launcher.load_settings(env_file, {"RUN_STOP_TIMEOUT": "9"})
    assert settings["RUN_TEST_ONLY_FLAG"] == "true" and settings["RUN_STOP_TIMEOUT"] == "9"
    assert "RUN_TEST_ONLY_FLAG" not in os.environ


def test_bot_exits_with_the_requested_code_even_when_run_raises():
    tree = ast.parse((launcher.ROOT / "bot.py").read_text(encoding="utf-8"))
    main = next(n for n in tree.body if isinstance(n, ast.If) and "__main__" in ast.unparse(n.test))
    tries = [n for n in ast.walk(main) if isinstance(n, ast.Try)]
    assert tries, "bot.run() must be wrapped in try/finally"
    body = "\n".join(ast.unparse(s) for s in tries[0].body)
    final = "\n".join(ast.unparse(s) for s in tries[0].finalbody)
    assert "bot.run()" in body and "sys.exit(requested_exit_code())" in final


async def test_failed_pip_reinstall_is_reported_instead_of_restored(repos, monkeypatch):
    target = commit(repos.seed, "requirements.txt", "a==4\n", "bump")
    calls = []

    async def pip(root, python):
        calls.append(1)
        return (0, "") if len(calls) == 1 else (1, "no network")

    async def failing(root, python):
        return False, "import smoke failed"

    monkeypatch.setattr(updater, "_pip_install", pip)
    await check(repos.local)
    ok, detail, state = await updater.switch_to(target, mode="update", root=repos.local, checker=failing)
    assert not ok and state is None and len(calls) == 2
    assert "requirements failed" in detail and "no network" in detail and "check the server" in detail


async def test_no_manual_rollback_to_the_broken_commit_after_an_automatic_one(repos):
    before = sh(repos.local, "rev-parse", "HEAD")
    target = commit(repos.seed, "app.py", "x = 7\n", "seven")
    await check(repos.local)
    ok, _, state = await updater.switch_to(target, mode="update", root=repos.local, checker=passing_checker)
    assert ok
    sh(repos.local, "reset", "-q", "--hard", before)  # what run.py's automatic rollback does
    assert await updater.rollback_target(repos.local, None) == target  # HEAD@{1} is the broken commit
    assert await updater.rollback_target(repos.local, dict(state, result="rolled_back")) == ""


async def test_state_write_failure_restores_and_does_not_restart(monkeypatch):
    monkeypatch.setenv(launcher.SUPERVISOR_ENV, "1")
    monkeypatch.setattr(updater, "_exit_code", 0)
    state = dict(PENDING, requirements_changed=True, kind="update")
    monkeypatch.setattr(updater, "switch_to", AsyncMock(return_value=(True, "self-check passed", state)))

    def locked(*_a, **_k):
        raise PermissionError("locked")

    monkeypatch.setattr(launcher, "write_state", locked)
    restore = AsyncMock(return_value="Restored aaaaaaa; no restart.")
    monkeypatch.setattr(updater, "restore_previous", restore)
    restarts = []
    monkeypatch.setattr(updater, "request_restart", lambda *a, **k: restarts.append(1))
    message = SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=1, type=ChatType.PRIVATE))
    callback = SimpleNamespace(id="cb-upd-w", data="upd:go:" + "b" * 40, message=message,
                               answer=AsyncMock(), from_user=SimpleNamespace(id=1))
    await updater.update_callback(None, callback)
    restore.assert_awaited_once_with(updater.ROOT, "a" * 40, True)
    assert not restarts
    assert "Could not record the update state" in message.edit_text.await_args.args[0]


async def test_git_refuses_a_folder_that_is_not_the_checkout_top(repos):
    sub = repos.local / "sub"
    sub.mkdir()
    code, out = await updater.git(sub, "status")
    assert code == 128 and "refusing" in out
    result = await check(sub)
    assert result.error and "refusing" in result.error
    code, _ = await updater.git(repos.local, "status")
    assert code == 0
