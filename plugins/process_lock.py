"""Secure cross-platform single-process lock stored in private runtime state."""

import logging
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)


class ProcessLockError(RuntimeError):
    pass


class AlreadyRunningError(ProcessLockError):
    pass


def _validate_owned_regular_file(path: Path, file_stat=None):
    path_stat = path.lstat()
    if stat.S_ISLNK(path_stat.st_mode) or not stat.S_ISREG(path_stat.st_mode):
        raise ProcessLockError("process lock path is not a regular file")
    if os.name != "nt" and path_stat.st_uid != os.geteuid():
        raise ProcessLockError("process lock is not owned by the bot user")
    if file_stat is not None and (
        path_stat.st_dev != file_stat.st_dev or path_stat.st_ino != file_stat.st_ino
    ):
        raise ProcessLockError("process lock changed while it was being opened")


def prepare_private_runtime_dir(runtime_dir) -> Path:
    path = Path(runtime_dir).expanduser().absolute()
    if path.exists() and path.is_symlink():
        raise ProcessLockError("runtime directory must not be a symbolic link")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory_stat = path.stat()
    if not stat.S_ISDIR(directory_stat.st_mode):
        raise ProcessLockError("runtime path is not a directory")
    if os.name != "nt":
        if directory_stat.st_uid != os.geteuid():
            raise ProcessLockError("runtime directory is not owned by the bot user")
        path.chmod(0o700)
        if stat.S_IMODE(path.stat().st_mode) != 0o700:
            raise ProcessLockError("runtime directory permissions are not 0700")
    return path.resolve()


def resolve_session_name(runtime_dir, name: str) -> str:
    """``name``, unless only a session file from before the rename exists:
    then reuse that ``*-all-in-one.session`` instead of a fresh login."""
    directory = Path(runtime_dir)
    if (directory / f"{name}.session").exists():
        return name
    legacy = sorted((p for p in directory.glob("*-all-in-one.session") if p.is_file()),
                    key=lambda p: p.stat().st_mtime, reverse=True)
    if legacy:
        logger.info("Using the existing session file %s (name from before the rename)", legacy[0].name)
        return legacy[0].stem
    return name


def bot_id_from_token(token) -> str:
    """The numeric bot id (the part before ':') of a bot token. The secret
    part is never returned, logged or stored."""
    head = str(token or "").split(":", 1)[0].strip()
    if not head.isdigit():
        raise ValueError("bot token does not look like <bot id>:<secret>")
    return head


def _session_user_id(path: Path):
    """The account id stored in a Pyrogram session file (read-only; only the
    ``user_id`` column is read), or None when it cannot be read."""
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as connection:
            row = connection.execute("SELECT user_id FROM sessions LIMIT 1").fetchone()
    except (sqlite3.Error, OSError, ValueError):
        return None
    return str(row[0]) if row and row[0] is not None else None


def resolve_bot_session_name(runtime_dir, bot_token, prefix: str = "moviehub") -> str:
    """Session name tied to the bot behind ``bot_token``: ``<prefix>-<bot id>``.

    A legacy ``*-all-in-one.session`` is reused only when the bot id stored
    inside it equals this token's bot id, so switching BOT_TOKEN to another
    bot never reuses the previous bot's authorisation (the new bot simply
    gets a fresh login under its own name)."""
    bot_id = bot_id_from_token(bot_token)
    name = f"{prefix}-{bot_id}"
    directory = Path(runtime_dir)
    if (directory / f"{name}.session").exists():
        return name
    legacy = sorted((p for p in directory.glob("*-all-in-one.session") if p.is_file()),
                    key=lambda p: p.stat().st_mtime, reverse=True)
    for path in legacy:
        if _session_user_id(path) == bot_id:
            logger.info("Using the existing session file %s (same bot id)", path.name)
            return path.stem
    return name


def _lock_byte(handle, unlock=False):
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


def _held_elsewhere(path: Path) -> bool:
    """True when another handle holds the lock in ``path`` (a lock file left
    under an older name by a still-running instance)."""
    try:
        _validate_owned_regular_file(path)
        with open(path, "r+", encoding="ascii") as handle:
            try:
                _lock_byte(handle)
            except OSError:
                return True
            _lock_byte(handle, unlock=True)
    except (OSError, ProcessLockError):
        return False
    return False


def acquire_process_lock(runtime_dir, name="moviehub.lock"):
    directory = prepare_private_runtime_dir(runtime_dir)
    lock_file = _acquire(directory, name)
    # An instance started before the lock was renamed holds another *.lock.
    for other in directory.glob("*.lock"):
        if other.name != name and _held_elsewhere(other):
            lock_file.close()
            raise AlreadyRunningError(f"Another bot instance is already running (lock {other.name})")
    return lock_file


def _acquire(runtime_dir, name):
    directory = prepare_private_runtime_dir(runtime_dir)
    lock_path = directory / name
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    if not lock_path.exists():
        try:
            descriptor = os.open(lock_path, flags | os.O_EXCL, 0o600)
        except FileExistsError:
            _validate_owned_regular_file(lock_path)
            descriptor = os.open(lock_path, flags, 0o600)
    else:
        _validate_owned_regular_file(lock_path)
        descriptor = os.open(lock_path, flags, 0o600)

    lock_file = None
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise ProcessLockError("opened process lock is not a regular file")
        _validate_owned_regular_file(lock_path, file_stat)
        if os.name != "nt":
            os.fchmod(descriptor, 0o600)
        lock_file = os.fdopen(descriptor, "r+", encoding="ascii", closefd=True)
        descriptor = None
        if file_stat.st_size == 0:
            try:
                lock_file.write("0")
                lock_file.flush()
            except PermissionError as exc:
                raise AlreadyRunningError(
                    "Another bot instance is already running"
                ) from exc
        lock_file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock_file.close()
            lock_file = None
            raise AlreadyRunningError(
                "Another bot instance is already running"
            ) from exc
        return lock_file
    except Exception:
        if lock_file is not None:
            lock_file.close()
        if descriptor is not None:
            os.close(descriptor)
        raise
