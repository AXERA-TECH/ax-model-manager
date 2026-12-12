from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings


class RegistryError(RuntimeError):
    """Raised when the internal model registry cannot be reached or parsed."""


REGISTRY_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def is_safe_registry_id(value: Any) -> bool:
    """Registry ids are HF repo / directory names, so uppercase is allowed."""

    return isinstance(value, str) and bool(REGISTRY_SAFE_ID.fullmatch(value))


def local_revision(model_dir: Path) -> str | None:
    """Return the registry revision recorded in <model_dir>/.registry.json."""

    marker = Path(model_dir) / ".registry.json"
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    revision = data.get("revision")
    return str(revision) if revision else None


@dataclass
class RegistrySnapshot:
    index: dict[str, Any] = field(default_factory=dict)
    fetched_at: float = 0.0
    from_cache: bool = False
    error: str | None = None

    @property
    def models(self) -> list[dict[str, Any]]:
        items = self.index.get("models")
        return list(items) if isinstance(items, list) else []


class RegistryClient:
    """Read-only client for the internal model zoo (index.json + manifest.json)."""

    def __init__(self, settings: Settings, cache_dir: Path | None = None) -> None:
        self.settings = settings
        self.base = settings.registry_url.rstrip("/")
        self.token = settings.registry_token
        self.ttl = max(0, settings.registry_cache_ttl_seconds)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._lock = threading.Lock()
        self._snapshot: RegistrySnapshot | None = None
        self._manifests: dict[str, tuple[float, dict[str, Any]]] = {}
        self._max_manifest_cache = 64

    # ------------------------------------------------------------------ http
    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def headers(self) -> dict[str, str]:
        """Headers for direct file downloads (no Accept constraint)."""

        headers = dict(self._headers())
        headers.pop("Accept", None)
        return headers

    def _get_json(self, path: str, timeout: float = 10.0) -> dict[str, Any]:
        url = f"{self.base}{path}"
        request = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
        except (urllib.error.URLError, OSError) as exc:
            raise RegistryError(f"registry request failed: {exc}") from exc
        except ValueError as exc:
            raise RegistryError(f"registry returned invalid JSON: {exc}") from exc
        try:
            return json.loads(payload.decode("utf-8"))
        except ValueError as exc:
            raise RegistryError(f"registry returned invalid JSON: {exc}") from exc

    # ----------------------------------------------------------------- cache
    def _cache_path(self) -> Path | None:
        return self.cache_dir / "registry-index.json" if self.cache_dir else None

    def _load_cache(self) -> dict[str, Any] | None:
        path = self._cache_path()
        if path is None or not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _store_cache(self, index: dict[str, Any]) -> None:
        path = self._cache_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        except OSError:
            return

    # ---------------------------------------------------------------- public
    @property
    def configured(self) -> bool:
        return bool(self.base)

    def index(self, force: bool = False) -> RegistrySnapshot:
        """Return the registry index, served from memory/disk cache when fresh."""

        if not self.configured:
            return RegistrySnapshot(error="registry is not configured")

        with self._lock:
            now = time.time()
            fresh = (
                self._snapshot is not None
                and not force
                and self._snapshot.error is None
                and now - self._snapshot.fetched_at < self.ttl
            )
            if fresh:
                return self._snapshot

            try:
                data = self._get_json("/index.json")
                if not isinstance(data, dict):
                    raise RegistryError("index.json must be an object")
                self._snapshot = RegistrySnapshot(index=data, fetched_at=now)
                self._store_cache(data)
            except RegistryError as exc:
                cached = self._load_cache()
                if cached is not None:
                    self._snapshot = RegistrySnapshot(
                        index=cached, fetched_at=now, from_cache=True, error=str(exc)
                    )
                else:
                    self._snapshot = RegistrySnapshot(error=str(exc))
            return self._snapshot

    def refresh(self) -> RegistrySnapshot:
        return self.index(force=True)

    def manifest(self, model_id: str, force: bool = False) -> dict[str, Any]:
        if not is_safe_registry_id(model_id):
            raise RegistryError(f"invalid model id: {model_id!r}")
        now = time.time()
        with self._lock:
            cached = self._manifests.get(model_id)
            if cached is not None and not force and (self.ttl <= 0 or now - cached[0] < self.ttl):
                return cached[1]
        data = self._get_json(f"/models/{model_id}/manifest.json", timeout=30.0)
        if not isinstance(data, dict):
            raise RegistryError("manifest.json must be an object")
        with self._lock:
            self._manifests[model_id] = (time.time(), data)
            if len(self._manifests) > self._max_manifest_cache:
                oldest_key = min(self._manifests.items(), key=lambda item: item[1][0])[0]
                self._manifests.pop(oldest_key, None)
        return data

    def entry(self, model_id: str) -> dict[str, Any] | None:
        for item in self.index().models:
            if item.get("id") == model_id:
                return item
        return None

    def info(self) -> dict[str, Any]:
        snapshot = self.index()
        return {
            "enabled": self.settings.registry_enabled,
            "configured": self.configured,
            "url": self.base,
            "reachable": snapshot.error is None,
            "error": snapshot.error,
            "from_cache": snapshot.from_cache,
            "fetched_at": snapshot.fetched_at,
            "model_count": len(snapshot.models),
            "generated_at": snapshot.index.get("generated_at"),
        }


def compare_models(
    registry: RegistryClient,
    local_models: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge registry entries with locally installed packages.

    Status values:
      installed      local revision matches the registry
      outdated       local revision differs from the registry
      untracked      package exists locally but was not installed from the registry
      not_installed  only in the registry
      local_only     only on the board
    """

    snapshot = registry.index()
    rows: list[dict[str, Any]] = []

    def folder_of(item: dict[str, Any]) -> str:
        relative = item.get("relative_directory")
        if relative:
            return str(relative)
        return Path(str(item.get("directory") or item.get("path") or "")).name

    # Registry ids are directory names (HF repo names), while local records carry
    # the manifest id (which may be a slug). Match on the folder name instead.
    local_by_folder = {folder_of(item): item for item in local_models}

    for entry in snapshot.models:
        model_id = str(entry.get("id"))
        local = local_by_folder.get(model_id)
        local_rev = None
        if local is not None:
            local_rev = local_revision(Path(str(local.get("directory") or "")))
        if local is None:
            status = "not_installed"
        elif local_rev is None:
            status = "untracked"
        elif local_rev == entry.get("revision"):
            status = "installed"
        else:
            status = "outdated"
        rows.append({
            "id": model_id,
            "name": entry.get("summary") or model_id,
            "revision": entry.get("revision"),
            "size_bytes": int(entry.get("size_bytes") or 0),
            "updated_at": entry.get("updated_at"),
            "capabilities": list(entry.get("capabilities") or []),
            "status": status,
            "local_revision": local_rev,
            "local_path": local.get("directory") if local else None,
            "local_id": local.get("id") if local else None,
        })

    for model_id, local in local_by_folder.items():
        if any(row["id"] == model_id for row in rows):
            continue
        rows.append({
            "id": model_id,
            "name": local.get("name") or model_id,
            "revision": None,
            "size_bytes": int(local.get("size_bytes") or 0),
            "updated_at": None,
            "capabilities": list(local.get("capabilities") or []),
            "status": "local_only",
            "local_revision": local_revision(Path(str(local.get("directory") or ""))),
            "local_path": local.get("directory"),
            "local_id": local.get("id"),
        })

    order = {"outdated": 0, "not_installed": 1, "installed": 2, "untracked": 3, "local_only": 4}
    rows.sort(key=lambda item: (order.get(item["status"], 9), item["id"]))
    return rows
