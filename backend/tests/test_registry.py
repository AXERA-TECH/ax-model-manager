from __future__ import annotations

import hashlib
import json
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ax_model_manager.config import Settings
from ax_model_manager.downloader import DownloadEngine
from ax_model_manager.registry import RegistryClient, compare_models


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:  # noqa: A003
        return


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_package(root: Path) -> Path:
    model = root / "models" / "demo"
    (model / "bin").mkdir(parents=True)
    binary = model / "bin" / "llama-server"
    binary.write_bytes(b"#!/bin/sh\necho demo\n")
    binary.chmod(0o755)
    (model / "demo.gguf").write_bytes(b"0" * 4096)
    (model / "model.json").write_text(
        json.dumps({"schema_version": 1, "id": "demo", "name": "Demo"}),
        encoding="utf-8",
    )
    files = []
    for path in sorted(model.rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            files.append({
                "path": path.relative_to(model).as_posix(),
                "size": path.stat().st_size,
                "sha256": _sha256(path),
                "executable": bool(path.stat().st_mode & 0o111),
            })
    revision = hashlib.sha256(
        "".join(f"{item['path']}{item['sha256']}" for item in files).encode()
    ).hexdigest()[:12]
    (model / "manifest.json").write_text(json.dumps({
        "schema_version": 1,
        "id": "demo",
        "name": "Demo",
        "revision": revision,
        "size_bytes": sum(item["size"] for item in files),
        "files": files,
    }), encoding="utf-8")
    (root / "index.json").write_text(json.dumps({
        "schema_version": 1,
        "registry": "test",
        "generated_at": "2026-01-01T00:00:00+08:00",
        "models": [{
            "id": "demo",
            "revision": revision,
            "size_bytes": sum(item["size"] for item in files),
            "updated_at": "2026-01-01T00:00:00+08:00",
            "capabilities": ["text"],
            "summary": "Demo",
        }],
    }), encoding="utf-8")
    return root


@pytest.fixture
def zoo(tmp_path: Path):
    root = _write_package(tmp_path / "zoo")
    handler = lambda *args, **kwargs: _QuietHandler(  # noqa: E731
        *args, directory=str(root), **kwargs
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def _wait(job, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if job.state in {"done", "failed", "cancelled"}:
            return
        time.sleep(0.05)


def test_registry_client_reads_index(zoo: str, tmp_path: Path) -> None:
    settings = Settings(registry_enabled=True, registry_url=zoo, data_dir=tmp_path / "data")
    client = RegistryClient(settings)
    info = client.info()
    assert info["reachable"] is True
    assert info["model_count"] == 1
    manifest = client.manifest("demo")
    assert manifest["id"] == "demo"
    assert len(manifest["files"]) == 3


def test_compare_models_marks_installed_and_outdated(zoo: str, tmp_path: Path) -> None:
    settings = Settings(registry_enabled=True, registry_url=zoo, data_dir=tmp_path / "data")
    client = RegistryClient(settings)
    entry = client.index().models[0]

    rows = compare_models(client, [])
    assert rows[0]["status"] == "not_installed"

    local = [{
        "id": "demo",
        "relative_directory": "demo",
        "directory": str(tmp_path / "root" / "demo"),
        "name": "Demo",
        "size_bytes": 1,
        "capabilities": ["text"],
    }]
    rows = compare_models(client, local)
    assert rows[0]["status"] == "untracked"

    (tmp_path / "root" / "demo").mkdir(parents=True)
    (tmp_path / "root" / "demo" / ".registry.json").write_text(
        json.dumps({"revision": entry["revision"]}), encoding="utf-8"
    )
    rows = compare_models(client, local)
    assert rows[0]["status"] == "installed"

    (tmp_path / "root" / "demo" / ".registry.json").write_text(
        json.dumps({"revision": "different"}), encoding="utf-8"
    )
    rows = compare_models(client, local)
    assert rows[0]["status"] == "outdated"


def test_download_engine_installs_package(zoo: str, tmp_path: Path) -> None:
    settings = Settings(
        model_root=tmp_path / "root",
        data_dir=tmp_path / "data",
        registry_enabled=True,
        registry_url=zoo,
    )
    client = RegistryClient(settings)
    engine = DownloadEngine(settings, client, tmp_path / "data")
    job = engine.submit("demo")
    _wait(job)

    assert job.state == "done", job.error
    target = tmp_path / "root" / "demo"
    assert (target / "demo.gguf").is_file()
    assert (target / "model.json").is_file()
    assert (target / ".registry.json").is_file()
    assert (target / "bin" / "llama-server").stat().st_mode & 0o111
    assert not (tmp_path / "root" / ".staging" / "demo").exists()


def test_download_engine_skips_unchanged_files(zoo: str, tmp_path: Path) -> None:
    settings = Settings(
        model_root=tmp_path / "root",
        data_dir=tmp_path / "data",
        registry_enabled=True,
        registry_url=zoo,
    )
    client = RegistryClient(settings)
    engine = DownloadEngine(settings, client, tmp_path / "data")
    first = engine.submit("demo")
    _wait(first)
    assert first.state == "done", first.error

    second = engine.submit("demo")
    _wait(second)
    assert second.state == "done", second.error
    assert second.total_bytes == first.total_bytes
    # Every file is already correct on disk, so nothing is fetched again.
    assert all(item.done for item in second.files)


def test_download_engine_adopts_untracked_package(zoo: str, tmp_path: Path) -> None:
    """A manually copied package should be linked without re-downloading."""

    settings = Settings(
        model_root=tmp_path / "root",
        data_dir=tmp_path / "data",
        registry_enabled=True,
        registry_url=zoo,
    )
    client = RegistryClient(settings)
    engine = DownloadEngine(settings, client, tmp_path / "data")
    first = engine.submit("demo")
    _wait(first)
    assert first.state == "done", first.error

    # Simulate a package that was copied by hand: drop the revision marker.
    marker = tmp_path / "root" / "demo" / ".registry.json"
    marker.unlink()

    job = engine.submit("demo")
    _wait(job)
    assert job.state == "done", job.error
    assert job.adopted is True
    assert marker.is_file()
    # Nothing was staged: the package was linked in place.
    assert not (tmp_path / "root" / ".staging" / "demo").exists()
