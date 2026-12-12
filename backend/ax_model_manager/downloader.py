from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .registry import RegistryClient, is_safe_registry_id, local_revision

CHUNK = 8 * 1024 * 1024
DISK_MARGIN_BYTES = 2 * 1024 * 1024 * 1024  # keep 2 GB headroom on the model volume
ACTIVE_STATES = {"queued", "downloading", "verifying", "installing"}
TERMINAL_STATES = {"done", "failed", "cancelled"}


def _validate_safe_id(value: str, label: str) -> str:
    if not is_safe_registry_id(value) or value in {".", ".."}:
        raise DownloadError(f"invalid {label}: {value!r}")
    return value


def _safe_subpath(base: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative or "\x00" in relative:
        raise DownloadError(f"invalid file path in manifest: {relative!r}")
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        raise DownloadError(f"unsafe file path in manifest: {relative!r}")
    base_resolved = base.resolve(strict=False)
    target = (base_resolved / rel).resolve(strict=False)
    if target == base_resolved or base_resolved not in target.parents:
        raise DownloadError(f"file path escapes base directory: {relative!r}")
    return target


class DownloadError(RuntimeError):
    pass


class _Paused(Exception):
    pass


class _Cancelled(Exception):
    pass


@dataclass
class FileProgress:
    path: str
    size: int
    sha256: str
    executable: bool = False
    downloaded: int = 0
    done: bool = False


@dataclass
class DownloadJob:
    id: str
    model_id: str
    revision: str = ""
    state: str = "queued"
    total_bytes: int = 0
    downloaded_bytes: int = 0
    current_file: str | None = None
    speed_bps: float = 0.0
    eta_seconds: float | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    files: list[FileProgress] = field(default_factory=list)
    adopted: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "job_id": self.id,
            "model": self.model_id,
            "revision": self.revision,
            "state": self.state,
            "total_bytes": self.total_bytes,
            "downloaded_bytes": self.downloaded_bytes,
            "current_file": self.current_file,
            "speed_bps": round(self.speed_bps, 1),
            "eta_seconds": round(self.eta_seconds, 1) if self.eta_seconds else None,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "files": [asdict(item) for item in self.files],
        }


def sha256_file(path: Path, chunk: int = CHUNK) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


class DownloadEngine:
    """Resumable downloader + atomic installer for the internal model registry."""

    def __init__(
        self,
        settings: Settings,
        registry: RegistryClient,
        state_dir: Path,
        on_installed: Any = None,
        max_jobs: int = 100,
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.model_root = Path(settings.model_root)
        self.state_dir = Path(state_dir) / "downloads"
        self.on_installed = on_installed
        self._max_jobs = max(10, int(max_jobs))
        self._jobs: dict[str, DownloadJob] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._pause: dict[str, threading.Event] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._semaphore = threading.Semaphore(max(1, int(settings.download_max_concurrency)))
        self._load()

    def update_settings(self, settings: Settings) -> None:
        with self._lock:
            self.settings = settings
            self.model_root = Path(settings.model_root)
            self._semaphore = threading.Semaphore(max(1, int(settings.download_max_concurrency)))

    def has_active_jobs(self) -> bool:
        with self._lock:
            return any(job.state in ACTIVE_STATES for job in self._jobs.values())

    # ------------------------------------------------------------- persistence
    def _job_path(self, job_id: str) -> Path:
        return self.state_dir / f"{job_id}.json"

    def _persist_locked(self, job: DownloadJob) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        path = self._job_path(job.id)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(job), ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(path)

    def _persist(self, job: DownloadJob) -> None:
        with self._lock:
            self._persist_locked(job)

    def _prune_locked(self) -> None:
        terminal = sorted(
            (job for job in self._jobs.values() if job.state in TERMINAL_STATES),
            key=lambda item: item.updated_at,
        )
        excess = len(terminal) - self._max_jobs
        if excess <= 0:
            return
        for job in terminal[:excess]:
            thread = self._threads.get(job.id)
            if thread is not None and thread.is_alive():
                continue
            self._jobs.pop(job.id, None)
            self._threads.pop(job.id, None)
            self._pause.pop(job.id, None)
            self._cancel.pop(job.id, None)
            try:
                self._job_path(job.id).unlink(missing_ok=True)
            except OSError:
                pass

    def _load(self) -> None:
        if not self.state_dir.is_dir():
            return
        for path in sorted(self.state_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                files = [FileProgress(**item) for item in data.pop("files", [])]
                job = DownloadJob(**data, files=files)
            except (OSError, ValueError, TypeError):
                continue
            if job.state in ACTIVE_STATES:
                job.state = "paused"
                job.error = "service restarted; resume to continue"
            self._jobs[job.id] = job
            self._pause[job.id] = threading.Event()
            self._cancel[job.id] = threading.Event()
        self._prune_locked()

    # ------------------------------------------------------------------ public
    def get(self, job_id: str) -> DownloadJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> list[DownloadJob]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda item: item.created_at, reverse=True)

    def _active_for_model_locked(self, model_id: str, exclude_job_id: str | None = None) -> DownloadJob | None:
        for job in self._jobs.values():
            if job.id == exclude_job_id:
                continue
            if job.model_id == model_id and job.state in ACTIVE_STATES:
                return job
        return None

    def active_for_model(self, model_id: str) -> DownloadJob | None:
        with self._lock:
            return self._active_for_model_locked(model_id)

    def submit(self, model_id: str, revision: str = "") -> DownloadJob:
        _validate_safe_id(model_id, "model_id")
        if revision:
            _validate_safe_id(revision, "revision")
        with self._lock:
            existing = self._active_for_model_locked(model_id)
            if existing is not None:
                return existing
            job = DownloadJob(id=uuid.uuid4().hex[:12], model_id=model_id, revision=revision)
            self._jobs[job.id] = job
            self._pause[job.id] = threading.Event()
            self._cancel[job.id] = threading.Event()
            self._persist_locked(job)
            self._prune_locked()
            self._start_locked(job.id)
            return job

    def pause(self, job_id: str) -> DownloadJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job_id in self._pause:
                self._pause[job_id].set()
            return job

    def resume(self, job_id: str) -> DownloadJob | None:
        prior_thread: threading.Thread | None = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.state not in {"paused", "failed"}:
                return job
            other = self._active_for_model_locked(job.model_id, exclude_job_id=job_id)
            if other is not None:
                return other
            prior_thread = self._threads.get(job_id)
        if prior_thread is not None and prior_thread.is_alive():
            prior_thread.join(timeout=2.0)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state not in {"paused", "failed"}:
                return job
            self._pause.setdefault(job_id, threading.Event()).clear()
            self._cancel.setdefault(job_id, threading.Event()).clear()
            job.state = "queued"
            job.error = None
            job.updated_at = time.time()
            self._persist_locked(job)
            self._start_locked(job_id)
            return job

    def cancel(self, job_id: str) -> DownloadJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            self._cancel.setdefault(job_id, threading.Event()).set()
            self._pause.setdefault(job_id, threading.Event()).clear()
            thread = self._threads.get(job_id)
            running = thread is not None and thread.is_alive()
            if not running and job.state in {"queued", "paused", "failed"}:
                job.state = "cancelled"
                job.current_file = None
                job.speed_bps = 0.0
                job.eta_seconds = None
                job.updated_at = time.time()
                self._cleanup_staging(job)
                self._persist_locked(job)
            return job

    # ------------------------------------------------------------------ worker
    def _start_locked(self, job_id: str) -> None:
        thread = self._threads.get(job_id)
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(target=self._run, args=(job_id,), daemon=True)
        self._threads[job_id] = thread
        thread.start()

    def _checkpoint(self, job: DownloadJob) -> None:
        cancel_ev = self._cancel.get(job.id)
        pause_ev = self._pause.get(job.id)
        if cancel_ev is not None and cancel_ev.is_set():
            raise _Cancelled
        if pause_ev is not None and pause_ev.is_set():
            raise _Paused

    def _staging(self, job: DownloadJob) -> Path:
        _validate_safe_id(job.model_id, "model_id")
        _validate_safe_id(job.revision, "revision")
        base = self.model_root / ".staging"
        path = _safe_subpath(base, f"{job.model_id}/{job.revision}")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _prepare(self, job: DownloadJob) -> None:
        _validate_safe_id(job.model_id, "model_id")
        self.model_root.mkdir(parents=True, exist_ok=True)
        manifest = self.registry.manifest(job.model_id, force=True)
        revision = str(manifest.get("revision") or job.revision)
        if not revision:
            raise DownloadError("registry manifest has no revision")
        _validate_safe_id(revision, "revision")
        job.revision = revision

        remote_files = manifest.get("files") or []
        known = {item.path: item for item in job.files}
        target = _safe_subpath(self.model_root, job.model_id)
        staging_preview = _safe_subpath(self.model_root / ".staging", f"{job.model_id}/{job.revision}")
        files: list[FileProgress] = []
        for item in remote_files:
            rel_path = str(item.get("path") or "")
            _safe_subpath(staging_preview, rel_path)
            _safe_subpath(target, rel_path)
            size = int(item.get("size") or 0)
            sha256 = str(item.get("sha256") or "")
            previous = known.get(rel_path)
            same_file = (
                previous is not None
                and previous.size == size
                and previous.sha256 == sha256
            )
            files.append(FileProgress(
                path=rel_path,
                size=size,
                sha256=sha256,
                executable=bool(item.get("executable")),
                downloaded=previous.downloaded if same_file else 0,
                done=previous.done if same_file else False,
            ))
        job.files = files
        job.total_bytes = sum(item.size for item in files)
        job.downloaded_bytes = sum(item.downloaded for item in files)

        # Files already correct locally do not need downloading again.
        verified_in_target = 0
        for item in files:
            local = _safe_subpath(target, item.path)
            if item.done or not local.is_file():
                continue
            if local.stat().st_size == item.size and sha256_file(local) == item.sha256:
                item.done = True
                item.downloaded = item.size
                verified_in_target += 1

        pending = [item for item in files if not item.done]
        job.adopted = target.is_dir() and bool(files) and verified_in_target == len(files)
        needed = sum(max(0, item.size - item.downloaded) for item in pending)
        free = shutil.disk_usage(self.model_root).free
        if needed + DISK_MARGIN_BYTES > free:
            raise DownloadError(
                f"not enough disk space: need {needed / 1e9:.2f} GB, "
                f"available {free / 1e9:.2f} GB"
            )
        job.downloaded_bytes = sum(item.downloaded for item in files)
        self._persist(job)

    def _download_file(self, job: DownloadJob, item: FileProgress) -> None:
        """Download one file with retries; every attempt resumes from the .part file."""

        attempts = 5
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                self._download_once(job, item)
                return
            except (_Paused, _Cancelled):
                raise
            except DownloadError as exc:
                last_error = exc
                if attempt >= attempts:
                    break
                time.sleep(min(2 ** attempt, 15))
        raise DownloadError(f"{item.path}: {last_error} (after {attempts} attempts)")

    def _download_once(self, job: DownloadJob, item: FileProgress) -> None:
        staging = self._staging(job)
        part = _safe_subpath(staging, item.path)
        part.parent.mkdir(parents=True, exist_ok=True)
        existing = part.stat().st_size if part.is_file() else 0
        if existing > item.size:
            part.unlink()
            existing = 0
        elif existing == item.size and item.size > 0:
            # Already fully written in staging; verify directly instead of issuing Range=N- (HTTP 416).
            if not item.sha256 or sha256_file(part) == item.sha256:
                item.downloaded = item.size
                item.done = True
                job.downloaded_bytes = sum(entry.downloaded for entry in job.files)
                self._persist(job)
                return
            part.unlink()
            existing = 0

        encoded_path = urllib.parse.quote(item.path, safe="/")
        url = f"{self.registry.base}/models/{urllib.parse.quote(job.model_id, safe='')}/{encoded_path}"
        headers = self.registry.headers()
        if existing:
            headers["Range"] = f"bytes={existing}-"

        item.downloaded = existing
        job.downloaded_bytes = sum(entry.downloaded for entry in job.files)
        job.current_file = item.path
        job.state = "downloading"
        started = time.monotonic()
        window_start, window_bytes = started, 0
        speed_limit_bps = max(0, int(self.settings.download_speed_limit_mbps)) * 1024 * 1024 / 8.0
        throttle_start = started
        throttle_bytes = 0

        request = urllib.request.Request(url, headers=headers)
        try:
            response = urllib.request.urlopen(request, timeout=300)
        except urllib.error.HTTPError as exc:
            raise DownloadError(f"HTTP {exc.code} for {item.path}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise DownloadError(f"download failed for {item.path}: {exc}") from exc

        try:
            with response:
                if response.status not in (200, 206):
                    raise DownloadError(f"HTTP {response.status} for {item.path}")
                append = existing > 0 and response.status == 206
                if existing and not append:
                    item.downloaded = 0
                    job.downloaded_bytes = sum(entry.downloaded for entry in job.files)
                mode = "ab" if append else "wb"
                with part.open(mode) as handle:
                    for chunk in iter(lambda: response.read(CHUNK), b""):
                        if not chunk:
                            continue
                        self._checkpoint(job)
                        handle.write(chunk)
                        item.downloaded += len(chunk)
                        job.downloaded_bytes += len(chunk)
                        window_bytes += len(chunk)
                        throttle_bytes += len(chunk)
                        now = time.monotonic()
                        if speed_limit_bps > 0:
                            expected = throttle_bytes / speed_limit_bps
                            elapsed = now - throttle_start
                            if expected > elapsed:
                                time.sleep(min(expected - elapsed, 1.0))
                                now = time.monotonic()
                        if now - window_start >= 1.0:
                            job.speed_bps = window_bytes / (now - window_start)
                            remaining = max(0, job.total_bytes - job.downloaded_bytes)
                            job.eta_seconds = remaining / job.speed_bps if job.speed_bps else None
                            window_start, window_bytes = now, 0
                            job.updated_at = time.time()
                            self._persist(job)
        except (_Paused, _Cancelled):
            raise
        except (urllib.error.URLError, OSError) as exc:
            raise DownloadError(f"download interrupted for {item.path}: {exc}") from exc
        job.speed_bps = 0.0
        job.updated_at = time.time()
        self._persist(job)

        if item.downloaded != item.size:
            raise DownloadError(
                f"incomplete download for {item.path}: {item.downloaded}/{item.size}"
            )
        if item.sha256 and sha256_file(part) != item.sha256:
            part.unlink()
            item.downloaded = 0
            job.downloaded_bytes = sum(entry.downloaded for entry in job.files)
            raise DownloadError(f"sha256 mismatch for {item.path}")
        item.done = True
        self._persist(job)

    def _verify(self, job: DownloadJob) -> None:
        job.state = "verifying"
        self._persist(job)
        staging = self._staging(job)
        for item in job.files:
            self._checkpoint(job)
            path = _safe_subpath(staging, item.path)
            if not path.is_file():
                # file may already be correct in the target directory
                continue
            if path.stat().st_size != item.size:
                raise DownloadError(f"size mismatch for {item.path}")
            if item.sha256 and sha256_file(path) != item.sha256:
                raise DownloadError(f"sha256 mismatch for {item.path}")

    def _install(self, job: DownloadJob) -> None:
        job.state = "installing"
        self._persist(job)
        target = _safe_subpath(self.model_root, job.model_id)
        staging = self._staging(job)

        if job.adopted and target.is_dir():
            self._write_marker(job, target)
            self._cleanup_staging(job)
            job.state = "done"
            job.current_file = None
            job.speed_bps = 0.0
            job.eta_seconds = None
            if self.on_installed is not None:
                try:
                    self.on_installed(job.model_id)
                except Exception:  # noqa: BLE001
                    pass
            return

        for item in job.files:
            destination = _safe_subpath(staging, item.path)
            if destination.exists():
                continue
            source = _safe_subpath(target, item.path)
            if source.is_file() and source.stat().st_size == item.size:
                destination.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(source, destination)
                except OSError:
                    shutil.copy2(source, destination)
            else:
                raise DownloadError(f"missing file after download: {item.path}")

        backup: Path | None = None
        if target.exists():
            backup = _safe_subpath(
                self.model_root / ".backup", f"{job.model_id}.{int(time.time())}"
            )
            backup.parent.mkdir(parents=True, exist_ok=True)
            if backup.exists():
                shutil.rmtree(backup)
            os.replace(target, backup)
        try:
            os.replace(staging, target)
        except OSError:
            if backup is not None and not target.exists():
                os.replace(backup, target)
            raise

        for item in job.files:
            if item.executable:
                path = _safe_subpath(target, item.path)
                if path.is_file():
                    path.chmod(0o755)

        self._write_marker(job, target)

        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        self._cleanup_staging(job)
        if self.on_installed is not None:
            try:
                self.on_installed(job.model_id)
            except Exception:  # noqa: BLE001 - UI refresh must not break the job
                pass

    def _write_marker(self, job: DownloadJob, target: Path) -> None:
        marker = {
            "schema_version": 1,
            "registry_id": "axera-internal",
            "registry_url": self.registry.base,
            "revision": job.revision,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "files": [
                {"path": item.path, "size": item.size, "sha256": item.sha256}
                for item in job.files
            ],
        }
        (target / ".registry.json").write_text(
            json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def _cleanup_staging(self, job: DownloadJob) -> None:
        if not is_safe_registry_id(job.model_id) or job.model_id in {".", ".."}:
            return
        root = _safe_subpath(self.model_root / ".staging", job.model_id)
        shutil.rmtree(root, ignore_errors=True)

    def _run(self, job_id: str) -> None:
        job = self.get(job_id)
        if job is None:
            return
        sem = self._semaphore
        with sem:
            try:
                self._checkpoint(job)
                job.state = "downloading"
                job.error = None
                self._persist(job)
                self._prepare(job)
                for item in job.files:
                    if item.done:
                        continue
                    self._checkpoint(job)
                    self._download_file(job, item)
                self._verify(job)
                self._install(job)
                job.state = "done"
                job.current_file = None
                job.speed_bps = 0.0
                job.eta_seconds = None
            except _Paused:
                job.state = "paused"
                job.current_file = None
                job.speed_bps = 0.0
            except _Cancelled:
                job.state = "cancelled"
                job.current_file = None
                job.speed_bps = 0.0
                self._cleanup_staging(job)
            except Exception as exc:  # noqa: BLE001 - surfaced to the API
                job.state = "failed"
                job.error = str(exc)
                job.current_file = None
                job.speed_bps = 0.0
            finally:
                with self._lock:
                    job.updated_at = time.time()
                    self._persist_locked(job)
                    self._threads.pop(job_id, None)
                    if job.state in TERMINAL_STATES:
                        self._pause.pop(job_id, None)
                        self._cancel.pop(job_id, None)
                    self._prune_locked()
