from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .registry import RegistryClient, local_revision

CHUNK = 8 * 1024 * 1024
DISK_MARGIN_BYTES = 2 * 1024 * 1024 * 1024  # keep 2 GB headroom on the model volume
ACTIVE_STATES = {"queued", "downloading", "verifying", "installing"}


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
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.model_root = Path(settings.model_root)
        self.state_dir = Path(state_dir) / "downloads"
        self.on_installed = on_installed
        self._jobs: dict[str, DownloadJob] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._pause: dict[str, threading.Event] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._load()

    # ------------------------------------------------------------- persistence
    def _job_path(self, job_id: str) -> Path:
        return self.state_dir / f"{job_id}.json"

    def _persist(self, job: DownloadJob) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        path = self._job_path(job.id)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(job), ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(path)

    def _load(self) -> None:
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

    # ------------------------------------------------------------------ public
    def get(self, job_id: str) -> DownloadJob | None:
        return self._jobs.get(job_id)

    def list(self) -> list[DownloadJob]:
        return sorted(self._jobs.values(), key=lambda item: item.created_at, reverse=True)

    def active_for_model(self, model_id: str) -> DownloadJob | None:
        for job in self._jobs.values():
            if job.model_id == model_id and job.state in ACTIVE_STATES:
                return job
        return None

    def submit(self, model_id: str, revision: str = "") -> DownloadJob:
        with self._lock:
            existing = self.active_for_model(model_id)
            if existing is not None:
                return existing
            job = DownloadJob(id=uuid.uuid4().hex[:12], model_id=model_id, revision=revision)
            self._jobs[job.id] = job
            self._pause[job.id] = threading.Event()
            self._cancel[job.id] = threading.Event()
            self._persist(job)
            self._start(job.id)
            return job

    def pause(self, job_id: str) -> DownloadJob | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        self._pause[job_id].set()
        return job

    def resume(self, job_id: str) -> DownloadJob | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.state not in {"paused", "failed"}:
            return job
        self._pause[job_id].clear()
        self._cancel[job_id].clear()
        job.state = "queued"
        job.error = None
        self._persist(job)
        self._start(job_id)
        return job

    def cancel(self, job_id: str) -> DownloadJob | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        self._cancel[job_id].set()
        self._pause[job_id].clear()
        return job

    # ------------------------------------------------------------------ worker
    def _start(self, job_id: str) -> None:
        thread = self._threads.get(job_id)
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(target=self._run, args=(job_id,), daemon=True)
        self._threads[job_id] = thread
        thread.start()

    def _checkpoint(self, job: DownloadJob) -> None:
        if self._cancel[job.id].is_set():
            raise _Cancelled
        if self._pause[job.id].is_set():
            raise _Paused

    def _staging(self, job: DownloadJob) -> Path:
        path = self.model_root / ".staging" / job.model_id / job.revision
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _prepare(self, job: DownloadJob) -> None:
        self.model_root.mkdir(parents=True, exist_ok=True)
        manifest = self.registry.manifest(job.model_id, force=True)
        job.revision = str(manifest.get("revision") or job.revision)
        if not job.revision:
            raise DownloadError("registry manifest has no revision")
        remote_files = manifest.get("files") or []
        known = {item.path: item for item in job.files}
        files: list[FileProgress] = []
        for item in remote_files:
            previous = known.get(str(item.get("path")))
            files.append(FileProgress(
                path=str(item["path"]),
                size=int(item.get("size") or 0),
                sha256=str(item.get("sha256") or ""),
                executable=bool(item.get("executable")),
                downloaded=previous.downloaded if previous else 0,
                done=previous.done if previous else False,
            ))
        job.files = files
        job.total_bytes = sum(item.size for item in files)
        job.downloaded_bytes = sum(item.downloaded for item in files)

        # Files already correct locally do not need downloading again.
        target = self.model_root / job.model_id
        verified_in_target = 0
        for item in files:
            local = target / item.path
            if item.done or not local.is_file():
                continue
            if local.stat().st_size == item.size and sha256_file(local) == item.sha256:
                item.done = True
                item.downloaded = item.size
                verified_in_target += 1

        pending = [item for item in files if not item.done]
        # True when every file already matches the registry *in the target
        # directory*: the install step can then just record the revision in
        # place instead of moving directories around.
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
        part = staging / item.path
        part.parent.mkdir(parents=True, exist_ok=True)
        existing = part.stat().st_size if part.is_file() else 0
        if existing > item.size:
            part.unlink()
            existing = 0

        url = f"{self.registry.base}/models/{job.model_id}/{item.path}"
        headers = self.registry.headers()
        if existing:
            headers["Range"] = f"bytes={existing}-"

        item.downloaded = existing
        job.downloaded_bytes = sum(entry.downloaded for entry in job.files)
        job.current_file = item.path
        job.state = "downloading"
        started = time.monotonic()
        window_start, window_bytes = started, 0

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
                        now = time.monotonic()
                        if now - window_start >= 1.0:
                            job.speed_bps = window_bytes / (now - window_start)
                            remaining = job.total_bytes - job.downloaded_bytes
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
            raise DownloadError(f"sha256 mismatch for {item.path}")
        item.done = True
        self._persist(job)

    def _verify(self, job: DownloadJob) -> None:
        job.state = "verifying"
        self._persist(job)
        staging = self._staging(job)
        for item in job.files:
            self._checkpoint(job)
            path = staging / item.path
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
        target = self.model_root / job.model_id
        staging = self._staging(job)

        if job.adopted and target.is_dir():
            # Everything already matches the registry: only record the revision.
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

        # Files that are already correct in the target directory do not need
        # to be copied into staging; hard-link them so the rename is complete.
        for item in job.files:
            destination = staging / item.path
            if destination.exists():
                continue
            source = target / item.path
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
            backup = self.model_root / ".backup" / f"{job.model_id}.{int(time.time())}"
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
                path = target / item.path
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
        root = self.model_root / ".staging" / job.model_id
        shutil.rmtree(root, ignore_errors=True)

    def _run(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        job.state = "downloading"
        job.error = None
        self._persist(job)
        try:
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
        job.updated_at = time.time()
        self._persist(job)
