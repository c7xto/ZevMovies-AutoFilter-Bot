"""Duplicate-name identities and the SQLite spool used by duplicate scans."""

import re
import sqlite3
import hashlib
from contextlib import closing
from pyrogram.file_id import DOCUMENT_TYPES, FileId
from plugins.duplicate_safety import stable_duplicate_key
from database.limits import MAX_DUPLICATE_GROUPS, _DUPLICATE_HASH_BYTES


# Precompiled once at import time — find_duplicate_files()._normalize() runs
# once per document across every file in every cluster during a full scan
# (potentially hundreds of thousands of calls), so these are hoisted out of
# the per-call closure instead of being rebuilt from pattern strings each time.
_DUPE_EXT_RE = re.compile(r"\.(mkv|mp4|avi|mov|zip|srt)$", re.IGNORECASE)
_DUPE_JUNK_RE = re.compile(
    r"\b(1080p|720p|480p|360p|4k|2160p|hdrip|hd.rip|webrip|web-dl|webdl|"
    r"bluray|predvd|cam|hdcam|tsrip|dvdrip|x264|x265|hevc|aac|esub|hsub|"
    r"10bit|hq|nf|amzn|dual.audio|multi.audio|malayalam|tamil|telugu|hindi|"
    r"english|kannada|1xbet|tamilblasters|tamilmv|moviezwap)\b",
    re.IGNORECASE,
)
_DUPE_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_DUPE_BRACKET_RE = re.compile(r"[\[\(].*?[\]\)]")
_DUPE_SEP_RE = re.compile(r"[._\-]")
_DUPE_WS_RE = re.compile(r"\s+")
_PROBABLE_DUPE_EXT_RE = re.compile(r"\.(mkv|mp4|avi|mov|m4v|webm|zip|srt)$", re.IGNORECASE)


def normalize_duplicate_name(name: str) -> str:
    """Legacy broad title normalizer retained for search compatibility only."""
    if not name:
        return ""
    normalized = _DUPE_EXT_RE.sub("", name)
    normalized = _DUPE_JUNK_RE.sub("", normalized)
    normalized = _DUPE_YEAR_RE.sub("", normalized)
    normalized = _DUPE_BRACKET_RE.sub("", normalized)
    normalized = _DUPE_SEP_RE.sub(" ", normalized)
    return _DUPE_WS_RE.sub(" ", normalized).strip().casefold()


def probable_duplicate_name(name: str) -> str:
    """Normalize spelling separators without removing release metadata.

    Language, year, quality, codec, season and episode tokens remain part of
    the identity. This is intentionally conservative: related releases are
    useful variants, not duplicates.
    """
    normalized = _PROBABLE_DUPE_EXT_RE.sub("", str(name or ""))
    normalized = _DUPE_SEP_RE.sub(" ", normalized)
    return _DUPE_WS_RE.sub(" ", normalized).strip().casefold()


def telegram_file_identity(file_id: str) -> str:
    """Derive Telegram's stable document identity from a reusable file ID.

    For documents, videos and audio, Telegram's own ``file_unique_id`` is
    based on this media ID. File references and access hashes may change when
    the same media is encountered again, so comparing the complete file_id
    incorrectly treats those exact copies as different files.
    """
    if not file_id:
        return ""
    try:
        decoded = FileId.decode(file_id)
    except Exception:
        # Legacy/imported rows may contain Bot API IDs from older layouts or
        # malformed text. Falling back keeps the scan stable and conservative.
        return ""
    if decoded.file_type not in DOCUMENT_TYPES or decoded.media_id is None:
        return ""
    return f"telegram-document:{int(decoded.media_id)}"


def registry_identity_document(file_id: str, file_unique_id: str = "") -> dict:
    """Build every stable identity protected by the central registry."""
    document = {"file_id": file_id, "location_pending": True}
    if file_unique_id:
        document["file_unique_id"] = file_unique_id
    telegram_identity = telegram_file_identity(file_id)
    if telegram_identity:
        document["telegram_identity"] = telegram_identity
    return document


def _duplicate_fingerprints(document: dict) -> tuple[bytes | None, bytes | None]:
    """Return compact exact/probable identities without retaining user data."""
    file_id = str(document.get("file_id", "") or "")
    unique_id = str(document.get("file_unique_id", "") or "")
    telegram_identity = telegram_file_identity(file_id)
    exact_value = telegram_identity or (
        f"u:{unique_id}" if unique_id else (f"f:{file_id}" if file_id else "")
    )
    if not exact_value:
        return None, None

    exact_key = hashlib.blake2b(
        exact_value.encode("utf-8", "surrogatepass"),
        digest_size=_DUPLICATE_HASH_BYTES,
        person=b"hub-exact-v1",
    ).digest()
    name = probable_duplicate_name(str(document.get("file_name", "")))
    file_size = int(document.get("file_size", 0) or 0)
    if not name or file_size <= 0:
        return exact_key, None
    mime_type = str(document.get("mime_type", "") or "").split(";", 1)[0].casefold()
    probable_value = f"{name}\x1f{file_size}\x1f{mime_type}"
    probable_key = hashlib.blake2b(
        probable_value.encode("utf-8", "surrogatepass"),
        digest_size=_DUPLICATE_HASH_BYTES,
        person=b"hub-prob-v1",
    ).digest()
    return exact_key, probable_key


def _configure_duplicate_spool(connection: sqlite3.Connection):
    """Tune a disposable report database for low disk usage."""
    connection.execute("PRAGMA journal_mode=OFF")
    connection.execute("PRAGMA synchronous=OFF")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.execute("PRAGMA cache_size=-4096")


def _initialize_duplicate_spool(database_path: str, mode: str = "both"):
    if mode not in {"exact", "probable", "both"}:
        raise ValueError(f"Unknown duplicate spool mode: {mode}")
    with closing(sqlite3.connect(database_path, timeout=30)) as connection:
        _configure_duplicate_spool(connection)
        with connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS scan_meta ("
                "key TEXT PRIMARY KEY, value INTEGER NOT NULL) WITHOUT ROWID"
            )
            connection.execute("INSERT OR IGNORE INTO scan_meta (key, value) VALUES ('scanned', 0)")
            if mode in {"exact", "both"}:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS exact_counts ("
                    "key BLOB PRIMARY KEY, copies INTEGER NOT NULL) WITHOUT ROWID"
                )
            if mode in {"probable", "both"}:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS probable_members ("
                    "group_key BLOB NOT NULL, exact_key BLOB NOT NULL, "
                    "PRIMARY KEY (group_key, exact_key)) WITHOUT ROWID"
                )


def _spool_duplicate_batch(
    database_path: str,
    documents: list[dict],
    cluster_index: int = 1,
    mode: str = "both",
):
    """Aggregate one bounded batch using fingerprints, never raw file data."""
    del cluster_index  # Kept in the signature for compatibility with older callers.
    if mode not in {"exact", "probable", "both"}:
        raise ValueError(f"Unknown duplicate spool mode: {mode}")

    exact_counts: dict[bytes, int] = {}
    probable_members: set[tuple[bytes, bytes]] = set()
    for document in documents:
        exact_key, probable_key = _duplicate_fingerprints(document)
        if exact_key is not None and mode in {"exact", "both"}:
            exact_counts[exact_key] = exact_counts.get(exact_key, 0) + 1
        if exact_key is not None and probable_key is not None and mode in {"probable", "both"}:
            probable_members.add((probable_key, exact_key))

    with closing(sqlite3.connect(database_path, timeout=30)) as connection:
        _configure_duplicate_spool(connection)
        with connection:
            if exact_counts:
                connection.executemany(
                    "INSERT INTO exact_counts (key, copies) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET copies = copies + excluded.copies",
                    exact_counts.items(),
                )
            if probable_members:
                connection.executemany(
                    "INSERT OR IGNORE INTO probable_members (group_key, exact_key) VALUES (?, ?)",
                    probable_members,
                )
            connection.execute(
                "UPDATE scan_meta SET value = value + ? WHERE key = 'scanned'",
                (len(documents),),
            )


def _sqlite_table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        is not None
    )


def _initialize_verified_cleanup_spool(database_path: str):
    """Create the compact survivor set used by strict duplicate cleanup."""
    with closing(sqlite3.connect(database_path, timeout=30)) as connection:
        _configure_duplicate_spool(connection)
        with connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS exact_survivors (key BLOB PRIMARY KEY) WITHOUT ROWID"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS pending_registry (file_id TEXT PRIMARY KEY) WITHOUT ROWID"
            )


def _classify_verified_duplicate_batch(database_path: str, documents: list[dict]) -> list[dict]:
    """Return rows whose exact Telegram identity already has a survivor."""
    duplicates = []
    with closing(sqlite3.connect(database_path, timeout=30)) as connection:
        _configure_duplicate_spool(connection)
        with connection:
            for document in documents:
                exact_key, _probable_key = _duplicate_fingerprints(document)
                if exact_key is None:
                    continue
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO exact_survivors (key) VALUES (?)",
                    (exact_key,),
                ).rowcount
                if not inserted:
                    duplicates.append(document)
    return duplicates


def _stage_cleanup_registry_ids(database_path: str, file_ids: list[str]):
    rows = [(file_id,) for file_id in dict.fromkeys(file_ids) if file_id]
    if not rows:
        return
    with closing(sqlite3.connect(database_path, timeout=30)) as connection:
        _configure_duplicate_spool(connection)
        with connection:
            connection.executemany(
                "INSERT OR IGNORE INTO pending_registry (file_id) VALUES (?)",
                rows,
            )


def _read_cleanup_registry_ids(database_path: str, limit: int = 500) -> list[str]:
    with closing(sqlite3.connect(database_path, timeout=30)) as connection:
        _configure_duplicate_spool(connection)
        if not _sqlite_table_exists(connection, "pending_registry"):
            return []
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT file_id FROM pending_registry LIMIT ?", (int(limit),)
            ).fetchall()
        ]


def _clear_cleanup_registry_ids(database_path: str, file_ids: list[str]):
    rows = [(file_id,) for file_id in dict.fromkeys(file_ids) if file_id]
    if not rows:
        return
    with closing(sqlite3.connect(database_path, timeout=30)) as connection:
        _configure_duplicate_spool(connection)
        with connection:
            connection.executemany("DELETE FROM pending_registry WHERE file_id = ?", rows)


def _read_duplicate_report(database_path: str) -> dict:
    """Read a bounded report from compact aggregate tables."""
    results = []
    exact_summary = (0, 0)
    probable_summary = (0, 0)
    with closing(sqlite3.connect(database_path, timeout=30)) as connection:
        _configure_duplicate_spool(connection)
        scanned_row = connection.execute("SELECT value FROM scan_meta WHERE key = 'scanned'").fetchone()
        scanned = int(scanned_row[0]) if scanned_row else 0

        if _sqlite_table_exists(connection, "exact_counts"):
            exact_summary = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(copies - 1), 0) FROM exact_counts WHERE copies > 1"
            ).fetchone()
            exact_groups = connection.execute(
                "SELECT key, copies FROM exact_counts WHERE copies > 1 ORDER BY copies DESC, key LIMIT ?",
                (MAX_DUPLICATE_GROUPS,),
            ).fetchall()
            for identity_bytes, count in exact_groups:
                identity = bytes(identity_bytes).hex()
                results.append(
                    {
                        "key": stable_duplicate_key("exact", identity),
                        "identity": identity,
                        "name": f"Exact file {identity[:8]}",
                        "count": int(count),
                        "ids": [],
                        "type": "exact",
                        "truncated": False,
                    }
                )

        remaining = max(0, MAX_DUPLICATE_GROUPS - len(results))
        if _sqlite_table_exists(connection, "probable_members"):
            probable_summary = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(members - 1), 0) FROM ("
                "SELECT COUNT(*) AS members FROM probable_members "
                "GROUP BY group_key HAVING COUNT(*) > 1)"
            ).fetchone()
            if remaining:
                probable_groups = connection.execute(
                    "SELECT group_key, COUNT(*) AS members FROM probable_members "
                    "GROUP BY group_key HAVING COUNT(*) > 1 "
                    "ORDER BY members DESC, group_key LIMIT ?",
                    (remaining,),
                ).fetchall()
                for identity_bytes, count in probable_groups:
                    identity = bytes(identity_bytes).hex()
                    results.append(
                        {
                            "key": stable_duplicate_key("probable", identity),
                            "identity": identity,
                            "name": f"Possible match {identity[:8]}",
                            "count": int(count),
                            "ids": [],
                            "type": "probable",
                            "truncated": False,
                        }
                    )

    return {
        "summary": {
            "scanned": scanned,
            "exact_groups": int(exact_summary[0]),
            "exact_extras": int(exact_summary[1]),
            "probable_groups": int(probable_summary[0]),
            "probable_matches": int(probable_summary[1]),
            "shown_groups": len(results),
            "report_only": True,
            "storage": "compact_fingerprints",
        },
        "groups": results,
    }


def _read_duplicate_groups(database_path: str) -> list[dict]:
    """Compatibility wrapper for callers that only need the bounded groups."""
    return _read_duplicate_report(database_path)["groups"]
