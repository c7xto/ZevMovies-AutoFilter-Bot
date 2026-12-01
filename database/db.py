import os
import re
import time
import json
import gzip
import asyncio
import logging
import secrets
import sqlite3
import tempfile
import hashlib
import ipaddress
from pathlib import Path
from datetime import datetime, timezone
from collections import OrderedDict
from contextlib import closing
from functools import lru_cache
from itertools import zip_longest
from urllib.parse import parse_qsl, unquote
from bson.objectid import ObjectId
import certifi
from pymongo import AsyncMongoClient, InsertOne, ReturnDocument, UpdateOne
from pymongo.errors import AutoReconnect, BulkWriteError, ConnectionFailure, DuplicateKeyError
from dotenv import load_dotenv
from rapidfuzz import fuzz, process
from pyrogram.file_id import DOCUMENT_TYPES, FileId
from database.index_policy import (
    RequiredIndexError,
    ensure_required_compound_index,
    ensure_required_index,
    ensure_required_unique_index,
)
from database.shard_router import CAPACITY_LIMIT_MB, ShardRouter, is_capacity_error
from database.local_state import local_state, stable_cache_key
from plugins.duplicate_safety import stable_duplicate_key
from verification import VerificationResult, VerificationStatus

try:
    import dns  # noqa: F401 — dnspython; required for mongodb+srv:// URIs.
    # Not used directly: pymongo/Motor import it internally to resolve the
    # SRV/TXT records that mongodb+srv:// connection strings depend on.
    # Imported here only so a missing install fails loudly and immediately
    # with an actionable message, instead of surfacing later as a cryptic
    # pymongo.errors.ConfigurationError deep inside a connection attempt.
except ImportError as e:
    raise ImportError(
        "dnspython is required for mongodb+srv:// connection strings "
        "(pip install dnspython — see requirements.txt)."
    ) from e

load_dotenv()

from database.mongo_config import (
    MOVIE_MONGO_SELECTION_TIMEOUT_MS,
    MOVIE_MONGO_SOCKET_TIMEOUT_MS,
    MONGO_WAIT_QUEUE_TIMEOUT_MS,
    MONGO_MAX_CONNECTING,
    SHARD_OPERATION_TIMEOUT_SECONDS,
    InsecureMongoURIError,
    _mongo_uri_hosts,
    _is_loopback_mongo_host,
    mongo_tls_options,
    AllClustersFullError,
    db_name_prefix,
)
from database.limits import (
    MAX_DUPLICATE_GROUPS,
    SEARCH_COUNT_CAP,
    MAX_DUPLICATE_IDS_PER_GROUP,
    _DUPLICATE_HASH_BYTES,
    _VERIFIED_CLEANUP_BATCH_SIZE,
    MAX_NOTIFICATION_OUTBOX_JOBS,
    MAX_CONFIG_BACKUP_KEYS,
    MAX_CONFIG_BACKUP_DEPTH,
    TWO_STAGE_VERIFY_INTERVAL,
)
from database.config_restore import (
    _RESTORABLE_CONFIG_TYPES,
    PRIVATE_INVITE_REDACTION,
    _PRIVATE_INVITE_RE,
    redact_private_invites,
    validate_config_restore,
)
from database.search_text import (
    ANALYTICS_LANGUAGES,
    language_tags_for_name,
    _JUNK_TAG_RE,
    _SYMBOL_RE,
    _WS_COLLAPSE_RE,
    _SEASON_EPISODE_TOKEN_RE,
    _SEARCH_EXTENSION_TOKENS,
    _OPTIONAL_SEARCH_TOKENS,
    _SEARCH_SERIES_MARKER_RE,
    _SEARCH_BRACKET_GROUP_RE,
    _STRONG_METADATA_RE,
    normalize_file_name,
    search_tokens_for_name,
    normalized_search_identity,
    deduplicate_search_results,
    _is_optional_search_token,
    primary_search_identity,
    _fuzzy_query_identity,
    rank_search_results,
    _catalog_identities,
    deduplicate_file_batch,
    _SearchCache,
)
from database.duplicate_spool import (
    _DUPE_EXT_RE,
    _DUPE_JUNK_RE,
    _DUPE_YEAR_RE,
    _DUPE_BRACKET_RE,
    _DUPE_SEP_RE,
    _DUPE_WS_RE,
    _PROBABLE_DUPE_EXT_RE,
    normalize_duplicate_name,
    probable_duplicate_name,
    telegram_file_identity,
    registry_identity_document,
    _duplicate_fingerprints,
    _configure_duplicate_spool,
    _initialize_duplicate_spool,
    _spool_duplicate_batch,
    _sqlite_table_exists,
    _initialize_verified_cleanup_spool,
    _classify_verified_duplicate_batch,
    _stage_cleanup_registry_ids,
    _read_cleanup_registry_ids,
    _clear_cleanup_registry_ids,
    _read_duplicate_report,
    _read_duplicate_groups,
)
from database.mixins.users import UsersMixin
from database.mixins.groups import GroupsMixin
from database.mixins.requests import RequestsMixin
from database.mixins.config import ConfigMixin
from database.mixins.gates import GatesMixin
from database.mixins.operations import OperationsMixin
from database.mixins.migrations import MigrationsMixin
from database.mixins.shards import ShardsMixin
from database.mixins.files import FilesMixin
from database.mixins.catalog import CatalogMixin
from database.mixins.search import SearchMixin
from database.mixins.indexer import IndexerMixin
from database.mixins.notifications import NotificationsMixin
from database.mixins.broadcasts import BroadcastMixin
from database.mixins.deletions import DeletionMixin

logger = logging.getLogger(__name__)

_SEARCH_CATALOG_PATH = Path(__file__).resolve().parents[1] / "runtime" / "search_titles.txt.gz"
_DUPLICATE_SCAN_DIR = Path(__file__).resolve().parents[1] / "runtime" / "duplicate_scans"
_SEARCH_TITLE_CATALOG: tuple[str, ...] = ()
MAX_SEARCH_CATALOG_TITLES = min(250_000, max(10_000, int(os.getenv("MAX_SEARCH_CATALOG_TITLES", "100000"))))
MAX_REQUEST_MATCHES_PER_JOB = 100
BROADCAST_LEASE_SECONDS = 360


_config_cache = None
_config_cache_ts = 0.0
_last_valid_config = None
_CONFIG_TTL = 60


def load_search_catalog() -> int:
    """Load the compact, local unique-title catalog when it exists."""
    global _SEARCH_TITLE_CATALOG
    if not _SEARCH_CATALOG_PATH.exists():
        _SEARCH_TITLE_CATALOG = ()
        return 0
    try:
        with gzip.open(_SEARCH_CATALOG_PATH, "rt", encoding="utf-8") as handle:
            titles = []
            for line in handle:
                title = line.strip()
                if title:
                    titles.append(title)
                if len(titles) >= MAX_SEARCH_CATALOG_TITLES:
                    break
            _SEARCH_TITLE_CATALOG = tuple(titles)
    except (OSError, UnicodeError) as exc:
        logger.warning("Could not load fuzzy-search title catalog: %s", exc)
        _SEARCH_TITLE_CATALOG = ()
    return len(_SEARCH_TITLE_CATALOG)


def suggest_search_titles(query: str, limit: int = 3, choices=None) -> list[str]:
    """Return the closest known visible titles using RapidFuzz."""
    query_identity = _fuzzy_query_identity(query)
    catalog = _SEARCH_TITLE_CATALOG if choices is None else choices
    if not query_identity or not catalog:
        return []
    # WRatio intentionally rewards a short substring inside a long string;
    # that is useful for release filenames but harmful for a title catalog
    # (``avsham`` could rank a one-letter title highly). Plain edit similarity
    # handles spelling, while token-sort similarity handles reversed words.
    matches = process.extract(
        query_identity,
        catalog,
        scorer=fuzz.ratio,
        score_cutoff=72.0,
        limit=limit,
    )
    reordered = process.extract(
        query_identity,
        catalog,
        scorer=fuzz.token_sort_ratio,
        score_cutoff=80.0,
        limit=limit,
    )
    best = {}
    for title, score, _ in matches + reordered:
        best[title] = max(score, best.get(title, 0.0))
    return [
        title for title, _ in sorted(best.items(), key=lambda item: (-item[1], len(item[0]), item[0]))[:limit]
    ]


class Database(
    UsersMixin,
    GroupsMixin,
    RequestsMixin,
    ConfigMixin,
    GatesMixin,
    OperationsMixin,
    MigrationsMixin,
    ShardsMixin,
    FilesMixin,
    CatalogMixin,
    SearchMixin,
    IndexerMixin,
    NotificationsMixin,
    BroadcastMixin,
    DeletionMixin,
):
    def __init__(self):
        self.uris = [
            os.getenv("DATABASE_URI"),
            os.getenv("DATABASE_URI_2"),
            os.getenv("DATABASE_URI_3"),
            os.getenv("DATABASE_URI_4"),
            os.getenv("DATABASE_URI_5"),
        ]

        self.clients = []
        self.dbs = []
        self.file_cols = []
        self.operations_client = None
        self.operations_db = None
        self.operations_uri = (
            os.getenv("OPERATIONS_DATABASE_URI") or os.getenv("DATABASE_URI") or None
        )
        allow_insecure_mongo = os.getenv("ALLOW_INSECURE_MONGODB_FOR_DEVELOPMENT", "false").casefold() in {
            "1",
            "true",
            "yes",
        }
        mongo_ca_file = os.getenv("MONGODB_TLS_CA_FILE") or None

        for i, uri in enumerate(self.uris):
            if uri:
                tls_options = mongo_tls_options(
                    uri,
                    allow_insecure_development=allow_insecure_mongo,
                    ca_file=mongo_ca_file,
                )
                try:
                    client = AsyncMongoClient(
                        uri,
                        serverSelectionTimeoutMS=MOVIE_MONGO_SELECTION_TIMEOUT_MS,
                        connectTimeoutMS=MOVIE_MONGO_SELECTION_TIMEOUT_MS,
                        socketTimeoutMS=MOVIE_MONGO_SOCKET_TIMEOUT_MS,
                        retryWrites=True,
                        retryReads=True,
                        # Bounded explicitly rather than left at the driver default
                        # (100) — up to 5 clusters x asyncio.gather fan-outs on
                        # every search means an unbounded pool could push total
                        # concurrent connections toward Atlas's per-tier ceiling
                        # (500 on M0) under heavy load. minPoolSize=0 avoids
                        # holding idle connections open on a quiet bot.
                        maxPoolSize=50,
                        minPoolSize=0,
                        waitQueueTimeoutMS=MONGO_WAIT_QUEUE_TIMEOUT_MS,
                        maxConnecting=MONGO_MAX_CONNECTING,
                        **tls_options,
                    )
                    self.clients.append(client)
                    db_instance = client[f"{db_name_prefix()}_Cluster_{i + 1}"]
                    self.dbs.append(db_instance)
                    self.file_cols.append(db_instance["movies"])
                except Exception as e:
                    logger.error(f"Cluster {i + 1} init failed: {e}")

        self.users_col = None
        self.banned_col = None
        self.config_col = None
        self.indexer_col = None
        self.index_failures_col = None
        self.rate_limits_col = None
        self.action_leases_col = None
        self.announcement_col = None
        self.registry_col = None
        self.deletion_col = None
        self.deletion_dead_letter_col = None
        self.broadcast_col = None
        self.groups_col = None
        self.verification_cache_col = None
        self.analytics_col = None
        self.main_db = None
        self.legacy_main_db = None
        self.legacy_operations_db = None
        self._db_size_cache = {}  # id(db_instance) -> (fetched_at, size_mb)
        self.shard_router = ShardRouter(len(self.dbs))
        self._file_count_cache = (0.0, 0)
        self._cluster_file_count_cache = {}
        self._language_count_cache = (0.0, {})
        self._operations_stats_cache = {"users": 0, "banned": 0, "groups": 0}
        self._catalog_building = False
        self._catalog_worker_semaphore = asyncio.Semaphore(1)
        self._fuzzy_worker_semaphore = asyncio.Semaphore(2)
        self._duplicate_scan_lock = asyncio.Lock()
        catalog_size = load_search_catalog()
        if catalog_size:
            logger.info("✅ Loaded fuzzy-search catalog: %s titles", catalog_size)

        if self.dbs:
            # Movie shards retain their original numbered databases. The
            # operational control plane is intentionally never placed on a
            # movie shard: a full catalogue shard must not disable sessions,
            # registry writes, rate limits, or durable jobs.
            self.legacy_main_db = self.dbs[0]
            self.legacy_operations_db = self.dbs[1] if len(self.dbs) > 1 else self.legacy_main_db
            _ops_db = None
            if self.operations_uri:
                tls_options = mongo_tls_options(
                    self.operations_uri,
                    allow_insecure_development=allow_insecure_mongo,
                    ca_file=mongo_ca_file,
                )
                self.operations_client = AsyncMongoClient(
                    self.operations_uri,
                    serverSelectionTimeoutMS=30000,
                    connectTimeoutMS=30000,
                    socketTimeoutMS=30000,
                    retryWrites=True,
                    retryReads=True,
                    maxPoolSize=50,
                    minPoolSize=0,
                    waitQueueTimeoutMS=MONGO_WAIT_QUEUE_TIMEOUT_MS,
                    maxConnecting=MONGO_MAX_CONNECTING,
                    **tls_options,
                )
                self.clients.append(self.operations_client)
                self.operations_db = self.operations_client[f"{db_name_prefix()}_Operations"]
                _ops_db = self.operations_db
            self.main_db = _ops_db
            if _ops_db is None:
                return
            self.users_col = _ops_db["users"]
            self.banned_col = _ops_db["banned_users"]
            self.config_col = _ops_db["bot_config"]
            self.indexer_col = _ops_db["indexer_tasks"]
            self.index_failures_col = _ops_db["index_failures"]
            self.rate_limits_col = _ops_db["rate_limits"]
            self.action_leases_col = _ops_db["action_leases"]
            self.announcement_col = _ops_db["announcement_outbox"]
            # Centralized cross-cluster identity registry — single source of
            # truth for file_id uniqueness across all sharded clusters, since
            # the per-cluster unique index on `movies.file_id` only protects
            # within one cluster's collection.
            # Derived/high-churn operational data belongs on the operations
            # database.  Keeping it off the primary movie/config cluster lets
            # an installation whose first Atlas M0 cluster is read-only at its
            # quota continue to register files and schedule message cleanup.
            self.registry_col = _ops_db["file_registry"]
            self.deletion_col = _ops_db["scheduled_deletions"]
            self.deletion_dead_letter_col = _ops_db["scheduled_deletion_dead_letters"]
            self.broadcast_col = _ops_db["broadcast_jobs"]
            self.groups_col = _ops_db["connected_groups"]
            self.verification_cache_col = _ops_db["verification_cache"]
            self.analytics_col = _ops_db["analytics_counters"]

    async def _migrate_to_dedicated_operations(self):
        """Resumably copy the legacy control plane without deleting its data."""
        marker_col = self.main_db["_migrations"]
        marker_id = "dedicated_operations_database_v1"
        if await marker_col.find_one({"_id": marker_id}, {"_id": 1}):
            return

        # Establish the uniqueness boundary before copying the registry. A
        # restart repeats only missing inserts because every write is upserted.
        await ensure_required_unique_index(
            self.main_db["file_registry"], "file_id", "file_registry.file_id"
        )
        await self.main_db["file_registry"].create_index(
            "file_unique_id", unique=True, sparse=True, name="file_unique_id_unique"
        )

        collections = (
            "bot_config",
            "users",
            "banned_users",
            "connected_groups",
            "missed_searches",
            "pending_requests",
            "settings",
            "duplicate_scan_results",
            "indexer_tasks",
            "index_failures",
            "rate_limits",
            "action_leases",
            "announcement_outbox",
            "scheduled_deletions",
            "scheduled_deletion_dead_letters",
            "broadcast_jobs",
            "verification_cache",
        )
        sources = []
        for source in (self.legacy_operations_db, self.legacy_main_db):
            if source is not None and all(source is not existing for existing in sources):
                sources.append(source)

        copied = 0
        validated = {}
        checkpoint_col = self.main_db["_migration_checkpoints"]
        for source in sources:
            for name in collections:
                source_col = source[name]
                target_col = self.main_db[name]
                checkpoint_id = (
                    f"{marker_id}:"
                    f"{hashlib.sha256(f'{source.name}:{name}'.encode()).hexdigest()[:20]}"
                )
                checkpoint = await checkpoint_col.find_one(
                    {"_id": checkpoint_id},
                    {"last_id": 1, "complete": 1, "conflict_count": 1},
                )
                if checkpoint and checkpoint.get("complete"):
                    validated[f"{source.name}:{name}"] = await source_col.count_documents({})
                    continue
                query = {}
                if checkpoint and "last_id" in checkpoint:
                    query = {"_id": {"$gt": checkpoint["last_id"]}}
                ops = []
                batch_last_id = checkpoint.get("last_id") if checkpoint else None
                collection_copied = 0
                collection_conflicts = int(
                    (checkpoint or {}).get("conflict_count", 0) or 0
                )
                async for original in source_col.find(query).sort("_id", 1):
                    document = dict(original)
                    document_id = document.pop("_id")
                    batch_last_id = document_id
                    update = (
                        {"$set": document or {"_legacy_migrated": True}}
                        if name == "bot_config" and source is self.legacy_operations_db
                        else {"$setOnInsert": document or {"_legacy_migrated": True}}
                    )
                    ops.append(
                        UpdateOne(
                            {"_id": document_id},
                            update,
                            upsert=True,
                        )
                    )
                    if len(ops) >= 2000:
                        inserted, conflicts = await self._write_operations_migration_batch(
                            target_col,
                            ops,
                            collection=name,
                            source=source.name,
                        )
                        copied += inserted
                        collection_copied += inserted
                        collection_conflicts += conflicts
                        await checkpoint_col.update_one(
                            {"_id": checkpoint_id},
                            {
                                "$set": {
                                    "source": source.name,
                                    "collection": name,
                                    "last_id": batch_last_id,
                                    "conflict_count": collection_conflicts,
                                    "updated_at": datetime.now(timezone.utc),
                                }
                            },
                            upsert=True,
                        )
                        if collection_copied and collection_copied % 20_000 < 2000:
                            logger.info(
                                "Operations migration %s/%s: %s new documents",
                                source.name,
                                name,
                                f"{collection_copied:,}",
                            )
                        ops = []
                if ops:
                    inserted, conflicts = await self._write_operations_migration_batch(
                        target_col,
                        ops,
                        collection=name,
                        source=source.name,
                    )
                    copied += inserted
                    collection_copied += inserted
                    collection_conflicts += conflicts
                    await checkpoint_col.update_one(
                        {"_id": checkpoint_id},
                        {
                            "$set": {
                                "source": source.name,
                                "collection": name,
                                "last_id": batch_last_id,
                                "conflict_count": collection_conflicts,
                                "updated_at": datetime.now(timezone.utc),
                            }
                        },
                        upsert=True,
                    )

                source_count = await source_col.count_documents({})
                target_count = await target_col.count_documents({})
                if target_count < source_count:
                    raise RuntimeError(
                        f"Operations migration validation failed for {name}: "
                        f"source={source_count}, target={target_count}"
                    )
                validated[f"{source.name}:{name}"] = source_count
                await checkpoint_col.update_one(
                    {"_id": checkpoint_id},
                    {
                        "$set": {
                            "complete": True,
                            "source_count": source_count,
                            "target_count": target_count,
                            "conflict_count": collection_conflicts,
                            "completed_at": datetime.now(timezone.utc),
                        }
                    },
                    upsert=True,
                )

        await marker_col.update_one(
            {"_id": marker_id},
            {
                "$set": {
                    "completed_at": time.time(),
                    "copied_documents": copied,
                    "validated_source_counts": validated,
                    "legacy_data_retained": True,
                }
            },
            upsert=True,
        )
        logger.info(
            "✅ Dedicated operations migration complete: %s new document(s); legacy retained.",
            copied,
        )

    async def migrate_access_gates(self):
        """One-time move to ``access_gates`` as the only gate store.

        Legacy fields are retained but no longer read or synced afterwards.
        A version-1 list was kept equal to the legacy fields on every edit,
        so it is adopted as-is and live gates keep their keys and links.
        """
        if self.config_col is None:
            return 0
        config = await self.config_col.find_one({"_id": "bot_config"}) or {}
        from plugins.access_gates import (
            CANONICAL_SCHEMA_VERSION,
            is_canonical,
            legacy_access_gates,
        )

        if is_canonical(config):
            return 0
        current = config.get("access_gates")
        if int(config.get("access_gates_schema_version", 0) or 0) >= 1 and isinstance(current, list):
            gates = current
        else:
            gates = legacy_access_gates(config)
        await self.config_col.update_one(
            {"_id": "bot_config"},
            {
                "$set": {
                    "access_gates": gates,
                    "access_gates_schema_version": CANONICAL_SCHEMA_VERSION,
                    "access_gates_migrated_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        return len(gates)

    async def ensure_indexes(self):
        if self.registry_col is None:
            raise RequiredIndexError("Required file_registry collection is unavailable; refusing readiness.")
        await ensure_required_unique_index(
            self.registry_col,
            "file_id",
            "file_registry.file_id",
        )
        await ensure_required_index(
            self.registry_col,
            "movie_id",
            "file_registry.movie_id",
        )
        await ensure_required_index(
            self.registry_col,
            "location_pending",
            "file_registry.location_pending",
        )
        try:
            indexes = await self.registry_col.index_information()
            for field, name in (
                ("file_unique_id", "file_unique_id_unique"),
                ("telegram_identity", "telegram_identity_unique"),
            ):
                identity_ready = any(
                    spec.get("key") == [(field, 1)] and spec.get("unique") is True
                    for spec in indexes.values()
                )
                if not identity_ready:
                    await self.registry_col.create_index(
                        field,
                        unique=True,
                        sparse=True,
                        name=name,
                    )
        except Exception as exc:
            raise RequiredIndexError(
                "Could not create a required file content identity index: "
                f"{exc}. Run the duplicate report before retrying startup."
            ) from exc
        logger.info("✅ Required unique index verified on file_registry.file_id")

        # Registry uniqueness is the readiness boundary. Remaining indexes
        # improve performance and may degrade without weakening data safety.
        for i, col in enumerate(self.file_cols):
            try:
                indexes = await col.index_information()
                search_token_indexes = [
                    spec for spec in indexes.values() if ("search_tokens", 1) in spec.get("key", [])
                ]
                if not search_token_indexes:
                    # Existing libraries can contain hundreds of thousands of
                    # pre-token rows.  A sparse index keeps those rows out of
                    # the index until they are rewritten by normal indexing,
                    # avoiding a free-tier storage spike during startup.
                    await col.create_index("search_tokens", sparse=True)
                file_id_indexes = [spec for spec in indexes.values() if ("file_id", 1) in spec.get("key", [])]
                if not file_id_indexes:
                    await col.create_index("file_id", unique=True)
                elif not any(spec.get("unique") for spec in file_id_indexes):
                    # Do not attempt an in-place unique-index replacement on
                    # every startup. The centralized registry already enforces
                    # cross-cluster uniqueness, and an existing non-unique
                    # index is still useful for lookups.
                    logger.info(
                        "ℹ️ Cluster %s uses a legacy non-unique file_id index; "
                        "central registry enforces uniqueness.",
                        i + 1,
                    )
                logger.info(f"✅ Indexes verified on Cluster {i + 1}")
            except Exception as e:
                if i > 0 and isinstance(e, ConnectionFailure):
                    # Searches already skip an offline optional cluster; its
                    # indexes are checked again on the next start.
                    self.mark_shard_error(i, e)
                    logger.warning("⚠️ Indexes not verified on offline Cluster %s", i + 1)
                    continue
                raise RequiredIndexError(
                    f"Could not verify required movie indexes on Cluster {i + 1}: {e}"
                ) from e
        if self.main_db is not None:
            try:
                await self.main_db["missed_searches"].create_index([("count", -1)])
                await ensure_required_compound_index(
                    self.main_db["pending_requests"],
                    [("user_id", 1), ("movie_name", 1)],
                    "pending_requests.user_movie",
                    unique=True,
                )
                await ensure_required_compound_index(
                    self.main_db["indexer_tasks"],
                    [("state", 1), ("updated", 1)],
                    "indexer_tasks.state_updated",
                )
                # TTL cleanup — additive only, never touches existing
                # documents. Both fields are populated going forward
                # (log_missed_search() / save_pending_request());
                # documents written before this change simply lack the
                # field and are skipped by MongoDB's TTL monitor until
                # they're naturally written to again (re-searched /
                # re-requested).
                await self.main_db["missed_searches"].create_index(
                    "last_searched_at",
                    expireAfterSeconds=90 * 24 * 3600,  # 90 days of no repeat searches
                )
                await self.main_db["pending_requests"].create_index(
                    "requested_at",
                    expireAfterSeconds=180
                    * 24
                    * 3600,  # 180 days — generous so a slow-to-fulfill request still gets auto-notified
                )
            except Exception as e:
                raise RequiredIndexError(f"Could not ensure operations indexes: {e}") from e
        if self.deletion_col is not None:
            try:
                await self.deletion_col.create_index("due_at")
                await ensure_required_compound_index(
                    self.deletion_col,
                    [("chat_id", 1), ("message_id", 1)],
                    "scheduled_deletions.chat_message",
                    unique=True,
                )
            except Exception as e:
                raise RequiredIndexError(f"Could not ensure scheduled-deletion indexes: {e}") from e
        if self.deletion_dead_letter_col is not None:
            try:
                await self.deletion_dead_letter_col.create_index("failed_at")
            except Exception as e:
                logger.warning("Could not ensure deletion dead-letter index: %s", e)
        if self.broadcast_col is not None:
            try:
                await self.broadcast_col.create_index([("status", 1), ("due_at", 1)])
            except Exception as e:
                logger.warning("Could not ensure broadcast-job index: %s", e)
        if self.groups_col is not None:
            try:
                await self.groups_col.create_index("search_count")
            except Exception as e:
                logger.warning("Could not ensure connected-groups index: %s", e)
        if hasattr(self, "verification_cache_col"):
            if self.verification_cache_col is None:
                raise RequiredIndexError("Required verification cache is unavailable; refusing readiness.")
            try:
                await self.verification_cache_col.create_index(
                    [("user_id", 1), ("gate_key", 1)],
                    unique=True,
                    name="verification_user_gate_unique",
                )
                await self.verification_cache_col.create_index(
                    "grace_until", expireAfterSeconds=0, name="verification_grace_ttl"
                )
            except Exception as exc:
                raise RequiredIndexError(
                    f"Could not create required verification-cache indexes: {exc}"
                ) from exc

        for collection, label in (
            (self.rate_limits_col, "rate-limit"),
            (self.action_leases_col, "action-lease"),
        ):
            if collection is None:
                raise RequiredIndexError(f"Required {label} collection is unavailable; refusing readiness.")
            try:
                await collection.create_index("expires_at", expireAfterSeconds=0)
            except Exception as exc:
                raise RequiredIndexError(
                    f"Could not create required TTL index for {label} controls: {exc}"
                ) from exc
        if self.announcement_col is None:
            raise RequiredIndexError("Required announcement outbox is unavailable; refusing readiness.")
        try:
            await self.announcement_col.create_index("due_at")
            await self.announcement_col.create_index("expires_at", expireAfterSeconds=0)
        except Exception as exc:
            raise RequiredIndexError(f"Could not create announcement outbox indexes: {exc}") from exc

    async def iter_broadcast_groups_after(self, after_id=None, batch_size=250):
        """Stream non-banned groups after a durable numeric checkpoint."""
        if self.groups_col is None:
            return
        query = {"banned": {"$ne": True}}
        if after_id is not None:
            query["_id"] = {"$gt": after_id}
        cursor = (
            self.groups_col.find(query, {"_id": 1})
            .sort("_id", 1)
            .batch_size(max(1, min(int(batch_size), 1000)))
        )
        async for doc in cursor:
            yield doc["_id"]

    async def ensure_search_catalog(self, force=False):
        """Build a compact unique-title catalog without duplicating files.

        The scan runs as a background startup task. Exact searches remain
        available throughout; typo correction activates when the generated
        gzip catalog is atomically installed.
        """
        global _SEARCH_TITLE_CATALOG
        if self._catalog_building:
            return len(_SEARCH_TITLE_CATALOG)
        if not force and _SEARCH_TITLE_CATALOG and _SEARCH_CATALOG_PATH.exists():
            age = time.time() - _SEARCH_CATALOG_PATH.stat().st_mtime
            if age < 7 * 24 * 3600:
                return len(_SEARCH_TITLE_CATALOG)

        worker_semaphore = self._catalog_worker_semaphore
        await worker_semaphore.acquire()
        self._catalog_building = True
        titles = set()  # not the old list: at its limit no new title would ever fit
        scanned = 0
        started = time.monotonic()
        logger.info("🔤 Building fuzzy-search title catalog in background...")
        try:
            for shard_index in self.readable_shard_indices():
                cluster_number = shard_index + 1
                collection = self.file_cols[shard_index]
                cluster_count = 0
                name_batch = []
                try:
                    # Newest first: when the limit is reached, new films are in.
                    cursor = collection.find({}, {"file_name": 1, "_id": 0}).sort("_id", -1).batch_size(2000)
                    async for file_doc in cursor:
                        name_batch.append(file_doc.get("file_name", ""))
                        cluster_count += 1
                        scanned += 1
                        if len(name_batch) >= 2000:
                            identities = await asyncio.to_thread(_catalog_identities, name_batch)
                            name_batch = []
                            for identity in identities:
                                if identity:
                                    titles.add(identity)
                                if len(titles) >= MAX_SEARCH_CATALOG_TITLES:
                                    break
                        if len(titles) >= MAX_SEARCH_CATALOG_TITLES:
                            break
                        if scanned % 100000 == 0:
                            logger.info(
                                "🔤 Search catalog: %s files → %s titles",
                                f"{scanned:,}",
                                f"{len(titles):,}",
                            )
                    if name_batch and len(titles) < MAX_SEARCH_CATALOG_TITLES:
                        identities = await asyncio.to_thread(_catalog_identities, name_batch)
                        for identity in identities:
                            if identity:
                                titles.add(identity)
                            if len(titles) >= MAX_SEARCH_CATALOG_TITLES:
                                break
                except Exception as exc:
                    self.mark_shard_error(shard_index, exc)
                    logger.warning(
                        "Search-catalog scan skipped remainder of cluster %s: %s",
                        cluster_number,
                        exc,
                    )
                logger.info(
                    "🔤 Search catalog cluster %s complete: %s files",
                    cluster_number,
                    f"{cluster_count:,}",
                )
                if len(titles) >= MAX_SEARCH_CATALOG_TITLES:
                    logger.info(
                        "Search catalog reached configured cap of %s titles",
                        f"{MAX_SEARCH_CATALOG_TITLES:,}",
                    )
                    break

            if not titles:
                return 0
            sorted_titles = await asyncio.to_thread(
                lambda: tuple(sorted(titles))
            )

            def _write_catalog():
                _SEARCH_CATALOG_PATH.parent.mkdir(parents=True, exist_ok=True)
                temporary = _SEARCH_CATALOG_PATH.with_suffix(".tmp.gz")
                with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=6) as handle:
                    handle.write("\n".join(sorted_titles))
                    handle.write("\n")
                os.replace(temporary, _SEARCH_CATALOG_PATH)

            await asyncio.to_thread(_write_catalog)
            _SEARCH_TITLE_CATALOG = sorted_titles
            self._invalidate_file_count()
            logger.info(
                "✅ Fuzzy-search catalog ready: %s titles from %s files in %.1fs",
                f"{len(sorted_titles):,}",
                f"{scanned:,}",
                time.monotonic() - started,
            )
            return len(sorted_titles)
        finally:
            self._catalog_building = False
            worker_semaphore.release()

    async def scan_duplicate_report(self, progress_callback=None):
        """Build a conservative, low-disk report without deleting any data."""
        scan_lock = getattr(self, "_duplicate_scan_lock", None)
        if scan_lock is None:
            scan_lock = asyncio.Lock()
            self._duplicate_scan_lock = scan_lock

        async with scan_lock:
            await self.probe_shards()
            unavailable = self.unavailable_shards()
            if unavailable:
                cluster_list = ", ".join(str(number) for number in unavailable)
                raise RuntimeError(
                    "A complete duplicate report cannot start while MongoDB "
                    f"Cluster {cluster_list} is unavailable. Partial scans are "
                    "blocked because they can hide cross-cluster duplicates. "
                    "Retry after the cluster health check is green."
                )
            total = await self.get_total_files()
            started = time.monotonic()
            total_work = max(1, total * 3)
            await asyncio.to_thread(_DUPLICATE_SCAN_DIR.mkdir, parents=True, exist_ok=True)

            def _remove_stale_spools():
                cutoff = time.time() - 86400
                for candidate in _DUPLICATE_SCAN_DIR.glob("moviehub-duplicates-*.sqlite3"):
                    try:
                        if candidate.is_file() and candidate.stat().st_mtime < cutoff:
                            candidate.unlink(missing_ok=True)
                    except OSError:
                        logger.debug("Could not remove stale duplicate spool %s", candidate)

            await asyncio.to_thread(_remove_stale_spools)

            async def _show_phase_progress(phase, phase_scanned, cluster, phase_started, work_offset):
                if not progress_callback:
                    return
                try:
                    await progress_callback(
                        {
                            "phase": phase,
                            "scanned": phase_scanned,
                            "total": total,
                            "overall_scanned": min(total_work, work_offset + phase_scanned),
                            "overall_total": total_work,
                            "cluster": cluster,
                            "clusters": len(self.file_cols),
                            "elapsed": time.monotonic() - started,
                            "phase_elapsed": time.monotonic() - phase_started,
                        }
                    )
                except Exception as error:
                    logger.warning(
                        "Duplicate progress update skipped error_type=%s",
                        type(error).__name__,
                    )

            async def _scan_aggregate_phase(mode: str, work_offset: int):
                phase_started = time.monotonic()
                descriptor, spool_path = await asyncio.to_thread(
                    tempfile.mkstemp,
                    suffix=".sqlite3",
                    prefix="moviehub-duplicates-",
                    dir=str(_DUPLICATE_SCAN_DIR),
                )
                await asyncio.to_thread(os.close, descriptor)
                phase_scanned = 0
                active_cluster = 0
                try:
                    await asyncio.to_thread(_initialize_duplicate_spool, spool_path, mode)
                    await _show_phase_progress(mode, 0, 1, phase_started, work_offset)
                    for cluster_index, col in enumerate(self.file_cols, 1):
                        active_cluster = cluster_index
                        batch = []
                        cursor = col.find(
                            {"file_name": {"$exists": True, "$ne": ""}},
                            {
                                "file_name": 1,
                                "file_id": 1,
                                "file_unique_id": 1,
                                "file_size": 1,
                                "mime_type": 1,
                            },
                        ).batch_size(1000)
                        async for document in cursor:
                            batch.append(document)
                            if len(batch) >= 1000:
                                await asyncio.to_thread(
                                    _spool_duplicate_batch,
                                    spool_path,
                                    batch,
                                    cluster_index,
                                    mode,
                                )
                                phase_scanned += len(batch)
                                await _show_phase_progress(
                                    mode,
                                    phase_scanned,
                                    cluster_index,
                                    phase_started,
                                    work_offset,
                                )
                                batch = []
                        if batch:
                            await asyncio.to_thread(
                                _spool_duplicate_batch,
                                spool_path,
                                batch,
                                cluster_index,
                                mode,
                            )
                            phase_scanned += len(batch)
                            await _show_phase_progress(
                                mode,
                                phase_scanned,
                                cluster_index,
                                phase_started,
                                work_offset,
                            )
                    return await asyncio.to_thread(_read_duplicate_report, spool_path)
                except sqlite3.OperationalError as error:
                    if "full" in str(error).casefold():
                        raise RuntimeError(
                            "The host storage is full. Free at least 150 MB of "
                            "server disk space, then run the duplicate report again."
                        ) from error
                    raise
                except RuntimeError:
                    raise
                except Exception as error:
                    if active_cluster:
                        self.mark_shard_error(active_cluster - 1, error)
                    raise RuntimeError(
                        "The complete duplicate report stopped because MongoDB "
                        f"Cluster {active_cluster or '?'} became unavailable "
                        f"({type(error).__name__}). Nothing was deleted."
                    ) from error
                finally:
                    await asyncio.to_thread(Path(spool_path).unlink, missing_ok=True)

            exact_report = await _scan_aggregate_phase("exact", 0)
            probable_report = await _scan_aggregate_phase("probable", total)

            exact_groups = exact_report["groups"]
            remaining = max(0, MAX_DUPLICATE_GROUPS - len(exact_groups))
            groups = exact_groups + probable_report["groups"][:remaining]
            summary = {
                "scanned": max(
                    exact_report["summary"]["scanned"],
                    probable_report["summary"]["scanned"],
                ),
                "exact_groups": exact_report["summary"]["exact_groups"],
                "exact_extras": exact_report["summary"]["exact_extras"],
                "probable_groups": probable_report["summary"]["probable_groups"],
                "probable_matches": probable_report["summary"]["probable_matches"],
                "shown_groups": len(groups),
                "report_only": True,
                "storage": "compact_fingerprints",
            }

            if groups:
                exact_targets = {
                    bytes.fromhex(group["identity"]) for group in groups if group["type"] == "exact"
                }
                probable_targets = {
                    bytes.fromhex(group["identity"]) for group in groups if group["type"] == "probable"
                }
                labels: dict[tuple[str, bytes], str] = {}
                phase_started = time.monotonic()
                phase_scanned = 0
                await _show_phase_progress("labels", 0, 1, phase_started, total * 2)
                for cluster_index, col in enumerate(self.file_cols, 1):
                    batch = []
                    cursor = col.find(
                        {"file_name": {"$exists": True, "$ne": ""}},
                        {
                            "file_name": 1,
                            "file_id": 1,
                            "file_unique_id": 1,
                            "file_size": 1,
                            "mime_type": 1,
                        },
                    ).batch_size(1000)
                    async for document in cursor:
                        batch.append(document)
                        if len(batch) >= 1000:
                            for item in batch:
                                exact_key, probable_key = _duplicate_fingerprints(item)
                                name = str(item.get("file_name", "") or "Unknown")
                                if exact_key in exact_targets:
                                    labels.setdefault(("exact", exact_key), name)
                                if probable_key in probable_targets:
                                    labels.setdefault(("probable", probable_key), name)
                            phase_scanned += len(batch)
                            await _show_phase_progress(
                                "labels",
                                phase_scanned,
                                cluster_index,
                                phase_started,
                                total * 2,
                            )
                            batch = []
                    if batch:
                        for item in batch:
                            exact_key, probable_key = _duplicate_fingerprints(item)
                            name = str(item.get("file_name", "") or "Unknown")
                            if exact_key in exact_targets:
                                labels.setdefault(("exact", exact_key), name)
                            if probable_key in probable_targets:
                                labels.setdefault(("probable", probable_key), name)
                        phase_scanned += len(batch)
                        await _show_phase_progress(
                            "labels",
                            phase_scanned,
                            cluster_index,
                            phase_started,
                            total * 2,
                        )

                for group in groups:
                    identity = bytes.fromhex(group["identity"])
                    group["name"] = labels.get((group["type"], identity), group["name"])

            report = {"summary": summary, "groups": groups}

        for group in report["groups"]:
            await local_state.set_json("duplicate-group", group["key"], group, ttl=900)
        return report

    async def _recover_duplicate_cleanup_registry(self):
        """Finish registry repairs left by an interrupted exact cleanup."""
        await asyncio.to_thread(_DUPLICATE_SCAN_DIR.mkdir, parents=True, exist_ok=True)
        for candidate in _DUPLICATE_SCAN_DIR.glob("moviehub-cleanup-*.sqlite3"):
            try:
                while True:
                    file_ids = await asyncio.to_thread(_read_cleanup_registry_ids, str(candidate), 500)
                    if not file_ids:
                        break
                    await self._reconcile_registry_file_ids(file_ids)
                    await asyncio.to_thread(_clear_cleanup_registry_ids, str(candidate), file_ids)
                await asyncio.to_thread(candidate.unlink, missing_ok=True)
            except Exception as error:
                logger.warning(
                    "Deferred duplicate-cleanup registry recovery for %s: %s",
                    candidate.name,
                    type(error).__name__,
                )
                raise

    async def delete_verified_duplicates(self, progress_callback=None):
        """Delete only rows with an already-preserved exact Telegram identity.

        Higher-numbered clusters and newer ObjectIds are scanned first, so
        the freshest usable row survives. Metadata-only probable matches are
        never considered by this cleanup.
        """
        cleanup_lock = getattr(self, "_verified_cleanup_lock", None)
        if cleanup_lock is None:
            cleanup_lock = asyncio.Lock()
            self._verified_cleanup_lock = cleanup_lock

        async with cleanup_lock:
            await self._recover_duplicate_cleanup_registry()
            total = await self.get_total_files()
            started = time.monotonic()
            scanned = deleted = 0
            descriptor, spool_path = await asyncio.to_thread(
                tempfile.mkstemp,
                suffix=".sqlite3",
                prefix="moviehub-cleanup-",
                dir=str(_DUPLICATE_SCAN_DIR),
            )
            await asyncio.to_thread(os.close, descriptor)
            try:
                await asyncio.to_thread(_initialize_verified_cleanup_spool, spool_path)
            except Exception:
                await asyncio.to_thread(Path(spool_path).unlink, missing_ok=True)
                raise
            keep_spool = False

            async def _process_batch(col, batch, cluster_index):
                nonlocal scanned, deleted, keep_spool
                duplicates = await asyncio.to_thread(_classify_verified_duplicate_batch, spool_path, batch)
                staged_ids = [str(document.get("file_id", "") or "") for document in duplicates]
                if duplicates:
                    await asyncio.to_thread(_stage_cleanup_registry_ids, spool_path, staged_ids)
                    keep_spool = True
                    object_ids = [document["_id"] for document in duplicates]
                    result = await col.delete_many({"_id": {"$in": object_ids}})
                    if result.deleted_count == len(object_ids):
                        confirmed_deleted = duplicates
                    else:
                        remaining = {
                            document["_id"]
                            async for document in col.find({"_id": {"$in": object_ids}}, {"_id": 1})
                        }
                        confirmed_deleted = [
                            document for document in duplicates if document["_id"] not in remaining
                        ]
                    await self._reconcile_registry_file_ids(staged_ids)
                    await asyncio.to_thread(_clear_cleanup_registry_ids, spool_path, staged_ids)
                    keep_spool = False
                    await self.increment_language_counters(confirmed_deleted, -1)
                    deleted += len(confirmed_deleted)

                scanned += len(batch)
                if progress_callback:
                    elapsed = time.monotonic() - started
                    await progress_callback(
                        {
                            "phase": "verified_cleanup",
                            "scanned": scanned,
                            "total": total,
                            "deleted": deleted,
                            "cluster": cluster_index,
                            "clusters": len(self.file_cols),
                            "elapsed": elapsed,
                        }
                    )

            try:
                for cluster_index in range(len(self.file_cols), 0, -1):
                    col = self.file_cols[cluster_index - 1]
                    batch = []
                    cursor = (
                        col.find(
                            {
                                "file_name": {"$exists": True, "$ne": ""},
                                "file_id": {"$exists": True, "$ne": ""},
                            },
                            {
                                "file_name": 1,
                                "file_id": 1,
                                "file_unique_id": 1,
                                "file_size": 1,
                                "mime_type": 1,
                            },
                        )
                        .sort("_id", -1)
                        .batch_size(_VERIFIED_CLEANUP_BATCH_SIZE)
                    )
                    async for document in cursor:
                        batch.append(document)
                        if len(batch) >= _VERIFIED_CLEANUP_BATCH_SIZE:
                            await _process_batch(col, batch, cluster_index)
                            batch = []
                    if batch:
                        await _process_batch(col, batch, cluster_index)
            finally:
                try:
                    pending = await asyncio.to_thread(_read_cleanup_registry_ids, spool_path, 1)
                except Exception:
                    pending = ["unknown"]
                if not pending and not keep_spool:
                    await asyncio.to_thread(Path(spool_path).unlink, missing_ok=True)
                else:
                    logger.warning("Retained cleanup recovery spool %s", spool_path)

            self._invalidate_file_count()
            return {
                "scanned": scanned,
                "deleted": deleted,
                "remaining": await self.get_total_files(),
                "report_only_matches_untouched": True,
            }

    async def suggest_search_titles(self, query, limit=3):
        """Run bounded-catalog RapidFuzz work outside the event loop."""
        semaphore = getattr(self, "_fuzzy_worker_semaphore", None)
        if semaphore is None:
            return await asyncio.to_thread(suggest_search_titles, query, limit)
        async with semaphore:
            return await asyncio.to_thread(suggest_search_titles, query, limit)

    async def get_config(self):
        global _config_cache, _config_cache_ts, _last_valid_config
        now = time.time()
        if _config_cache is not None and (now - _config_cache_ts) < _CONFIG_TTL:
            return _config_cache
        if self.config_col is None:
            return _last_valid_config or {}
        try:
            config = await self.config_col.find_one({"_id": "bot_config"})
        except Exception as exc:
            if _last_valid_config is not None:
                logger.warning(
                    "Config refresh failed; using last valid snapshot error_type=%s",
                    type(exc).__name__,
                )
                _config_cache = _last_valid_config
                _config_cache_ts = now - _CONFIG_TTL + 5  # ask again in 5 s, not on every call
                return _last_valid_config
            raise
        if not config:
            config = {
                "_id": "bot_config",
                "start_media": "",
                "fsub_channels": [],
                "db_channels": [],
                "auto_delete_time": 300,
                "maintenance_mode": False,
                "maintenance_message": "🔧 Bot is under maintenance. Back soon!",
                "file_caption_template": "",
                "request_channel_id": 0,
            }
            await self.config_col.insert_one(config)
        _config_cache = config
        _last_valid_config = config
        _config_cache_ts = now
        return config

    async def update_config(self, key, value):
        global _config_cache, _config_cache_ts, _last_valid_config
        if self.config_col is None:
            return False
        await self.config_col.update_one({"_id": "bot_config"}, {"$set": {key: value}}, upsert=True)
        updated = dict(_last_valid_config or _config_cache or {"_id": "bot_config"})
        updated[key] = value
        _last_valid_config = updated
        _config_cache = updated
        _config_cache_ts = time.time()
        if key in {
            "fsub_channels",
            "req_fsub_channels",
            "req_fsub_interval_hours",
            "two_stage_channels",
        }:
            await self._sync_access_gates_from_legacy()
        return True

    async def update_config_fields(self, values: dict):
        """Atomically update related settings and refresh the shared cache."""
        global _config_cache, _config_cache_ts, _last_valid_config
        if self.config_col is None or not values:
            return False
        clean_values = {str(key): value for key, value in values.items()}
        await self.config_col.update_one(
            {"_id": "bot_config"}, {"$set": clean_values}, upsert=True
        )
        updated = dict(_last_valid_config or _config_cache or {"_id": "bot_config"})
        updated.update(clean_values)
        _last_valid_config = updated
        _config_cache = updated
        _config_cache_ts = time.time()
        return True

    async def _sync_access_gates_from_legacy(self, channel_id=None, link=None):
        """Keep legacy writes reflected in the canonical gate list.

        After the one-time migration (schema 2) ``access_gates`` is the only
        store: only a freshly generated join link is copied onto the gate.
        """
        if self.config_col is None:
            return
        from plugins.access_gates import (
            ACCESS_GATES_SCHEMA_VERSION,
            is_canonical,
            legacy_access_gates,
        )

        global _config_cache, _config_cache_ts
        config = await self.config_col.find_one({"_id": "bot_config"}) or {}
        if is_canonical(config):
            if channel_id is not None and link:
                gates = [
                    {**gate, "link": str(link)}
                    if isinstance(gate, dict) and str(gate.get("id")) == str(channel_id)
                    else gate
                    for gate in config.get("access_gates") or []
                ]
                await self.config_col.update_one(
                    {"_id": "bot_config"}, {"$set": {"access_gates": gates}}
                )
            _config_cache = None
            _config_cache_ts = 0.0
            return
        await self.config_col.update_one(
            {"_id": "bot_config"},
            {
                "$set": {
                    "access_gates": legacy_access_gates(config),
                    "access_gates_schema_version": ACCESS_GATES_SCHEMA_VERSION,
                    "access_gates_updated_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
        _config_cache = None
        _config_cache_ts = 0.0

    async def update_access_gate_link(self, gate_key: str, link: str):
        if self.config_col is None:
            return False
        await self.config_col.update_one(
            {"_id": "bot_config", "access_gates.key": str(gate_key)},
            {"$set": {"access_gates.$.link": str(link)}},
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        return True

    async def restore_config(self, data: dict):
        global _config_cache, _config_cache_ts
        safe_data = validate_config_restore(data)
        if not safe_data or self.config_col is None:
            return False
        await self.config_col.update_one({"_id": "bot_config"}, {"$set": safe_data}, upsert=True)
        _config_cache = None
        _config_cache_ts = 0.0
        if "req_fsub_interval_hours" in safe_data:
            await self._resync_restored_gate_interval(safe_data["req_fsub_interval_hours"])
        return True

    async def _resync_restored_gate_interval(self, hours: int):
        """A restored timed interval must reach the gates users are checked by."""
        global _config_cache, _config_cache_ts
        from plugins.access_gates import is_canonical

        config = await self.config_col.find_one({"_id": "bot_config"}) or {}
        if not is_canonical(config):
            await self._sync_access_gates_from_legacy()
            return
        gates = [
            {**gate, "interval_seconds": int(hours) * 3600}
            if isinstance(gate, dict) and gate.get("mode") == "timed"
            else gate
            for gate in config.get("access_gates") or []
        ]
        await self.config_col.update_one({"_id": "bot_config"}, {"$set": {"access_gates": gates}})
        _config_cache = None
        _config_cache_ts = 0.0

    async def add_fsub_channel(self, channel_id, link=None):
        if self.config_col is None:
            return False
        entry = {"id": channel_id}
        if isinstance(link, str) and link.startswith("https://t.me/"):
            entry["link"] = link
        await self.config_col.update_one(
            {"_id": "bot_config"}, {"$pull": {"fsub_channels": {"id": channel_id}}}
        )
        await self.config_col.update_one({"_id": "bot_config"}, {"$pull": {"fsub_channels": channel_id}})
        await self.config_col.update_one(
            {"_id": "bot_config"}, {"$push": {"fsub_channels": entry}}, upsert=True
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy()
        return True

    async def update_fsub_channel_link(self, channel_id, link):
        if self.config_col is None:
            return
        config = await self.config_col.find_one({"_id": "bot_config"})
        if not config:
            return
        channels = config.get("fsub_channels", [])
        updated = []
        for entry in channels:
            if isinstance(entry, dict) and entry.get("id") == channel_id:
                entry["link"] = link
            updated.append(entry)
        await self.config_col.update_one({"_id": "bot_config"}, {"$set": {"fsub_channels": updated}})
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy(channel_id, link)

    async def remove_fsub_channel(self, channel_id):
        if self.config_col is None:
            return False
        dict_result = await self.config_col.update_one(
            {"_id": "bot_config"}, {"$pull": {"fsub_channels": {"id": channel_id}}}
        )
        scalar_result = await self.config_col.update_one(
            {"_id": "bot_config"}, {"$pull": {"fsub_channels": channel_id}}
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy()
        return bool(dict_result.modified_count or scalar_result.modified_count)

    async def add_db_channel(self, channel_id):
        if self.config_col is None:
            return False
        await self.config_col.update_one(
            {"_id": "bot_config"}, {"$addToSet": {"db_channels": channel_id}}, upsert=True
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        return True

    async def remove_db_channel(self, channel_id):
        if self.config_col is None:
            return False
        await self.config_col.update_one({"_id": "bot_config"}, {"$pull": {"db_channels": channel_id}})
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        return True

    async def add_req_fsub_channel(self, channel_id, link, title=""):
        if self.config_col is None:
            return False, "No DB"
        try:
            channel_id = int(channel_id)
        except (TypeError, ValueError):
            return False, "A verified numeric channel ID is required"
        if not isinstance(link, str) or not link.startswith("https://t.me/"):
            return False, "A verified Telegram invite/public link is required"
        config = await self.config_col.find_one({"_id": "bot_config"})
        existing = config.get("req_fsub_channels", []) if config else []
        for e in existing:
            eid = e.get("id") if isinstance(e, dict) else e
            if str(eid) == str(channel_id):
                return False, "That channel is already configured"
        if len(existing) >= 5:
            return False, "Remove one timed channel before adding another (maximum 5)"
        entry = {"id": channel_id, "link": link, "title": str(title)[:100]}
        await self.config_col.update_one(
            {"_id": "bot_config"},
            {"$push": {"req_fsub_channels": entry}},
            upsert=True,
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy()
        return True, "Added"

    async def remove_req_fsub_channel(self, channel_id):
        if self.config_col is None:
            return False
        dict_result = await self.config_col.update_one(
            {"_id": "bot_config"}, {"$pull": {"req_fsub_channels": {"id": channel_id}}}
        )
        scalar_result = await self.config_col.update_one(
            {"_id": "bot_config"}, {"$pull": {"req_fsub_channels": channel_id}}
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy()
        return bool(dict_result.modified_count or scalar_result.modified_count)

    async def update_req_fsub_link(self, channel_id, link):
        if self.config_col is None:
            return
        config = await self.config_col.find_one({"_id": "bot_config"})
        if not config:
            return
        channels = config.get("req_fsub_channels", [])
        updated = []
        for entry in channels:
            if isinstance(entry, dict) and str(entry.get("id")) == str(channel_id):
                entry["link"] = link
            updated.append(entry)
        await self.config_col.update_one({"_id": "bot_config"}, {"$set": {"req_fsub_channels": updated}})
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy(channel_id, link)

    async def set_two_stage_channel(self, slot: int, channel_id, link=None) -> bool:
        """slot is 1 or 2 — a fixed 2-slot list (unlike fsub_channels/
        req_fsub_channels, which are appendable pools), since the Two-Stage
        Verification gate is specifically a sequential Channel-1-then-
        Channel-2 flow, not "join any N of these"."""
        if self.config_col is None:
            return False
        config = await self.config_col.find_one({"_id": "bot_config"})
        channels = list(config.get("two_stage_channels", [])) if config else []
        while len(channels) < 2:
            channels.append(None)
        entry = {"id": channel_id}
        if isinstance(link, str) and link.startswith("https://t.me/"):
            entry["link"] = link
        channels[slot - 1] = entry
        await self.config_col.update_one(
            {"_id": "bot_config"}, {"$set": {"two_stage_channels": channels}}, upsert=True
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy()
        return True

    async def remove_two_stage_channel(self, slot: int) -> bool:
        if self.config_col is None:
            return False
        config = await self.config_col.find_one({"_id": "bot_config"})
        channels = list(config.get("two_stage_channels", [])) if config else []
        while len(channels) < 2:
            channels.append(None)
        channels[slot - 1] = None
        await self.config_col.update_one(
            {"_id": "bot_config"}, {"$set": {"two_stage_channels": channels}}, upsert=True
        )
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy()
        return True

    async def update_two_stage_channel_link(self, channel_id, link):
        if self.config_col is None:
            return
        config = await self.config_col.find_one({"_id": "bot_config"})
        if not config:
            return
        channels = config.get("two_stage_channels", [])
        updated = []
        for entry in channels:
            if isinstance(entry, dict) and str(entry.get("id")) == str(channel_id):
                entry["link"] = link
            updated.append(entry)
        await self.config_col.update_one({"_id": "bot_config"}, {"$set": {"two_stage_channels": updated}})
        global _config_cache, _config_cache_ts
        _config_cache = None
        _config_cache_ts = 0.0
        await self._sync_access_gates_from_legacy(channel_id, link)

    async def iter_matching_requests(self, file_name, page_size=25, max_matches=MAX_REQUEST_MATCHES_PER_JOB):
        if self.main_db is None:
            return
        requests_col = self.main_db["pending_requests"]
        title = primary_search_identity(file_name)
        if not title:
            return
        file_years = set(re.findall(r"\b(?:19|20)\d{2}\b", normalize_file_name(file_name)))
        # The first word only narrows the read; the whole title decides.
        cursor = requests_col.find(
            {"movie_name": {"$regex": re.escape(title.split()[0]), "$options": "i"}}
        ).batch_size(max(1, min(int(page_size), 50)))
        left = max(1, min(int(max_matches), MAX_REQUEST_MATCHES_PER_JOB))
        async for doc in cursor:
            wanted = doc.get("original_name") or doc.get("movie_name") or ""
            years = set(re.findall(r"\b(?:19|20)\d{2}\b", wanted))
            if _fuzzy_query_identity(wanted) != title or (years and file_years and not years & file_years):
                continue
            yield {"user_id": doc["user_id"], "movie_name": wanted}
            left -= 1
            if not left:
                return

    async def find_matching_requests(self, file_name, limit=MAX_REQUEST_MATCHES_PER_JOB):
        """Compatibility wrapper with a hard cap; prefer the streaming iterator."""
        return [match async for match in self.iter_matching_requests(file_name, max_matches=limit)]

    async def set_index_progress(self, chat_id, msg_id, progress_key=None):
        """``progress_key`` keeps a separate checkpoint (e.g. a rebind run)."""
        if self.main_db is None:
            raise RuntimeError("Operations database is unavailable")
        result = await self.main_db["settings"].update_one(
            {"_id": "index_progress"},
            {"$set": {str(progress_key or chat_id): msg_id}},
            upsert=True,
        )
        if not result.acknowledged:
            raise RuntimeError("Index checkpoint write was not acknowledged")
        if self.indexer_col is not None:
            heartbeat = await self.indexer_col.update_one(
                {"_id": str(chat_id)},
                {
                    "$set": {
                        "updated": time.time(),
                        "checkpoint": int(msg_id),
                    }
                },
            )
            if not heartbeat.acknowledged:
                raise RuntimeError("Index heartbeat write was not acknowledged")
        return True

    async def claim_due_broadcast(self, lease_seconds=BROADCAST_LEASE_SECONDS):
        if self.broadcast_col is None:
            return None
        now = time.time()
        lock_token = secrets.token_hex(16)
        return await self.broadcast_col.find_one_and_update(
            {
                "status": {"$in": ["pending", "running"]},
                "due_at": {"$lte": now},
                "$or": [
                    {"status": "pending"},
                    {"locked_until": {"$lte": now}},
                    {"locked_until": {"$exists": False}},
                ],
            },
            {
                "$set": {
                    "status": "running",
                    "lock_token": lock_token,
                    "locked_until": now + max(30, int(lease_seconds)),
                    "last_started_at": now,
                },
                "$min": {"started_at": now},
            },
            sort=[("due_at", 1)],
            return_document=ReturnDocument.AFTER,
        )

    async def checkpoint_broadcast(
        self, job_id, lock_token: str, audience: str, recipient_id: int, outcome: str
    ) -> bool:
        if self.broadcast_col is None:
            return False
        counters = {
            "sent_user": "sent_users",
            "failed_user": "failed_users",
            "blocked_user": "blocked_users",
            "skipped_banned": "skipped_banned",
            "sent_group": "sent_groups",
            "failed_group": "failed_groups",
        }
        if audience not in {"user", "group"} or outcome not in counters:
            raise ValueError("invalid broadcast checkpoint")
        cursor_field = f"{audience}_cursor"
        result = await self.broadcast_col.update_one(
            {
                "_id": job_id,
                "status": "running",
                "lock_token": lock_token,
                "$or": [
                    {cursor_field: {"$lt": recipient_id}},
                    {cursor_field: None},
                    {cursor_field: {"$exists": False}},
                ],
            },
            {
                "$set": {
                    cursor_field: recipient_id,
                    "locked_until": time.time() + BROADCAST_LEASE_SECONDS,
                },
                "$inc": {counters[outcome]: 1},
            },
        )
        if result.matched_count == 1:
            return True
        # An ambiguous network result may have committed the checkpoint even
        # though the client did not observe the acknowledgement. Treat the
        # already-advanced cursor as success without incrementing again.
        current = await self.broadcast_col.find_one(
            {"_id": job_id, "status": "running", "lock_token": lock_token},
            {cursor_field: 1},
        )
        return bool(
            current and current.get(cursor_field) is not None and current[cursor_field] >= recipient_id
        )

    async def complete_broadcast_phase(self, job_id, lock_token: str, audience: str) -> bool:
        if self.broadcast_col is None or audience not in {"users", "groups"}:
            return False
        result = await self.broadcast_col.update_one(
            {"_id": job_id, "status": "running", "lock_token": lock_token},
            {
                "$set": {
                    f"{audience}_done": True,
                    "locked_until": time.time() + BROADCAST_LEASE_SECONDS,
                }
            },
        )
        return result.matched_count == 1

    async def request_broadcast_control(self, job_id, action: str):
        """Request a safe pause, resume or stop and return the latest job."""
        if self.broadcast_col is None or action not in {"pause", "resume", "stop"}:
            return None
        parsed_id = self._broadcast_job_id(job_id)
        if parsed_id is None:
            return None
        for _ in range(3):
            now = time.time()
            job = await self.broadcast_col.find_one({"_id": parsed_id}, {"status": 1})
            if not job:
                return None
            status = job.get("status")
            query = {"_id": parsed_id, "status": status}
            if action == "pause" and status == "pending":
                update = {
                    "$set": {"status": "paused", "paused_at": now},
                    "$unset": {"lock_token": "", "locked_until": "", "control_requested": ""},
                }
            elif action == "pause" and status == "running":
                update = {"$set": {"control_requested": "pause"}}
            elif action == "resume" and status == "paused":
                update = {
                    "$set": {"status": "pending", "due_at": now},
                    "$unset": {
                        "paused_at": "",
                        "lock_token": "",
                        "locked_until": "",
                        "control_requested": "",
                    },
                }
            elif action == "stop" and status in {"pending", "paused"}:
                update = {
                    "$set": {"status": "stopped", "finished_at": now},
                    "$unset": {"lock_token": "", "locked_until": "", "control_requested": ""},
                }
            elif action == "stop" and status == "running":
                update = {"$set": {"control_requested": "stop"}}
            else:
                return await self.broadcast_col.find_one({"_id": parsed_id})
            updated = await self.broadcast_col.find_one_and_update(
                query,
                update,
                return_document=ReturnDocument.AFTER,
            )
            if updated:
                return updated
        return await self.broadcast_col.find_one({"_id": parsed_id})


db = Database()
