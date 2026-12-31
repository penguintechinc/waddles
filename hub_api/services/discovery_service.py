"""Superadmin software repository discovery & service registry service (`019`, `020`).

Security posture:
  - Repository URLs are validated with `url_guard.validate_url()` (SSRF protection).
  - Repository auth payloads are AES-256-GCM encrypted via
    `platform_integrations_crypto.encrypt_token()` (AAD-bound to the repo URL); fails closed with
    503 when `CREDENTIAL_ENCRYPTION_KEY` is missing. Decrypted secrets are never returned or logged.
  - Automated dependency scanning hits only the hardcoded `https://api.github.com` endpoint for
    GitHub repositories and parses real manifests (`package.json`, `requirements.txt`,
    `Cargo.toml`, `go.mod`). Non-GitHub providers record an honest error status instead of
    fabricating dependencies.
  - Service health probes validate `http`/`https` schemes, forbid URL userinfo and link-local/
    cloud-metadata targets, disable redirects, and record real HTTP status/latency into
    `services` and `service_events`.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import re
import time
import tomllib
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from services.errors import ApiError, bad_request, conflict, not_found
from services.platform_integrations_crypto import (
    PlatformCredentialCryptoError,
    PlatformCredentialKeyError,
)
from services.provider_connections.vault import SEAL_AAD, open_secret, seal_secret
from services.schema import bind_discovery_tables
from services.url_guard import SSRFError, validate_url

logger = logging.getLogger(__name__)

_VALID_PROVIDERS = frozenset({"github", "gitlab", "bitbucket", "azure"})
_VALID_CATEGORIES = frozenset(
    {"infrastructure", "core", "triggers", "actions", "processing", "admin"}
)
_VALID_PROTOCOLS = frozenset({"http", "https"})
_GITHUB_API_BASE = "https://api.github.com"
_GITHUB_MANIFESTS = ("package.json", "requirements.txt", "Cargo.toml", "go.mod")
_PROBE_TIMEOUT_SECONDS = 3.0
_MAX_RECENT_EVENTS = 10


def _iso(value: Any) -> str | None:
    return value.isoformat() if value else None


def _repo_aad(url: str) -> bytes:
    return f"software_repo:{url}".encode()


def _encrypt_auth(auth: dict[str, Any] | None, url: str) -> str | None:
    if not auth:
        return None
    try:
        return seal_secret(json.dumps(auth), aad=_repo_aad(url))
    except PlatformCredentialKeyError as exc:
        logger.error("software_repo_encryption_key_missing error_type=%s", type(exc).__name__)
        raise ApiError(
            "Credential encryption key is not configured", 503, "ENCRYPTION_KEY_MISSING"
        ) from exc


def _decrypt_auth(encrypted: str | None, url: str) -> dict[str, Any] | None:
    if not encrypted:
        return None
    try:
        raw = open_secret(encrypted, aad=_repo_aad(url), seal_version=SEAL_AAD)
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (PlatformCredentialCryptoError, ValueError):
        logger.error("software_repo_auth_decrypt_failed")
        return None


def _serialize_dep(row: Any) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "repositoryId": int(row.repository_id),
        "name": row.name,
        "version": row.version,
        "type": row.type,
        "file_path": row.file_path,
        "is_dev": bool(row.is_dev),
        "license": row.license,
    }


def _serialize_repo(row: Any, deps: list[Any] | None = None) -> dict[str, Any]:
    dep_rows = deps or []
    return {
        "id": int(row.id),
        "provider": row.provider,
        "url": row.url,
        "name": row.name,
        "branch": row.branch or "main",
        "auto_scan": bool(row.auto_scan),
        "scan_interval_hours": int(row.scan_interval_hours or 24),
        "has_auth": bool(row.auth_encrypted),
        "status": row.status or "pending",
        "last_scanned": _iso(row.last_scanned),
        "error_message": row.error_message,
        "dependency_count": len(dep_rows),
        "dependencies": [_serialize_dep(d) for d in dep_rows],
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _serialize_service(row: Any) -> dict[str, Any]:
    deps = list(row.dependencies or []) if isinstance(row.dependencies, list) else []
    env = dict(row.environment or {}) if isinstance(row.environment, dict) else {}
    events = list(row.recent_events or []) if isinstance(row.recent_events, list) else []
    return {
        "id": int(row.id),
        "name": row.name,
        "description": row.description,
        "category": row.category,
        "url": row.url,
        "port": row.port,
        "protocol": row.protocol or "http",
        "healthEndpoint": row.health_endpoint,
        "status": row.status or "unknown",
        "responseTime": row.response_time,
        "uptime": float(row.uptime) if row.uptime is not None else None,
        "version": row.version,
        "lastChecked": _iso(row.last_checked),
        "dependencies": deps,
        "environment": env,
        "recentEvents": events,
        "isActive": bool(row.is_active),
        "createdAt": _iso(row.created_at),
        "updatedAt": _iso(row.updated_at),
    }


def _parse_github_coords(url: str) -> tuple[str, str] | None:
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() != "github.com":
        return None
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        return None
    owner = parts[0]
    repo = parts[1].removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", owner):
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", repo):
        return None
    return owner, repo


def _parse_package_json(text: str, file_path: str) -> list[dict[str, Any]]:
    data = json.loads(text)
    if not isinstance(data, dict):
        return []
    out: list[dict[str, Any]] = []
    for section, is_dev in (("dependencies", False), ("devDependencies", True)):
        mapping = data.get(section)
        if isinstance(mapping, dict):
            for name, version in mapping.items():
                out.append(
                    {
                        "name": str(name)[:255],
                        "version": str(version)[:100] if version is not None else None,
                        "type": "npm",
                        "file_path": file_path,
                        "is_dev": is_dev,
                    }
                )
    return out


def _parse_requirements_txt(text: str, file_path: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        match = re.match(
            r"^([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*(?:==|>=|<=|~=|!=|>|<)?\s*([^\s;,]+)?", line
        )
        if match:
            out.append(
                {
                    "name": match.group(1)[:255],
                    "version": match.group(2)[:100] if match.group(2) else None,
                    "type": "pip",
                    "file_path": file_path,
                    "is_dev": False,
                }
            )
    return out


def _parse_cargo_toml(text: str, file_path: str) -> list[dict[str, Any]]:
    data = tomllib.loads(text)
    out: list[dict[str, Any]] = []
    for section, is_dev in (("dependencies", False), ("dev-dependencies", True)):
        mapping = data.get(section)
        if isinstance(mapping, dict):
            for name, spec in mapping.items():
                version = (
                    spec
                    if isinstance(spec, str)
                    else (spec.get("version") if isinstance(spec, dict) else None)
                )
                out.append(
                    {
                        "name": str(name)[:255],
                        "version": str(version)[:100] if version is not None else None,
                        "type": "cargo",
                        "file_path": file_path,
                        "is_dev": is_dev,
                    }
                )
    return out


def _parse_go_mod(text: str, file_path: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    in_require = False
    for raw_line in text.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if line == "require (":
            in_require = True
            continue
        if in_require and line == ")":
            in_require = False
            continue
        target = (
            line.removeprefix("require ").strip()
            if line.startswith("require ")
            else (line if in_require else "")
        )
        if not target:
            continue
        parts = target.split()
        if len(parts) >= 2:
            out.append(
                {
                    "name": parts[0][:255],
                    "version": parts[1][:100],
                    "type": "go",
                    "file_path": file_path,
                    "is_dev": False,
                }
            )
    return out


_PARSERS = {
    "package.json": _parse_package_json,
    "requirements.txt": _parse_requirements_txt,
    "Cargo.toml": _parse_cargo_toml,
    "go.mod": _parse_go_mod,
}


def _validate_probe_url(raw_url: str, protocol: str, health_endpoint: str | None) -> str:
    if protocol not in _VALID_PROTOCOLS:
        raise bad_request("protocol must be 'http' or 'https'")
    candidate = raw_url.strip()
    if not candidate:
        raise bad_request("url is required")
    if "://" not in candidate:
        candidate = f"{protocol}://{candidate}"
    parsed = urlparse(candidate)
    if parsed.scheme not in _VALID_PROTOCOLS or not parsed.hostname:
        raise bad_request("Service URL must use http or https with a valid hostname")
    if parsed.username or parsed.password:
        raise bad_request("Service URL must not embed credentials")
    host = parsed.hostname
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_link_local or ip.is_multicast or ip.is_unspecified):
        raise bad_request("Service URL host is not permitted")
    endpoint = (health_endpoint or "/health").strip()
    if endpoint and (not endpoint.startswith("/") or "://" in endpoint or ".." in endpoint):
        raise bad_request("healthEndpoint must be a relative path starting with '/'")
    return candidate.rstrip("/") + (endpoint or "")


# ---------------------------------------------------------------------------
# Software repositories
# ---------------------------------------------------------------------------


async def list_repositories(async_dal: Any, dal: Any) -> list[dict[str, Any]]:
    """List all tracked repositories with their discovered dependencies."""
    bind_discovery_tables(dal)
    repos = await async_dal.select_async(
        dal(dal.software_repositories.id > 0), orderby=~dal.software_repositories.created_at
    )
    deps_rows = await async_dal.select_async(dal(dal.software_dependencies.id > 0))
    by_repo: dict[int, list[Any]] = {}
    for dep in deps_rows:
        by_repo.setdefault(int(dep.repository_id), []).append(dep)
    return [_serialize_repo(r, by_repo.get(int(r.id))) for r in repos]


async def get_repository(async_dal: Any, dal: Any, *, repo_id: int) -> dict[str, Any]:
    """Return one repository and its discovered dependencies."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.software_repositories.id == repo_id))
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Repository not found")
    deps = await async_dal.select_async(dal(dal.software_dependencies.repository_id == repo_id))
    return _serialize_repo(row, list(deps))


async def get_repository_dependencies(
    async_dal: Any, dal: Any, *, repo_id: int
) -> list[dict[str, Any]]:
    """Return discovered dependencies for one repository."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.software_repositories.id == repo_id))
    if not rows:
        raise not_found("Repository not found")
    deps = await async_dal.select_async(dal(dal.software_dependencies.repository_id == repo_id))
    return [_serialize_dep(d) for d in deps]


async def add_repository(async_dal: Any, dal: Any, *, payload: dict[str, Any]) -> dict[str, Any]:
    """Register a git repository (SSRF-checked URL, encrypted auth payload)."""
    bind_discovery_tables(dal)
    provider = str(payload.get("provider") or "github").strip().lower()
    if provider not in _VALID_PROVIDERS:
        raise bad_request("Unsupported git provider")
    url = str(payload.get("url") or "").strip()
    if not url:
        raise bad_request("Repository URL is required")
    try:
        validate_url(url)
    except SSRFError as exc:
        raise bad_request(f"Invalid repository URL: {exc}") from exc

    existing = await async_dal.select_async(dal(dal.software_repositories.url == url))
    if existing:
        raise conflict("Repository URL is already registered")

    name = str(
        payload.get("name") or url.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]
    ).strip()
    branch = str(payload.get("branch") or "main").strip()[:100]
    auto_scan = bool(payload.get("auto_scan", True))
    try:
        interval = max(1, min(720, int(payload.get("scan_interval_hours") or 24)))
    except (TypeError, ValueError) as exc:
        raise bad_request("Invalid scan_interval_hours") from exc
    auth = payload.get("auth") if isinstance(payload.get("auth"), dict) else None
    auth_encrypted = _encrypt_auth(auth, url)
    now = datetime.now(UTC)
    new_id = await async_dal.insert_async(
        dal.software_repositories,
        provider=provider,
        url=url,
        name=name[:255],
        branch=branch,
        auto_scan=auto_scan,
        scan_interval_hours=interval,
        auth_encrypted=auth_encrypted,
        status="pending",
        created_at=now,
        updated_at=now,
    )
    return await get_repository(async_dal, dal, repo_id=int(new_id))


async def update_repository(
    async_dal: Any, dal: Any, *, repo_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    """Update repository metadata (rotating encrypted auth only if supplied)."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.software_repositories.id == repo_id))
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Repository not found")
    updates: dict[str, Any] = {"updated_at": datetime.now(UTC)}
    if "name" in payload and str(payload["name"]).strip():
        updates["name"] = str(payload["name"]).strip()[:255]
    if "branch" in payload and str(payload["branch"]).strip():
        updates["branch"] = str(payload["branch"]).strip()[:100]
    if "auto_scan" in payload:
        updates["auto_scan"] = bool(payload["auto_scan"])
    if "scan_interval_hours" in payload:
        try:
            updates["scan_interval_hours"] = max(1, min(720, int(payload["scan_interval_hours"])))
        except (TypeError, ValueError) as exc:
            raise bad_request("Invalid scan_interval_hours") from exc
    if "auth" in payload:
        auth = payload["auth"] if isinstance(payload["auth"], dict) else None
        updates["auth_encrypted"] = _encrypt_auth(auth, str(row.url))
    await async_dal.update_async(dal.software_repositories.id == repo_id, **updates)
    return await get_repository(async_dal, dal, repo_id=repo_id)


async def delete_repository(async_dal: Any, dal: Any, *, repo_id: int) -> None:
    """Delete a repository and its discovered dependencies."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.software_repositories.id == repo_id))
    if not rows:
        raise not_found("Repository not found")
    await async_dal.delete_async(dal.software_dependencies.repository_id == repo_id)
    await async_dal.delete_async(dal.software_repositories.id == repo_id)


async def scan_repository(async_dal: Any, dal: Any, *, repo_id: int) -> dict[str, Any]:
    """Scan a GitHub repository's root manifests via `api.github.com` and persist results."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.software_repositories.id == repo_id))
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Repository not found")

    now = datetime.now(UTC)
    if row.provider != "github":
        await async_dal.update_async(
            dal.software_repositories.id == repo_id,
            status="error",
            last_scanned=now,
            error_message="Automated scanning is currently supported for GitHub repositories only",
            updated_at=now,
        )
        return await get_repository(async_dal, dal, repo_id=repo_id)

    coords = _parse_github_coords(str(row.url))
    if coords is None:
        await async_dal.update_async(
            dal.software_repositories.id == repo_id,
            status="error",
            last_scanned=now,
            error_message="Repository URL is not a valid github.com repository URL",
            updated_at=now,
        )
        return await get_repository(async_dal, dal, repo_id=repo_id)

    owner, repo = coords
    auth = _decrypt_auth(row.auth_encrypted, str(row.url))
    token = auth.get("access_token") if auth else None
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Waddles-SoftwareDiscovery/1.0",
    }
    if isinstance(token, str) and token:
        headers["Authorization"] = f"Bearer {token}"

    discovered: dict[tuple[str, str], dict[str, Any]] = {}
    branch = str(row.branch or "main")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for manifest in _GITHUB_MANIFESTS:
                resp = await client.get(
                    f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{manifest}",
                    params={"ref": branch},
                    headers=headers,
                )
                if resp.status_code == 404:
                    continue
                if not resp.is_success:
                    raise ApiError(
                        f"GitHub API returned HTTP {resp.status_code}", 502, "SCAN_ERROR"
                    )
                body = resp.json()
                encoded = body.get("content") if isinstance(body, dict) else None
                if not isinstance(encoded, str):
                    continue
                decoded = base64.b64decode(encoded).decode("utf-8", errors="replace")
                for dep in _PARSERS[manifest](decoded, manifest):
                    discovered[(dep["name"], dep["type"])] = dep
    except (httpx.HTTPError, ApiError, ValueError, tomllib.TOMLDecodeError) as exc:
        err_msg = str(exc)
        if isinstance(token, str) and token:
            err_msg = err_msg.replace(token, "****")
        await async_dal.update_async(
            dal.software_repositories.id == repo_id,
            status="error",
            last_scanned=now,
            error_message=err_msg[:500],
            updated_at=now,
        )
        return await get_repository(async_dal, dal, repo_id=repo_id)

    await async_dal.delete_async(dal.software_dependencies.repository_id == repo_id)
    for dep in discovered.values():
        await async_dal.insert_async(
            dal.software_dependencies,
            repository_id=repo_id,
            name=dep["name"],
            version=dep["version"],
            type=dep["type"],
            file_path=dep["file_path"],
            is_dev=bool(dep["is_dev"]),
            license=None,
            created_at=now,
        )
    await async_dal.update_async(
        dal.software_repositories.id == repo_id,
        status="active",
        last_scanned=now,
        error_message=None,
        updated_at=now,
    )
    return await get_repository(async_dal, dal, repo_id=repo_id)


async def test_repository_connection(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and probe a repository URL (SSRF-guarded)."""
    url = str(payload.get("url") or "").strip()
    if not url:
        raise bad_request("Repository URL is required")
    try:
        validate_url(url)
    except SSRFError as exc:
        raise bad_request(f"Invalid repository URL: {exc}") from exc
    coords = _parse_github_coords(url)
    if coords is None:
        return {
            "ok": False,
            "statusCode": 0,
            "message": "Only GitHub connection tests are supported",
        }
    owner, repo = coords
    auth = payload.get("auth") if isinstance(payload.get("auth"), dict) else None
    token = auth.get("access_token") if auth else None
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Waddles-SoftwareDiscovery/1.0",
    }
    if isinstance(token, str) and token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{_GITHUB_API_BASE}/repos/{owner}/{repo}", headers=headers)
    except httpx.HTTPError as exc:
        raise ApiError(
            f"Connection test failed: {type(exc).__name__}", 502, "CONNECTION_ERROR"
        ) from exc
    return {
        "ok": resp.is_success,
        "statusCode": resp.status_code,
        "message": "Repository reachable"
        if resp.is_success
        else f"GitHub returned HTTP {resp.status_code}",
    }


# ---------------------------------------------------------------------------
# Service discovery registry
# ---------------------------------------------------------------------------


async def list_services(async_dal: Any, dal: Any) -> list[dict[str, Any]]:
    """List registered services ordered by category and name."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(
        dal(dal.services.id > 0), orderby=dal.services.category | dal.services.name
    )
    return [_serialize_service(r) for r in rows]


async def get_service(async_dal: Any, dal: Any, *, service_id: int) -> dict[str, Any]:
    """Fetch a single registered service."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.services.id == service_id))
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Service not found")
    return _serialize_service(row)


async def add_service(async_dal: Any, dal: Any, *, payload: dict[str, Any]) -> dict[str, Any]:
    """Register a microservice in `services`."""
    bind_discovery_tables(dal)
    name = str(payload.get("name") or "").strip()
    if not name:
        raise bad_request("name is required")
    category = str(payload.get("category") or "core").strip().lower()
    if category not in _VALID_CATEGORIES:
        raise bad_request("Invalid service category")
    protocol = str(payload.get("protocol") or "http").strip().lower()
    url = str(payload.get("url") or "").strip()
    health_endpoint = str(
        payload.get("healthEndpoint") or payload.get("health_endpoint") or "/health"
    )
    _validate_probe_url(url, protocol, health_endpoint)

    existing = await async_dal.select_async(dal(dal.services.name == name))
    if existing:
        raise conflict("A service with this name already exists")

    raw_port = payload.get("port")
    port = int(raw_port) if raw_port not in (None, "") else None
    now = datetime.now(UTC)
    new_id = await async_dal.insert_async(
        dal.services,
        name=name[:255],
        description=(str(payload.get("description") or "").strip() or None),
        category=category,
        url=url[:500],
        port=port,
        protocol=protocol,
        health_endpoint=health_endpoint[:255],
        status="unknown",
        dependencies=payload.get("dependencies")
        if isinstance(payload.get("dependencies"), list)
        else [],
        environment=payload.get("environment")
        if isinstance(payload.get("environment"), dict)
        else {},
        recent_events=[],
        is_active=bool(payload.get("isActive", True)),
        created_at=now,
        updated_at=now,
    )
    return await get_service(async_dal, dal, service_id=int(new_id))


async def update_service(
    async_dal: Any, dal: Any, *, service_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    """Update a registered service."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.services.id == service_id))
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Service not found")
    protocol = str(payload.get("protocol") or row.protocol or "http").strip().lower()
    url = str(payload.get("url") or row.url)
    health_endpoint = str(
        payload.get(
            "healthEndpoint", payload.get("health_endpoint", row.health_endpoint or "/health")
        )
    )
    _validate_probe_url(url, protocol, health_endpoint)
    updates: dict[str, Any] = {
        "protocol": protocol,
        "url": url[:500],
        "health_endpoint": health_endpoint[:255],
        "updated_at": datetime.now(UTC),
    }
    if "name" in payload and str(payload["name"]).strip():
        updates["name"] = str(payload["name"]).strip()[:255]
    if "description" in payload:
        updates["description"] = str(payload["description"] or "").strip() or None
    if "category" in payload:
        cat = str(payload["category"]).strip().lower()
        if cat not in _VALID_CATEGORIES:
            raise bad_request("Invalid service category")
        updates["category"] = cat
    if "port" in payload:
        updates["port"] = int(payload["port"]) if payload["port"] not in (None, "") else None
    if "dependencies" in payload and isinstance(payload["dependencies"], list):
        updates["dependencies"] = payload["dependencies"]
    if "environment" in payload and isinstance(payload["environment"], dict):
        updates["environment"] = payload["environment"]
    if "isActive" in payload:
        updates["is_active"] = bool(payload["isActive"])
    await async_dal.update_async(dal.services.id == service_id, **updates)
    return await get_service(async_dal, dal, service_id=service_id)


async def delete_service(async_dal: Any, dal: Any, *, service_id: int) -> None:
    """Delete a registered service and its event history."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.services.id == service_id))
    if not rows:
        raise not_found("Service not found")
    await async_dal.delete_async(dal.service_events.service_id == service_id)
    await async_dal.delete_async(dal.services.id == service_id)


async def refresh_service(async_dal: Any, dal: Any, *, service_id: int) -> dict[str, Any]:
    """Probe a service's health endpoint and persist status, latency, and event log."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(dal(dal.services.id == service_id))
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Service not found")

    now = datetime.now(UTC)
    probe_url = _validate_probe_url(str(row.url), str(row.protocol or "http"), row.health_endpoint)
    t0 = time.monotonic()
    event_type = "info"
    meta: dict[str, Any]
    try:
        async with httpx.AsyncClient(
            timeout=_PROBE_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            resp = await client.get(probe_url)
        elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
        if 200 <= resp.status_code < 300:
            status = "healthy"
            message = f"Health check OK (HTTP {resp.status_code})"
        elif resp.status_code < 500:
            status = "degraded"
            event_type = "warning"
            message = f"Health check returned HTTP {resp.status_code}"
        else:
            status = "unhealthy"
            event_type = "error"
            message = f"Health check failed (HTTP {resp.status_code})"
        meta = {"httpStatus": resp.status_code, "responseTimeMs": elapsed_ms}
    except httpx.HTTPError as exc:
        elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
        status = "unhealthy"
        event_type = "error"
        message = f"Health probe unreachable ({type(exc).__name__})"
        meta = {"errorType": type(exc).__name__, "responseTimeMs": elapsed_ms}

    recent = list(row.recent_events or []) if isinstance(row.recent_events, list) else []
    recent.insert(0, {"type": event_type, "message": message, "timestamp": now.isoformat()})
    recent = recent[:_MAX_RECENT_EVENTS]

    await async_dal.insert_async(
        dal.service_events,
        service_id=service_id,
        event_type=event_type,
        message=message,
        metadata=meta,
        created_at=now,
    )
    await async_dal.update_async(
        dal.services.id == service_id,
        status=status,
        response_time=elapsed_ms,
        last_checked=now,
        recent_events=recent,
        updated_at=now,
    )
    return await get_service(async_dal, dal, service_id=service_id)


async def refresh_all_services(async_dal: Any, dal: Any) -> dict[str, Any]:
    """Probe every active service and return the updated list with summary counts."""
    bind_discovery_tables(dal)
    rows = await async_dal.select_async(
        dal(dal.services.is_active == True),  # noqa: E712
        orderby=dal.services.category | dal.services.name,
    )
    results = [await refresh_service(async_dal, dal, service_id=int(r.id)) for r in rows]
    return {
        "services": results,
        "refreshed": len(results),
        "healthy": sum(1 for s in results if s["status"] == "healthy"),
        "degraded": sum(1 for s in results if s["status"] == "degraded"),
        "unhealthy": sum(1 for s in results if s["status"] == "unhealthy"),
    }
