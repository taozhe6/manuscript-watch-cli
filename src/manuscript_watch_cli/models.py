"""Domain models, semantic exit codes, and typed exceptions."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import IntEnum
import hashlib
import re
from typing import Any
from urllib.parse import urlsplit


class ExitCode(IntEnum):
    OK = 0
    USAGE_OR_CONFIG = 1
    CHANGED = 2
    AUTH_FAILED = 3
    NETWORK_OR_PARSE = 4


class MWatchError(RuntimeError):
    """Base error with an associated CLI exit code."""

    exit_code: ExitCode = ExitCode.NETWORK_OR_PARSE


class ConfigError(MWatchError):
    exit_code = ExitCode.USAGE_OR_CONFIG


class AuthenticationError(MWatchError):
    exit_code = ExitCode.AUTH_FAILED


class ProviderFetchError(MWatchError):
    exit_code = ExitCode.NETWORK_OR_PARSE


def sanitize_token(text: str, max_length: int = 80) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "", text)
    cleaned = re.sub(r"\s+", "-", cleaned.strip())
    trimmed = cleaned[:max_length].strip()
    if not trimmed or set(trimmed) == {"."}:
        return "untitled"
    return trimmed


def redact_sensitive_text(message: str, secrets: tuple[str, ...] | list[str] = ()) -> str:
    redacted = re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[REDACTED]", message or "")
    for secret in secrets:
        if secret and len(secret) >= 3:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def verify_https_host(
    url: str,
    allowed_hosts: set[str] | tuple[str, ...] | list[str],
    *,
    context: str = "request",
) -> None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    allowed = {h.lower() for h in allowed_hosts if h}
    if (
        parsed.scheme.lower() != "https"
        or not host
        or host not in allowed
        or parsed.username
        or parsed.password
    ):
        raise ProviderFetchError(
            f"Refusing {context} to untrusted or non-HTTPS endpoint "
            f"({parsed.scheme or 'missing'}://{host or 'unknown'})."
        )


def install_same_host_redirect_guard(
    session: Any,
    allowed_hosts: set[str] | tuple[str, ...] | list[str],
) -> None:
    from urllib.parse import urljoin

    allowed = tuple(dict.fromkeys(h.lower() for h in allowed_hosts if h))

    def _guard_response(resp: Any, *args: Any, **kwargs: Any) -> None:
        if getattr(resp, "url", ""):
            verify_https_host(resp.url, allowed, context="response")
        headers = getattr(resp, "headers", None) or {}
        location = headers.get("Location") or headers.get("location")
        if getattr(resp, "is_redirect", False) and location:
            target_url = urljoin(resp.url, location)
            verify_https_host(target_url, allowed, context="redirect")

    hooks = getattr(session, "hooks", None)
    if isinstance(hooks, dict):
        hooks.setdefault("response", []).append(_guard_response)


def _normalize_journal_slug(raw: str) -> str:
    token = raw.strip()
    if token.startswith(("https://", "http://")):
        parsed = urlsplit(token)
        host = (parsed.hostname or "").lower()
        msubmit = re.fullmatch(r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.msubmit\.net", host)
        if msubmit:
            return f"ejp-{msubmit.group(1)}"
        jama = re.fullmatch(r"manuscripts\.(jama(?:[a-z0-9-]{0,57}[a-z0-9])?)\.com", host)
        if jama:
            return f"ejp-{jama.group(1)}"
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if host in ("submit.elsevier.com", "submit.editorialmanager.com"):
            raise ConfigError(
                f"Elsevier Submission portal ({host}) requires browser SSO; "
                f"use browser-backed manuscript-watch or Manuscript Desk instead: {raw!r}"
            )
        if host == "mc.manuscriptcentral.com" and parts:
            site = parts[0].lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", site):
                raise ConfigError(f"Invalid ScholarOne journal site: {raw!r}")
            return f"s1-{site}"
        if host in ("www.editorialmanager.com", "editorialmanager.com") and parts:
            token = parts[0]
        else:
            raise ConfigError(f"Unsupported journal URL: {raw!r}")
    slug = token.strip("/").lower()
    if not slug or not slug.replace("-", "").replace("_", "").isalnum():
        raise ConfigError(f"Invalid journal code: {raw!r}")
    return slug


@dataclass(frozen=True)
class TargetAccount:
    journal: str
    name: str
    username: str
    secret: str
    provider: str = "editorial_manager"
    account_id: str = ""
    enabled: bool = True
    include_coauthored: bool = False

    @property
    def journal_slug(self) -> str:
        return _normalize_journal_slug(self.journal)

    @property
    def effective_id(self) -> str:
        return self.account_id.strip() or f"{self.journal_slug}:{self.username}"

    def public_summary(self) -> dict[str, Any]:
        return {
            "id": self.effective_id,
            "provider": self.provider,
            "journal": self.journal_slug,
            "name": self.name,
            "username": self.username,
            "enabled": self.enabled,
            "include_coauthored": self.include_coauthored,
        }


@dataclass(frozen=True)
class ManuscriptSnapshot:
    provider: str
    journal: str
    journal_name: str
    username: str
    category: str
    manuscript_number: str
    title: str
    initial_date_submitted: str
    status_date: str
    status: str
    docid: str = ""
    guid: str = ""
    stage_history: tuple[tuple[str, str], ...] = ()
    letters: tuple[dict[str, Any], ...] = ()

    @property
    def stable_id(self) -> str:
        if self.manuscript_number.strip():
            return sanitize_token(self.manuscript_number.strip(), max_length=48)
        if self.docid.strip():
            return f"docid_{sanitize_token(self.docid.strip(), max_length=24)}"
        if self.guid.strip():
            return f"guid_{sanitize_token(self.guid.strip(), max_length=24)}"
        digest = hashlib.sha1(self.title.encode("utf-8")).hexdigest()[:10]
        return f"hash_{digest}"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("letters", None)
        data["stable_id"] = self.stable_id
        data["stage_history"] = [
            {"status": status, "status_date": status_date}
            for status, status_date in self.stage_history
        ]
        return data


@dataclass(frozen=True)
class TransitionResult:
    change: str  # 'created' | 'updated' | 'unchanged'
    snapshot: ManuscriptSnapshot
    previous_status: str
    previous_status_date: str
    checked_at: str
    history_path: str
    letters_path: str = ""
    new_letters: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "change": self.change,
            "checked_at": self.checked_at,
            "previous_status": self.previous_status,
            "previous_status_date": self.previous_status_date,
            "history_path": self.history_path,
            "letters_path": self.letters_path,
            "new_letters_count": len(self.new_letters),
            **self.snapshot.to_dict(),
        }
        if self.new_letters:
            payload["new_letters"] = [
                {
                    "date": item.get("date", ""),
                    "subject": item.get("subject", ""),
                    "label": item.get("label", ""),
                    "body": item.get("body", ""),
                }
                for item in self.new_letters
            ]
        return payload
