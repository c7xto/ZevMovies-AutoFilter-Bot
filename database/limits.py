"""Fixed caps and intervals used by the database layer."""




MAX_DUPLICATE_GROUPS = 100
# Upper bound for a user search's counted/listed matches; beyond it the
# results header shows "1000+" instead of an exact (slow) count.
SEARCH_COUNT_CAP = 1000
MAX_DUPLICATE_IDS_PER_GROUP = 1000
_DUPLICATE_HASH_BYTES = 12
_VERIFIED_CLEANUP_BATCH_SIZE = 2000
MAX_NOTIFICATION_OUTBOX_JOBS = 5000
MAX_CONFIG_BACKUP_KEYS = 50
MAX_CONFIG_BACKUP_DEPTH = 4

# Fixed per-user re-verification window for the Two-Stage Verification gate
# (database.get_two_stage_due / mark_two_stage_verified below). Deliberately
# a hardcoded constant rather than an admin-configurable field like
# req_fsub_interval_hours — the product requirement is specifically a fixed
# 30-minute window, not a tunable one.
TWO_STAGE_VERIFY_INTERVAL = 1800
