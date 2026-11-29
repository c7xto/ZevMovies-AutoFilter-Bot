"""tools/secret_scan.py: detects private values and the published tree is clean.

Sample secrets are assembled at runtime so this file never contains them.
"""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("secret_scan", ROOT / "tools" / "secret_scan.py")
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

_DIGITS = "8" + "40" + "2913577"  # 10 digits, not a placeholder sequence


@pytest.mark.parametrize("text, rule", [
    (_DIGITS[:9] + ":" + "AAH" + "x1Y2" * 8, "telegram_bot_token"),
    ("mongodb+srv" + "://admin:hunter2@" + "cluster9.abcde" + ".mongodb" + ".net/", "mongodb_uri_with_credentials"),
    ("host = cluster9.abcde" + ".mongodb" + ".net", "mongodb_atlas_host"),
    ("-100" + _DIGITS, "telegram_channel_id"),
    ("ADMIN_ID=" + _DIGITS, "telegram_numeric_id"),
    ("https://t.me/" + "+" + "Qw3rTy7UiOp9AsDf", "telegram_invite_link"),
    ("API_HASH=" + "0f1e2d3c" * 4, "hex32_api_hash_or_key"),
    ("owner" + "@" + "mailhost.com", "email_address"),
    ("C:" + "\\Users\\someone\\bot", "windows_user_path"),
    ("https://brave-owl" + ".trycloudflare.com", "cloudflare_tunnel_url"),
    ("https://files" + ".catbox.moe/abc123.mp4", "hosted_media_url"),
])
def test_rules_detect_private_values(text, rule):
    findings = scan.scan_text("plugins/x.py", text)
    assert any(f": {rule}: " in finding for finding in findings), findings


@pytest.mark.parametrize("text", [
    "-100" + "1234567890",
    "ADMIN_ID=" + "111111111",
    "https://t.me/" + "+xxxx",
    "https://t.me/" + "+private-link",
    "mongodb://user:pass@" + "db.example/test",
    "Movie.Name_" + "@channel.mkv",
])
def test_placeholders_are_not_findings(text):
    assert scan.scan_text("plugins/x.py", text) == []


def test_allowlist_and_denylist():
    url = "https://brave-owl" + ".trycloudflare.com"
    assert scan.scan_text("tests/t.py", url, allowlist=[("tests/*", url)]) == []
    findings = scan.scan_text("README.md", "Join SecretHandle today", denylist=["secrethandle"])
    assert findings and "denylist" in findings[0]


def test_tracked_tree_is_clean():
    assert scan.scan_files(scan.tracked_files(), denylist=[]) == []
