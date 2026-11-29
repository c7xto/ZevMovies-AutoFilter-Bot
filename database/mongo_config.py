"""Mongo connection limits, URI/TLS checks and storage-capacity errors."""

import os
import logging
import ipaddress
from pathlib import Path
from urllib.parse import parse_qsl, unquote
import certifi

logger = logging.getLogger("database.db")


MOVIE_MONGO_SELECTION_TIMEOUT_MS = max(
    2000, min(15000, int(os.getenv("MOVIE_MONGO_SELECTION_TIMEOUT_MS", "5000")))
)
MOVIE_MONGO_SOCKET_TIMEOUT_MS = max(
    5000, min(30000, int(os.getenv("MOVIE_MONGO_SOCKET_TIMEOUT_MS", "15000")))
)
MONGO_WAIT_QUEUE_TIMEOUT_MS = 5000
MONGO_MAX_CONNECTING = 10
SHARD_OPERATION_TIMEOUT_SECONDS = max(
    2.0, min(15.0, float(os.getenv("SHARD_OPERATION_TIMEOUT_SECONDS", "6")))
)


def db_name_prefix() -> str:
    """Prefix of the Mongo database names (``<prefix>_Cluster_N``, ``<prefix>_Operations``)."""
    return os.getenv("DB_NAME_PREFIX", "").strip() or "MovieHub"


class DatabasePrefixMismatchError(RuntimeError):
    """DB_NAME_PREFIX points at empty databases while another prefix has data."""


async def _has_bot_config(database) -> bool:
    return await database["bot_config"].find_one({"_id": "bot_config"}, {"_id": 1}) is not None


async def check_db_name_prefix(client, prefix: str | None = None) -> None:
    """Startup guard: refuse to run when ``<prefix>_Operations`` has no
    bot_config but another ``*_Operations`` database on the same cluster has
    one (an install created under another prefix would otherwise start on
    empty databases).  Skipped when the databases cannot be listed."""
    prefix = prefix or db_name_prefix()
    own = f"{prefix}_Operations"
    try:
        names = await client.list_database_names()
        if own in names and await _has_bot_config(client[own]):
            return
        found = [name for name in names
                 if name.endswith("_Operations") and name != own and await _has_bot_config(client[name])]
    except Exception as error:
        logger.warning("DB_NAME_PREFIX check skipped (%s)", type(error).__name__)
        return
    if found:
        suggestion = found[0][: -len("_Operations")]
        raise DatabasePrefixMismatchError(
            f"DB_NAME_PREFIX is {prefix!r}, but {own} has no bot_config while {', '.join(found)} "
            f"on the same cluster has one. Set DB_NAME_PREFIX={suggestion} in .env to keep using "
            "the existing data (or remove that database to start fresh)."
        )


class InsecureMongoURIError(ValueError):
    """Raised when a non-loopback MongoDB endpoint does not enforce TLS."""


def _mongo_uri_hosts(uri: str) -> list[str]:
    lower_uri = uri.casefold()
    if lower_uri.startswith("mongodb+srv://"):
        remainder = uri[len("mongodb+srv://") :]
    elif lower_uri.startswith("mongodb://"):
        remainder = uri[len("mongodb://") :]
    else:
        raise ValueError("MongoDB URI must use mongodb:// or mongodb+srv://")
    authority = remainder.split("/", 1)[0].split("?", 1)[0]
    hosts = authority.rsplit("@", 1)[-1]
    parsed_hosts = []
    for entry in hosts.split(","):
        entry = unquote(entry.strip())
        if entry.startswith("[") and "]" in entry:
            host = entry[1 : entry.index("]")]
        elif entry.count(":") == 1:
            host = entry.rsplit(":", 1)[0]
        else:
            host = entry
        if host:
            parsed_hosts.append(host.casefold())
    if not parsed_hosts:
        raise ValueError("MongoDB URI contains no host")
    return parsed_hosts


def _is_loopback_mongo_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".sock"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def mongo_tls_options(
    uri: str,
    *,
    allow_insecure_development: bool = False,
    ca_file: str | None = None,
) -> dict:
    """Enforce certificate-validated TLS for every non-loopback Mongo URI."""
    uri_lower = uri.casefold()
    hosts = _mongo_uri_hosts(uri)
    remote = not all(_is_loopback_mongo_host(host) for host in hosts)
    query = uri.split("?", 1)[1] if "?" in uri else ""
    options = {key.casefold(): value.casefold() for key, value in parse_qsl(query, keep_blank_values=True)}
    tls_value = options.get("tls", options.get("ssl"))
    tls_enabled = (
        uri_lower.startswith("mongodb+srv://") if tls_value is None else tls_value in {"1", "true", "yes"}
    )
    certificate_validation_disabled = any(
        options.get(key) in {"1", "true", "yes"} for key in ("tlsallowinvalidcertificates", "tlsinsecure")
    )

    if remote and (not tls_enabled or certificate_validation_disabled):
        if allow_insecure_development:
            logger.critical("Development override permits insecure remote MongoDB transport")
            return {}
        reason = (
            "certificate validation is disabled" if certificate_validation_disabled else "TLS is not enabled"
        )
        raise InsecureMongoURIError(
            f"Remote MongoDB URI rejected because {reason}; use mongodb+srv:// "
            "or add tls=true with certificate validation"
        )

    if not tls_enabled:
        return {}
    resolved_ca = ca_file or certifi.where()
    if not Path(resolved_ca).is_file():
        raise ValueError(f"MongoDB TLS CA file does not exist: {resolved_ca}")
    return {"tls": True, "tlsCAFile": resolved_ca}


class AllClustersFullError(Exception):
    """Raised by save_files_bulk() when every cluster is at/above its capacity
    limit and none of the batch's files could be stored anywhere.
    Distinguishes "no cluster had room" from a normal (0 saved, N
    duplicates) result — without this, callers can't tell a full database
    apart from a batch that was simply all duplicates."""

    def __init__(self, unsaved_count: int, duplicates: int):
        self.unsaved_count = unsaved_count
        self.duplicates = duplicates
        super().__init__(f"All clusters full — {unsaved_count} file(s) could not be stored")
