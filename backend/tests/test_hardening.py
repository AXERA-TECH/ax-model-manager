from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from ax_model_manager.app import create_app
from ax_model_manager.config import Settings
from ax_model_manager.downloader import DownloadEngine, DownloadError, _safe_subpath
from ax_model_manager.jobs import Job, JobStore
from ax_model_manager.process import ProcessSpec, SystemdRunManager
from ax_model_manager.registry import RegistryClient, RegistryError
from ax_model_manager.scanner import scan_models


def test_safe_subpath_rejects_traversal(tmp_path: Path) -> None:
    assert _safe_subpath(tmp_path, "sub/file.bin") == (tmp_path / "sub/file.bin").resolve()
    for bad in ("../escape", "/etc/passwd", "a/../../b", "", "bad\x00name"):
        with pytest.raises(DownloadError):
            _safe_subpath(tmp_path, bad)


def test_download_engine_rejects_bad_ids_and_traversal(tmp_path: Path) -> None:
    settings = Settings(
        model_root=tmp_path / "models",
        data_dir=tmp_path / "data",
        registry_url="http://127.0.0.1:19999",
    )
    registry = RegistryClient(settings)
    engine = DownloadEngine(settings, registry, settings.data_dir)
    with pytest.raises(DownloadError):
        engine.submit("../evil")
    with pytest.raises(DownloadError):
        engine.submit("good-model", revision="../bad")


def test_download_control_endpoints_require_control(tmp_path: Path) -> None:
    model_root = tmp_path / "models"
    model_root.mkdir()
    settings = Settings(
        model_root=model_root,
        data_dir=tmp_path / "data",
        read_only=True,
        enable_control=False,
        process_backend="none",
    )
    app = create_app(settings)
    client = TestClient(app)
    for action in ("pause", "resume", "cancel"):
        resp = client.post(f"/api/v1/downloads/nonexistent/{action}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "control endpoints are disabled"


def test_scanner_handles_malformed_manifest_types_without_crashing(tmp_path: Path) -> None:
    model_root = tmp_path / "models"
    bad_dir = model_root / "broken-model"
    bad_dir.mkdir(parents=True)
    (bad_dir / "model.json").write_text(
        json.dumps({"id": "broken", "name": "Broken", "profiles": None, "api": "openai", "capabilities": 123}),
        encoding="utf-8",
    )
    records = scan_models(model_root)
    assert len(records) == 1
    assert records[0]["id"] == "broken"
    assert records[0]["valid"] is False
    assert records[0]["profiles"] == []
    assert records[0]["api_type"] is None


def test_startup_with_process_backend_none_and_persisted_active_job(tmp_path: Path) -> None:
    model_root = tmp_path / "models"
    model_root.mkdir()
    data_dir = tmp_path / "data"
    store = JobStore(data_dir)
    job = store.create("start", "demo-model", "running")
    store.update(job, runtime_id="ax-model-demo", pid=999999, port=18080)

    settings = Settings(
        model_root=model_root,
        data_dir=data_dir,
        read_only=True,
        enable_control=False,
        process_backend="none",
    )
    app = create_app(settings)
    client = TestClient(app)
    resp = client.get("/api/v1/dashboard")
    assert resp.status_code == 200


def test_job_store_prunes_finished_jobs_and_caps_events(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "data", max_jobs=10, max_events_per_job=12)
    active = store.create("start", "active-model", "running")
    for i in range(25):
        store.event(active, f"evt-{i}")
    assert len(active.events) == 12
    assert active.events[-1]["message"] == "evt-24"

    for i in range(18):
        store.create("stop", f"m-{i}", "stopped")

    all_jobs = store.list()
    assert any(j.id == active.id for j in all_jobs)
    finished = [j for j in all_jobs if j.state == "stopped"]
    assert len(finished) == 10
    assert len(list((tmp_path / "data" / "jobs").glob("*.json"))) == 11


def test_download_cancel_on_paused_and_update_settings(tmp_path: Path) -> None:
    root1 = tmp_path / "models1"
    root2 = tmp_path / "models2"
    root1.mkdir()
    root2.mkdir()
    settings = Settings(model_root=root1, data_dir=tmp_path / "data", registry_url="http://127.0.0.1:19999")
    registry = RegistryClient(settings)
    engine = DownloadEngine(settings, registry, settings.data_dir)

    # Seed a paused job and staging dir, then cancel synchronously.
    from ax_model_manager.downloader import DownloadJob
    job = DownloadJob(id="paused123", model_id="demo-model", revision="rev1", state="paused")
    staging = root1 / ".staging" / "demo-model" / "rev1"
    staging.mkdir(parents=True)
    (staging / "a.bin").write_bytes(b"123")
    with engine._lock:
        engine._jobs[job.id] = job
        engine._persist_locked(job)

    cancelled = engine.cancel(job.id)
    assert cancelled is not None
    assert cancelled.state == "cancelled"
    assert not (root1 / ".staging" / "demo-model").exists()

    # update_settings updates model_root
    new_settings = Settings(model_root=root2, data_dir=tmp_path / "data", registry_url="http://127.0.0.1:19999")
    engine.update_settings(new_settings)
    assert engine.model_root == root2


def test_download_existing_full_file_avoids_416(tmp_path: Path) -> None:
    root = tmp_path / "models"
    root.mkdir()
    settings = Settings(model_root=root, data_dir=tmp_path / "data", registry_url="http://127.0.0.1:19999")
    registry = RegistryClient(settings)
    engine = DownloadEngine(settings, registry, settings.data_dir)

    from ax_model_manager.downloader import DownloadJob, FileProgress
    content = b"already-downloaded-content"
    digest = hashlib.sha256(content).hexdigest()
    item = FileProgress(path="weights.bin", size=len(content), sha256=digest)
    job = DownloadJob(id="j1", model_id="demo", revision="r1", files=[item], total_bytes=len(content))
    staging = root / ".staging" / "demo" / "r1"
    staging.mkdir(parents=True)
    (staging / "weights.bin").write_bytes(content)

    with patch("urllib.request.urlopen", side_effect=AssertionError("should not fetch")):
        engine._download_once(job, item)
    assert item.done is True
    assert item.downloaded == len(content)


def test_registry_manifest_validation_and_cache_cap(tmp_path: Path) -> None:
    settings = Settings(
        model_root=tmp_path / "models",
        data_dir=tmp_path / "data",
        registry_url="http://127.0.0.1:19999",
        registry_cache_ttl_seconds=60,
    )
    client = RegistryClient(settings, cache_dir=tmp_path / "cache")
    with pytest.raises(RegistryError):
        client.manifest("../escape")

    client._max_manifest_cache = 3
    with patch.object(client, "_get_json", side_effect=lambda p, timeout=30.0: {"path": p}):
        for i in range(5):
            client.manifest(f"model-{i}")
    assert len(client._manifests) == 3


def test_systemd_run_includes_double_dash_separator(tmp_path: Path) -> None:
    mgr = SystemdRunManager()
    spec = ProcessSpec(
        argv=("/bin/true", "--port", "18080"),
        cwd=tmp_path,
        log_path=tmp_path / "out.log",
        runtime_id="ax-model-test",
    )
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return MagicMock(stdout="1234\n", returncode=0)

    with patch("subprocess.run", side_effect=fake_run):
        handle = mgr.start(spec)
    assert handle.pid == 1234
    assert "--" in seen[0]
    sep_idx = seen[0].index("--")
    assert seen[0][sep_idx + 1 :] == ["/bin/true", "--port", "18080"]


def test_rotate_logs_keeps_active_log_if_gzip_fails(tmp_path: Path) -> None:
    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
    sys.path.insert(0, str(scripts_dir))
    try:
        import rotate_logs
        log_file = tmp_path / "job.log"
        log_file.write_text("important log line\n" * 20, encoding="utf-8")
        with patch("gzip.open", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                rotate_logs.rotate_directory(tmp_path, max_bytes=10, keep=5)
        # Active log must NOT have been truncated before gzip succeeded.
        assert "important log line" in log_file.read_text(encoding="utf-8")
    finally:
        sys.path.remove(str(scripts_dir))
