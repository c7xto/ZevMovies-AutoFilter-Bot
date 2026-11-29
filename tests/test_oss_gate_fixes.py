"""Gate review fixes: process-tree stop, tunnel stop signal, DB prefix guard,
legacy session/lock names."""

import asyncio
import os
import signal
import subprocess
import sys
import time

import pytest

import run as launcher
from database.mongo_config import DatabasePrefixMismatchError, check_db_name_prefix
from plugins.process_lock import AlreadyRunningError, acquire_process_lock, resolve_session_name
from webapp import run_tunnel


# ── process tree ────────────────────────────────────────────────────────────

def _alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


IGNORE_STOP = ("import signal\n"
               "for n in ('SIGBREAK', 'SIGTERM'):\n"
               "    hasattr(signal, n) and signal.signal(getattr(signal, n), signal.SIG_IGN)\n")
PARENT = IGNORE_STOP + (
    "import subprocess, sys, time\n"
    "p = subprocess.Popen([sys.executable, '-c', " + repr(IGNORE_STOP + "import time; time.sleep(120)") + "])\n"
    "print('GRANDCHILD', p.pid, flush=True)\n"
    "time.sleep(120)\n"
)


def test_child_stop_kills_the_whole_process_tree(tmp_path):
    child = launcher.Child("tree", [sys.executable, "-c", PARENT], tmp_path,
                           max_bytes=100_000, backups=1, echo=False)
    child.start()
    grandchild = None
    try:
        deadline = time.monotonic() + 20
        while grandchild is None and time.monotonic() < deadline:
            log = tmp_path / "tree.log"
            if log.exists():
                for line in log.read_text(encoding="utf-8").splitlines():
                    if line.startswith("GRANDCHILD"):
                        grandchild = int(line.split()[1])
            time.sleep(0.2)
        assert grandchild and _alive(grandchild)
        child.stop(1)  # both ignore the graceful request: the tree must be killed
        assert not child.alive()
        deadline = time.monotonic() + 10
        while _alive(grandchild) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not _alive(grandchild), "grandchild survived (orphan)"
    finally:
        if child.alive():
            child.proc.kill()
        if grandchild and _alive(grandchild):
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(grandchild)], capture_output=True)
            else:
                os.kill(grandchild, signal.SIGKILL)


# ── run_tunnel: a stop signal stops cloudflared and clears the URL ──────────

async def test_tunnel_stop_signal_terminates_cloudflared_and_clears_url(monkeypatch):
    fake = ("import time\n"
            "print('INF |  https://abc-def.trycloudflare.com  |', flush=True)\n"
            "time.sleep(120)\n")
    monkeypatch.setattr(run_tunnel, "cloudflared_path", lambda: sys.executable)
    monkeypatch.setattr(run_tunnel, "TUNNEL_ARGS", ("-c", fake))
    saved = []

    async def save(url):
        saved.append(url)
        return True

    task = asyncio.create_task(run_tunnel.run_once(save))
    previous = {name: signal.getsignal(getattr(signal, name))
                for name in ("SIGTERM", "SIGBREAK") if hasattr(signal, name)}
    try:
        installed = run_tunnel.install_stop_handlers(task, asyncio.get_running_loop())
        assert signal.SIGTERM in installed
        for _ in range(200):
            if saved:
                break
            await asyncio.sleep(0.05)
        assert saved == ["https://abc-def.trycloudflare.com"]
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # what run.py's stop delivers
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 20)
    finally:
        for name, handler in previous.items():
            signal.signal(getattr(signal, name), handler)
    assert saved == ["https://abc-def.trycloudflare.com", ""]


# ── DB_NAME_PREFIX guard ────────────────────────────────────────────────────

class _Collection:
    def __init__(self, doc):
        self.doc = doc

    async def find_one(self, *_a, **_k):
        return self.doc


class _Client:
    def __init__(self, configs):
        self.configs = configs  # database name -> has bot_config

    async def list_database_names(self):
        return list(self.configs)

    def __getitem__(self, name):
        return {"bot_config": _Collection({"_id": "bot_config"} if self.configs.get(name) else None)}


async def test_prefix_guard_refuses_a_switch_to_empty_databases():
    client = _Client({"OldName_Operations": True, "OldName_Cluster_1": False, "admin": False})
    with pytest.raises(DatabasePrefixMismatchError) as error:
        await check_db_name_prefix(client, "MovieHub")
    assert "DB_NAME_PREFIX=OldName" in str(error.value)


async def test_prefix_guard_allows_matching_or_fresh_installs():
    await check_db_name_prefix(_Client({"MovieHub_Operations": True, "OldName_Operations": True}), "MovieHub")
    await check_db_name_prefix(_Client({"admin": False}), "MovieHub")
    await check_db_name_prefix(_Client({"OldName_Operations": False}), "MovieHub")


async def test_prefix_guard_is_skipped_when_databases_cannot_be_listed():
    class NoList:
        async def list_database_names(self):
            raise PermissionError("not authorized")

    await check_db_name_prefix(NoList(), "MovieHub")


# ── legacy session and lock names ───────────────────────────────────────────

def test_legacy_session_file_is_reused(tmp_path):
    assert resolve_session_name(tmp_path, "moviehub-all-in-one") == "moviehub-all-in-one"
    (tmp_path / "OldBot-all-in-one.session").write_bytes(b"x")
    assert resolve_session_name(tmp_path, "moviehub-all-in-one") == "OldBot-all-in-one"
    (tmp_path / "moviehub-all-in-one.session").write_bytes(b"x")
    assert resolve_session_name(tmp_path, "moviehub-all-in-one") == "moviehub-all-in-one"


def test_lock_detects_an_instance_holding_a_legacy_lock_name(tmp_path):
    legacy = acquire_process_lock(tmp_path, name="oldbot.lock")
    try:
        with pytest.raises(AlreadyRunningError):
            acquire_process_lock(tmp_path)
    finally:
        legacy.close()
    lock = acquire_process_lock(tmp_path)  # the stale legacy file alone does not block
    lock.close()
