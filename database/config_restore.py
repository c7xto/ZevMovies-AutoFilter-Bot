"""Config backup redaction and restore validation."""

import re
from database.limits import MAX_CONFIG_BACKUP_DEPTH, MAX_CONFIG_BACKUP_KEYS


_RESTORABLE_CONFIG_TYPES = {
    "start_media": str,
    "welcome_text": str,
    "auto_delete_time": int,
    "maintenance_mode": bool,
    "maintenance_message": str,
    "file_caption_template": str,
    "protect_content": bool,
    "update_channel": str,
    "main_group": str,
    "group_whitelist_mode": str,
    "req_fsub_interval_hours": int,
}
PRIVATE_INVITE_REDACTION = "[REDACTED_PRIVATE_INVITE]"
_PRIVATE_INVITE_RE = re.compile(
    r"(?i)(?:(?:https?://)?(?:t|telegram)\.me/(?:\+|joinchat/)|"
    r"tg://join\?invite=)[^\s\"'<>]+"
)


def redact_private_invites(value):
    """Recursively redact Telegram bearer invite URLs from export data."""
    if isinstance(value, str):
        return _PRIVATE_INVITE_RE.sub(PRIVATE_INVITE_REDACTION, value)
    if isinstance(value, dict):
        return {key: redact_private_invites(child) for key, child in value.items()}
    if isinstance(value, list):
        return [redact_private_invites(child) for child in value]
    if isinstance(value, tuple):
        return tuple(redact_private_invites(child) for child in value)
    return value


def validate_config_restore(data: object) -> dict:
    """Validate an untrusted config backup and return its restorable subset."""
    if type(data) is not dict:
        raise ValueError("backup root must be a JSON object")

    key_count = 0

    def _check_shape(value, depth=0):
        nonlocal key_count
        if depth > MAX_CONFIG_BACKUP_DEPTH:
            raise ValueError("backup nesting is too deep")
        if isinstance(value, dict):
            key_count += len(value)
            if key_count > MAX_CONFIG_BACKUP_KEYS:
                raise ValueError("backup contains too many keys")
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ValueError("backup keys must be strings")
                _check_shape(child, depth + 1)
        elif isinstance(value, list):
            if len(value) > MAX_CONFIG_BACKUP_KEYS:
                raise ValueError("backup array is too large")
            for child in value:
                _check_shape(child, depth + 1)

    _check_shape(data)
    safe_data = {}
    for key, expected_type in _RESTORABLE_CONFIG_TYPES.items():
        if key not in data:
            continue
        value = data[key]
        if type(value) is not expected_type:
            raise ValueError(f"{key} has an invalid type")
        if isinstance(value, str) and PRIVATE_INVITE_REDACTION in value:
            continue
        safe_data[key] = value

    if "auto_delete_time" in safe_data and not 60 <= safe_data["auto_delete_time"] <= 86400:
        raise ValueError("auto_delete_time must be between 60 and 86400")
    if "req_fsub_interval_hours" in safe_data and not 1 <= safe_data["req_fsub_interval_hours"] <= 720:
        raise ValueError("req_fsub_interval_hours must be between 1 and 720")
    if safe_data.get("group_whitelist_mode") not in (None, "whitelist", "blacklist"):
        raise ValueError("group_whitelist_mode must be whitelist or blacklist")

    string_limits = {
        "start_media": 512,
        "welcome_text": 4096,
        "maintenance_message": 4096,
        "file_caption_template": 4096,
        "update_channel": 512,
        "main_group": 512,
        "group_whitelist_mode": 16,
    }
    for key, limit in string_limits.items():
        if key in safe_data and len(safe_data[key]) > limit:
            raise ValueError(f"{key} exceeds its {limit}-character limit")
    return safe_data
