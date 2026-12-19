"""Offline privacy contract guard blocking personal paths, real email domains, and local config identifiers."""
from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import tomllib
from typing import Any
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".local", "data", "dist", ".venv", "runtime", ".build", "build", "__pycache__"}
BINARY_SUFFIXES = {".exe", ".ico", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".pyc", ".woff", ".woff2", ".ttf", ".pdf", ".docx"}
ALLOWED_EMAIL_DOMAINS = frozenset({
    "example.com",
    "example.org",
    "example.net",
    "example.edu",
    "example.invalid",
    "university.edu",
})
HOME_PATH_RE = re.compile(r"(?:/Users/[A-Za-z0-9_.-]+|[A-Za-z]:\\+Users\\+[A-Za-z0-9_.-]+)")
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
SENSITIVE_KEY_RE = re.compile(
    r"(?:password|token|email|username|orcid_login|manuscript|author_name|display_name)",
    re.IGNORECASE,
)
FALLBACK_KV_RE = re.compile(
    r"""([A-Za-z0-9_]*(?:password|token|email|username|orcid_login|manuscript)[A-Za-z0-9_]*)\s*=\s*["']([^"'\r\n]{4,})["']""",
    re.IGNORECASE,
)
PLACEHOLDER_VAL_RE = re.compile(
    r"^(?:<[^>]+>|YOUR_[A-Z0-9_]+|REPLACE_ME[A-Z0-9_]*|CHANGE_ME[A-Z0-9_]*|EXAMPLE[-_A-Z0-9]*)$"
)
NEUTRAL_ACCOUNT_NAME_RE = re.compile(
    r"^(?:账号\s*\d+|默认账号|测试账号|Author(?:\s+\d+)?|Account(?:\s*[-_]?\s*\d+)?)$",
    re.IGNORECASE,
)
PERSONAL_NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+$")


def _git_tracked_paths(root: Path) -> list[str] | None:
    if not (root / ".git").exists():
        return None
    kw: dict[str, Any] = {
        "cwd": str(root),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kw["start_new_session"] = True
    proc = subprocess.Popen(["git", "ls-files"], **kw)
    try:
        out, _ = proc.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return None
    return out.splitlines() if proc.returncode == 0 else None


def iter_repo_text_files(root: Path) -> list[Path]:
    tracked = _git_tracked_paths(root)
    if tracked is not None:
        candidates = [root / rel for rel in sorted(tracked)]
    else:
        candidates = sorted(p for p in root.rglob("*") if not (set(p.relative_to(root).parts) & SKIP_DIRS))
    return [
        p for p in candidates
        if p.is_file()
        and p.name != "config.toml"
        and p.suffix.lower() not in BINARY_SUFFIXES
    ]


def _collect_toml_string_values(node: Any) -> set[str]:
    vals: set[str] = set()
    if isinstance(node, dict):
        for v in node.values():
            vals.update(_collect_toml_string_values(v))
    elif isinstance(node, list):
        for item in node:
            vals.update(_collect_toml_string_values(item))
    elif isinstance(node, str) and node.strip():
        vals.add(node.strip())
    return vals


def _is_placeholder_literal(val: str, example_vals: set[str]) -> bool:
    if len(val) < 4 or val in example_vals or PLACEHOLDER_VAL_RE.match(val):
        return True
    lowered = val.lower()
    if lowered.startswith(("your_", "example", "env:", "$", "replace_me", "0000-0000-0000-")):
        return True
    if "@" in val:
        domain = val.rsplit("@", 1)[-1].lower()
        if domain in ALLOWED_EMAIL_DOMAINS:
            return True
    return False


def _walk_private_toml_nodes(node: Any, example_vals: set[str], out: list[tuple[str, str]], parent_key: str = "") -> None:
    if isinstance(node, dict):
        for key, val in node.items():
            key_str = str(key)
            if isinstance(val, str):
                cleaned = val.strip()
                if not cleaned or _is_placeholder_literal(cleaned, example_vals):
                    continue
                if SENSITIVE_KEY_RE.search(key_str):
                    out.append((key_str, cleaned))
                elif key_str == "name" and parent_key == "accounts":
                    if not NEUTRAL_ACCOUNT_NAME_RE.match(cleaned) and PERSONAL_NAME_RE.match(cleaned):
                        out.append(("accounts.name", cleaned))
            elif isinstance(val, (dict, list)):
                _walk_private_toml_nodes(val, example_vals, out, parent_key=key_str)
    elif isinstance(node, list):
        for item in node:
            _walk_private_toml_nodes(item, example_vals, out, parent_key=parent_key)


def load_local_private_literals(root: Path) -> list[tuple[str, str]]:
    cfg_path = root / "config.toml"
    if not cfg_path.is_file():
        return []
    example_vals: set[str] = set()
    example_path = root / "config.example.toml"
    if example_path.is_file():
        try:
            example_vals = _collect_toml_string_values(tomllib.loads(example_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    raw = cfg_path.read_text(encoding="utf-8", errors="ignore")
    found: list[tuple[str, str]] = []
    try:
        doc = tomllib.loads(raw)
        _walk_private_toml_nodes(doc, example_vals, found)
    except Exception:
        for key, raw_val in FALLBACK_KV_RE.findall(raw):
            val = raw_val.strip()
            if not _is_placeholder_literal(val, example_vals):
                found.append((key, val))
    deduped: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for pair in found:
        if pair not in seen:
            seen.add(pair)
            deduped.append(pair)
    return deduped


def scan_text_for_privacy_violations(rel_path: str, text: str, private_literals: list[tuple[str, str]] = ()) -> list[str]:
    violations: list[str] = []
    for m in HOME_PATH_RE.finditer(text):
        violations.append(f"{rel_path}: local user path literal {m.group(0)!r}")
    for m in EMAIL_RE.finditer(text):
        domain = m.group(1).lower()
        if domain not in ALLOWED_EMAIL_DOMAINS:
            violations.append(f"{rel_path}: non-synthetic email domain {domain!r}")
    for key, secret in private_literals:
        if secret in text:
            violations.append(f"{rel_path}: matched local config.toml private field {key!r} (len={len(secret)})")
    return violations


class PrivacyHygieneTests(unittest.TestCase):
    def test_scanner_catches_implanted_violations(self) -> None:
        mac_prefix = "/" + "Users" + "/alice/Projects/demo"
        win_prefix = "C:\\" + "Users" + "\\Bob\\Desk"
        non_allow_email = "scholar" + "@" + "institute-sample.ac.uk"
        ok_email = "ok@example.edu"
        ui_email = "ui@university.edu"
        sample = f"Workdir: {mac_prefix} and {win_prefix}\nContact: {non_allow_email} and {ok_email} and {ui_email}\nNumber: PRIV-26-9999\n"
        hits = scan_text_for_privacy_violations("synthetic.txt", sample, [("manuscript", "PRIV-26-9999")])
        self.assertEqual(len(hits), 4, hits)

    def test_repository_tracked_files_contain_zero_pii_or_local_paths(self) -> None:
        private_literals = load_local_private_literals(REPO_ROOT)
        files = iter_repo_text_files(REPO_ROOT)
        self.assertGreaterEqual(len(files), 15)
        all_violations: list[str] = []
        for path in files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            content = path.read_text(encoding="utf-8", errors="replace")
            all_violations.extend(scan_text_for_privacy_violations(rel, content, private_literals))
        self.assertEqual(all_violations, [])


if __name__ == "__main__":
    unittest.main()
