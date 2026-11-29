"""Scan git-tracked files for secrets and private data before publishing.

Usage (from the repository root):

    python tools/secret_scan.py            # scan every tracked file
    python tools/secret_scan.py FILE ...   # scan only these files

Exits 0 when nothing is found and 1 on findings. Reviewed false positives go
in ``tools/secret_scan_allowlist.txt`` as ``path-glob | exact matched text``.

An optional, git-ignored ``.secret_scan_denylist`` file (one term per line,
case-insensitive) adds your own private words (bot usernames, real names,
private channel names) without publishing them.
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = ROOT / "tools" / "secret_scan_allowlist.txt"
DENYLIST = ROOT / ".secret_scan_denylist"
BINARY_SUFFIXES = {".mp4", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".ico", ".pdf", ".zip"}
# Test code and synthetic UI fixtures legitimately hold numbers such as file
# sizes; only the bare 9-10 digit ID rule skips them.
NUMERIC_ID_SKIP = ("tests/*", "webapp/dev_fixtures/*")


class Rule(NamedTuple):
    name: str
    pattern: re.Pattern
    mask: bool = False


RULES = (
    Rule("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"), mask=True),
    Rule(
        "mongodb_uri_with_credentials",
        re.compile(r"mongodb(?:\+srv)?://[^\s'\"<>/@:]+:[^\s'\"<>/@]+@[^\s'\"<>/]+"),
        mask=True,
    ),
    Rule("mongodb_atlas_host", re.compile(r"\b[a-z0-9-]+\.[a-z0-9]+\.mongodb\.net\b", re.I)),
    Rule("telegram_channel_id", re.compile(r"(?<![\w])-100\d{10,}(?![\w])")),
    Rule("telegram_numeric_id", re.compile(r"(?<![\w.\-])\d{9,10}(?![\w.])")),
    Rule("telegram_invite_link", re.compile(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)")),
    Rule("hex32_api_hash_or_key", re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{32}(?![0-9a-fA-F])"), mask=True),
    Rule("jwt_bearer_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), mask=True),
    Rule("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")),
    Rule("windows_user_path", re.compile(r"(?:\b[A-Za-z]:[\\/]+|/[a-z]/)Users[\\/]+[^\\/\s'\"]+", re.I)),
    Rule("cloudflare_tunnel_url", re.compile(r"https?://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", re.I)),
    Rule("hosted_media_url", re.compile(r"https?://files\.catbox\.moe/[A-Za-z0-9]+", re.I)),
)

_SEQUENCES = ("12345678901234567890", "98765432109876543210")
_PLACEHOLDER_DOMAINS = (".example", "example.com", "example.org", ".test", ".invalid", ".localhost")
_MEDIA_SUFFIXES = (".mkv", ".mp4", ".avi", ".webm", ".srt")


def _is_placeholder_number(digits: str) -> bool:
    digits = digits.lstrip("-")
    if digits.startswith("100") and len(digits) > 12:
        digits = digits[3:]
    return len(set(digits)) == 1 or any(digits in seq for seq in _SEQUENCES)


def _is_false_positive(rule: Rule, match: re.Match) -> bool:
    text = match.group(0)
    if rule.name in {"telegram_channel_id", "telegram_numeric_id"}:
        return _is_placeholder_number(text)
    if rule.name == "telegram_invite_link":
        # Real invite hashes are 16+ random characters with capitals or digits;
        # short lowercase words (t.me/+xxxx, t.me/+private) are placeholders.
        code = match.group(1)
        return len(code) < 12 or not re.search(r"[A-Z0-9]", code)
    if rule.name == "email_address":
        domain = text.rsplit("@", 1)[1].lower()
        if domain.endswith(_MEDIA_SUFFIXES):  # "Movie_@channel.mkv" is a file name
            return True
        return any(domain.endswith(d) or d in domain for d in _PLACEHOLDER_DOMAINS)
    if rule.name == "mongodb_uri_with_credentials":
        host = text.rsplit("@", 1)[1].lower()
        return any(d in host for d in _PLACEHOLDER_DOMAINS) or host.startswith(("localhost", "127.0.0.1"))
    return False


def _mask(text: str) -> str:
    return text[:6] + "..." if len(text) > 8 else "***"


def load_allowlist(path: Path = ALLOWLIST) -> list[tuple[str, str]]:
    entries = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or " | " not in line:
                continue
            glob, text = line.split(" | ", 1)
            entries.append((glob.strip(), text.strip()))
    return entries


def load_denylist(path: Path = DENYLIST) -> list[str]:
    if not path.exists():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _allowed(rel: str, text: str, allowlist) -> bool:
    return any(fnmatch.fnmatch(rel, glob) and text == allowed for glob, allowed in allowlist)


def scan_text(rel: str, content: str, allowlist=(), denylist=()) -> list[str]:
    """Findings for one file's text as ``path:line: rule: match`` strings."""
    findings = []
    deny = [(term, re.compile(re.escape(term), re.I)) for term in denylist]
    skip_numeric = any(fnmatch.fnmatch(rel, glob) for glob in NUMERIC_ID_SKIP)
    for number, line in enumerate(content.splitlines(), 1):
        for rule in RULES:
            if rule.name == "telegram_numeric_id" and skip_numeric:
                continue
            for match in rule.pattern.finditer(line):
                text = match.group(0)
                if _is_false_positive(rule, match) or _allowed(rel, text, allowlist):
                    continue
                shown = _mask(text) if rule.mask else text
                findings.append(f"{rel}:{number}: {rule.name}: {shown}")
        for term, pattern in deny:
            if pattern.search(line) and not _allowed(rel, term, allowlist):
                findings.append(f"{rel}:{number}: denylist: {_mask(term)}")
    return findings


def tracked_files() -> list[str]:
    output = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode("utf-8")
    return [name for name in output.split("\0") if name]


def scan_files(paths, allowlist=None, denylist=None) -> list[str]:
    allowlist = load_allowlist() if allowlist is None else allowlist
    denylist = load_denylist() if denylist is None else denylist
    findings = []
    for rel in paths:
        rel = rel.replace("\\", "/")
        path = ROOT / rel
        if path == ALLOWLIST or path.suffix.lower() in BINARY_SUFFIXES or not path.is_file():
            continue
        raw = path.read_bytes()
        if b"\0" in raw:
            continue
        findings.extend(scan_text(rel, raw.decode("utf-8", "replace"), allowlist, denylist))
    return findings


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    findings = scan_files(argv or tracked_files())
    for finding in findings:
        print(finding)
    if findings:
        print(f"\n{len(findings)} finding(s). Remove them, or add reviewed false positives "
              f"to {ALLOWLIST.relative_to(ROOT).as_posix()}.")
        return 1
    print("secret scan: no findings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
