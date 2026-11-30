"""Canonical access-gate schema with one-release legacy compatibility."""

from __future__ import annotations

import hashlib


ACCESS_GATES_SCHEMA_VERSION = 1
REQUIRED_INTERVAL_SECONDS = 15 * 60
GRACE_SECONDS = 15 * 60
DEFAULT_TIMED_INTERVAL_SECONDS = 24 * 60 * 60


def _channel_id(entry):
    return entry.get("id") if isinstance(entry, dict) else entry


def _stored_link(entry):
    return entry.get("link") if isinstance(entry, dict) else None


def channel_key(channel_id) -> str:
    """One spelling per channel: '-100123' for ids, '@name' for usernames."""
    text = str(channel_id if channel_id is not None else "").strip()
    if text.lstrip("-").isdigit():
        return str(int(text))
    return "@" + text.lstrip("@").casefold() if text else ""


def gate_key(channel_id, mode: str) -> str:
    raw = f"{mode}:{str(channel_id).strip().casefold()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _normalize_gate(entry: dict, index: int = 0) -> dict | None:
    if not isinstance(entry, dict):
        return {
            "key": gate_key(f"invalid-{index}", "required"),
            "id": None,
            "label": "Invalid Access Gate",
            "link": None,
            "mode": "required",
            "interval_seconds": REQUIRED_INTERVAL_SECONDS,
            "enabled": True,
            "source": "invalid",
        }
    channel_id = entry.get("id")
    mode = str(entry.get("mode", "")).casefold()
    if mode not in {"required", "timed"}:
        channel_id = None
        mode = "required"
    interval = entry.get("interval_seconds", REQUIRED_INTERVAL_SECONDS)
    try:
        interval = int(interval)
    except (TypeError, ValueError):
        interval = REQUIRED_INTERVAL_SECONDS
    if mode == "required":
        interval = REQUIRED_INTERVAL_SECONDS
    else:
        interval = max(60, min(interval, 30 * 24 * 60 * 60))
    key = str(entry.get("key") or gate_key(channel_id or f"invalid-{index}", mode))
    source = str(entry.get("source") or "access_gates")[:32]
    return {
        "key": key,
        "id": channel_id,
        "label": str(entry.get("label") or "Access Channel")[:64],
        "link": entry.get("link"),
        "mode": mode,
        "interval_seconds": interval,
        "enabled": bool(entry.get("enabled", True)),
        "source": source,
        "join_request": _is_join_request_gate(mode, entry.get("join_request", source == "request_fsub")),
    }


def _is_join_request_gate(mode: str, flag) -> bool:
    """Request-to-join only fits timed gates: a pending request (never approved
    by the bot) counts as passed, which a required gate must not accept."""
    return mode == "timed" and bool(flag)


def legacy_access_gates(config: dict) -> list[dict]:
    """Translate old Main/Request/Two-Stage fields without changing them."""
    candidates = []
    main_entries = config.get("fsub_channels", [])
    if not isinstance(main_entries, list):
        main_entries = [None]
    for index, entry in enumerate(main_entries, 1):
        channel_id = _channel_id(entry)
        candidates.append(
            {
                "key": gate_key(channel_id or f"main-{index}", "required"),
                "id": channel_id,
                "label": f"Required Channel {index}",
                "link": _stored_link(entry),
                "mode": "required",
                "interval_seconds": REQUIRED_INTERVAL_SECONDS,
                "enabled": True,
                "source": "main_fsub",
            }
        )

    try:
        request_interval = int(config.get("req_fsub_interval_hours", 24)) * 3600
    except (TypeError, ValueError):
        request_interval = DEFAULT_TIMED_INTERVAL_SECONDS
    request_interval = max(60, min(request_interval, 30 * 24 * 60 * 60))
    request_entries = config.get("req_fsub_channels", [])
    if not isinstance(request_entries, list):
        request_entries = [None]
    for index, entry in enumerate(request_entries, 1):
        channel_id = _channel_id(entry)
        candidates.append(
            {
                "key": gate_key(channel_id or f"request-{index}", "timed"),
                "id": channel_id,
                "label": f"Timed Channel {index}",
                "link": _stored_link(entry),
                "mode": "timed",
                "interval_seconds": request_interval,
                "enabled": True,
                "source": "request_fsub",
                "join_request": True,
            }
        )

    two_stage_entries = config.get("two_stage_channels", [])
    if not isinstance(two_stage_entries, list):
        two_stage_entries = [None]
    active_two_stage = [entry for entry in two_stage_entries if entry]
    if len(active_two_stage) >= 2:
        for index, entry in enumerate(active_two_stage, 1):
            channel_id = _channel_id(entry)
            candidates.append(
                {
                    "key": gate_key(channel_id or f"two-stage-{index}", "timed"),
                    "id": channel_id,
                    "label": f"Timed Channel {index}",
                    "link": _stored_link(entry),
                    "mode": "timed",
                    "interval_seconds": 30 * 60,
                    "enabled": True,
                    "source": "two_stage",
                }
            )

    # Required is stricter than timed. If the same channel exists in both old
    # systems, keep only the required gate so users never see duplicate joins.
    by_channel = {}
    invalid = []
    for gate in candidates:
        identity = str(gate.get("id") or "").strip().casefold()
        if not identity:
            invalid.append(gate)
            continue
        current = by_channel.get(identity)
        if current is None or gate["mode"] == "required":
            by_channel[identity] = gate
    return [*by_channel.values(), *invalid]


def get_access_gates(config: dict) -> list[dict]:
    """Read canonical gates, falling back to old fields for one release."""
    raw = config.get("access_gates")
    try:
        schema_version = int(config.get("access_gates_schema_version", 0) or 0)
    except (TypeError, ValueError):
        schema_version = 0
    if isinstance(raw, list) and schema_version >= 1:
        return [gate for i, item in enumerate(raw) if (gate := _normalize_gate(item, i))["enabled"]]
    return legacy_access_gates(config)


# Version 2 = ``access_gates`` is the only store; legacy fields are ignored.
CANONICAL_SCHEMA_VERSION = 2
MAX_ACCESS_GATES = 10


def is_canonical(config: dict) -> bool:
    try:
        return int(config.get("access_gates_schema_version", 0) or 0) >= CANONICAL_SCHEMA_VERSION
    except (TypeError, ValueError):
        return False


def editable_gates(config: dict) -> list[dict]:
    """Every gate (disabled ones too) in the shape admin edits write back."""
    raw = config.get("access_gates")
    try:
        schema_version = int(config.get("access_gates_schema_version", 0) or 0)
    except (TypeError, ValueError):
        schema_version = 0
    if isinstance(raw, list) and schema_version >= 1:
        return [_normalize_gate(item, i) for i, item in enumerate(raw) if isinstance(item, dict)]
    return [_normalize_gate(item, i) for i, item in enumerate(legacy_access_gates(config))]


def new_gate(channel_id, link, title, mode: str) -> dict:
    timed = mode == "timed"
    return _normalize_gate(
        {
            "key": gate_key(channel_id, mode),
            "id": channel_id,
            "label": str(title or "Access Channel"),
            "link": link,
            "mode": mode,
            "interval_seconds": DEFAULT_TIMED_INTERVAL_SECONDS if timed else REQUIRED_INTERVAL_SECONDS,
            "enabled": True,
            "source": "access_gates",
            "join_request": timed,
        }
    )


def group_gate(group_id, channel) -> dict | None:
    """A group's own join channel (``settings.gate_channel``) as an access gate."""
    if not isinstance(channel, dict) or not channel.get("id"):
        return None
    mode = "timed" if channel.get("join_request") else "required"
    gate = new_gate(channel["id"], channel.get("link"), channel.get("title"), mode)
    return {**gate, "source": "group_gate", "group_id": group_id}


def add_gate(gates: list[dict], gate: dict) -> list[dict]:
    identity = channel_key(gate["id"])
    if any(channel_key(item.get("id")) == identity for item in gates):
        raise ValueError("That channel is already an access gate")
    if len(gates) >= MAX_ACCESS_GATES:
        raise ValueError(f"Remove a gate before adding another (maximum {MAX_ACCESS_GATES})")
    return [*gates, gate]


def toggle_gate_mode(gates: list[dict], key: str) -> list[dict]:
    """Required <-> Timed. A new key makes every user pass the new rule once."""
    updated = []
    for gate in gates:
        if gate["key"] == key:
            mode = "timed" if gate["mode"] == "required" else "required"
            gate = _normalize_gate(
                {
                    **gate,
                    "key": gate_key(gate["id"], mode),
                    "mode": mode,
                    "interval_seconds": DEFAULT_TIMED_INTERVAL_SECONDS
                    if mode == "timed"
                    else REQUIRED_INTERVAL_SECONDS,
                    "source": "access_gates",
                    "join_request": mode == "timed",
                }
            )
        updated.append(gate)
    return updated


def set_gate_interval(gates: list[dict], key: str, seconds: int) -> list[dict]:
    return [
        _normalize_gate({**gate, "interval_seconds": int(seconds)})
        if gate["key"] == key and gate["mode"] == "timed"
        else gate
        for gate in gates
    ]


def remove_gate(gates: list[dict], key: str) -> list[dict]:
    return [gate for gate in gates if gate["key"] != key]


def access_gate_health(gate: dict) -> tuple[bool, str]:
    if not gate.get("id"):
        return False, "missing channel ID"
    if gate.get("mode") not in {"required", "timed"}:
        return False, "invalid mode"
    link = gate.get("link")
    if not link and str(gate.get("id", "")).lstrip("@").lstrip("-").isdigit():
        return False, "private channel has no stored invite link"
    if link and not str(link).startswith("https://t.me/"):
        return False, "stored join link is invalid"
    return True, "configured"
