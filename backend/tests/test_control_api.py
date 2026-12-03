import json
import time
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from ax_model_manager.app import create_app
from ax_model_manager.config import Settings
from conftest import write_model_package


def control_settings(model_root: Path, tmp_path: Path) -> Settings:
    return Settings(
        config_path=tmp_path / "manager-config.json",
        model_root=model_root,
        data_dir=tmp_path / "manager-data",
        read_only=False,
        enable_control=True,
        process_backend="fake-subprocess",
        max_running_models=1,
    )


def wait_for_state(client: TestClient, job_id: str, state: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/jobs/{job_id}")
        assert response.status_code == 200
        job = response.json()
        if job["state"] == state:
            return job
        if job["state"] == "failed":
            raise AssertionError(job)
        time.sleep(0.02)
    raise AssertionError(f"timeout waiting for {state}: {job}")


def test_control_endpoints_are_disabled_by_default(model_root: Path) -> None:
    with TestClient(create_app(Settings(model_root=model_root))) as client:
        assert client.post("/api/v1/models/fixture-model/start", json={}).status_code == 404


def test_one_shot_task_model_cannot_be_started_as_service(model_root: Path, tmp_path: Path) -> None:
    write_model_package(model_root / "one-shot-task", manifest={
        "schema_version": 1,
        "id": "one-shot-task",
        "engine": "llama-tts",
        "artifacts": {
            "binary": "bin/llama-server",
            "model": "fixture.gguf",
        },
        "capabilities": ["tts"],
        "runtime_type": "task",
        "max_context": 4096,
        "profiles": {"default": {"context": 4096}},
    })

    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        response = client.post("/api/v1/models/one-shot-task/start", json={})

        assert response.status_code == 400
        assert "one-shot task" in response.json()["detail"]


def test_update_config_persists_model_limit(model_root: Path, tmp_path: Path) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        response = client.put("/api/v1/config", json={"max_running_models": 2})
        assert response.status_code == 200
        assert response.json()["max_running_models"] == 2

        config_path = tmp_path / "manager-config.json"
        assert json.loads(config_path.read_text(encoding="utf-8"))["max_running_models"] == 2
        assert config_path.stat().st_mode & 0o777 == 0o600
        assert client.get("/api/v1/dashboard").json()["configured_model_limit"] == 2


def test_update_config_persists_model_root_and_rescans(
    model_root: Path,
    tmp_path: Path,
) -> None:
    new_root = tmp_path / "new-models"
    new_root.mkdir()
    write_model_package(new_root / "other-model")

    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        response = client.put("/api/v1/config", json={"model_root": str(new_root)})
        assert response.status_code == 200
        assert response.json()["model_root"] == str(new_root.resolve())

        config_path = tmp_path / "manager-config.json"
        assert json.loads(config_path.read_text(encoding="utf-8"))["model_root"] == str(
            new_root.resolve()
        )
        assert client.get("/api/v1/models").json()["count"] == 1
        assert client.get("/api/v1/models").json()["models"][0]["id"] == "fixture-model"

        scan = client.post("/api/v1/models/scan")
        assert scan.status_code == 200
        assert scan.json()["model_root"] == str(new_root.resolve())
        assert scan.json()["count"] == 1
        assert scan.json()["valid_count"] == 1


def test_validate_model_root_endpoint_reports_scan_count(model_root: Path, tmp_path: Path) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        response = client.post(
            "/api/v1/config/validate",
            json={"model_root": str(model_root)},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["valid"] is True
        assert payload["model_count"] == 1
        assert payload["valid_count"] == 1
        assert payload["ready_to_start_count"] == 1


def test_update_config_rejects_relative_model_root(
    model_root: Path,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        response = client.put("/api/v1/config", json={"model_root": "relative/models"})
        assert response.status_code == 400
        assert "absolute path" in response.json()["detail"]["errors"][0]


def test_update_config_rejects_model_root_inside_data_dir(
    model_root: Path,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        response = client.put(
            "/api/v1/config",
            json={"model_root": str(tmp_path / "manager-data" / "nested")},
        )
        assert response.status_code == 400
        assert "overlap" in response.json()["detail"]["errors"][0]


def test_update_config_blocks_model_root_change_while_runtime_active(
    model_root: Path,
    tmp_path: Path,
) -> None:
    new_root = tmp_path / "new-models"
    new_root.mkdir()

    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        app = client.app
        job = app.state.jobs.create("start", "fixture-model", "running")
        app.state.jobs.update(job, port=18080)

        response = client.put("/api/v1/config", json={"model_root": str(new_root)})
        assert response.status_code == 409
        assert "stop running models" in response.json()["detail"]["message"]


def test_confirm_draft_manifest_without_touching_model_directory(model_root: Path, tmp_path: Path) -> None:
    package = model_root / "draft-model"
    from conftest import write_model_package
    write_model_package(package, manifest=False)

    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        before = client.get("/api/v1/models/draft-model").json()
        assert before["manifest_source"] == "draft"
        assert before["ready_to_start"] is False

        confirmed = client.post("/api/v1/models/draft-model/manifest/confirm")
        assert confirmed.status_code == 200
        assert confirmed.json()["ready_to_start"] is True
        assert not (package / "model.json").exists()


def test_profile_save_and_delete(model_root: Path, tmp_path: Path) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        payload = {
            "context": 4096,
            "batch": 4096,
            "ubatch": 4096,
            "cache_ram": 0,
            "ctxcp": 0,
            "mtp": False,
            "reasoning": "off",
            "sampling": {
                "temperature": 0,
                "top_k": 0,
                "top_p": 1.0,
                "min_p": 0,
                "repeat_last_n": 0,
                "repeat_penalty": 1.0,
                "presence_penalty": 0,
                "frequency_penalty": 0,
            },
        }
        saved = client.put(
            "/api/v1/models/fixture-model/profiles/benchmark_greedy",
            json=payload,
        )
        assert saved.status_code == 200
        assert saved.json()["manifest_source"] == "user"

        manifest = client.get("/api/v1/models/fixture-model/manifest").json()["manifest"]
        assert manifest["profiles"]["benchmark_greedy"] == payload

        assert client.delete(
            "/api/v1/models/fixture-model/profiles/benchmark_greedy"
        ).status_code == 200
        assert "benchmark_greedy" not in client.get(
            "/api/v1/models/fixture-model/manifest"
        ).json()["manifest"]["profiles"]
        assert client.delete(
            "/api/v1/models/fixture-model/profiles/default"
        ).status_code == 400


def test_profile_duplicate_reset_diff_and_preview(model_root: Path, tmp_path: Path) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        duplicated = client.post(
            "/api/v1/models/fixture-model/profiles/default/duplicate",
            json={"target": "benchmark_greedy"},
        )
        assert duplicated.status_code == 200
        assert "benchmark_greedy" in duplicated.json()["profiles"]

        changed = client.put(
            "/api/v1/models/fixture-model/profiles/benchmark_greedy",
            json={"context": 8192, "batch": 2048},
        )
        assert changed.status_code == 200

        diff = client.get(
            "/api/v1/models/fixture-model/profiles/default/diff/benchmark_greedy"
        )
        assert diff.status_code == 200
        changes = {item["field"]: item for item in diff.json()["changes"]}
        assert changes["context"]["left"] == 32768
        assert changes["context"]["right"] == 8192
        assert changes["batch"]["right"] == 2048

        preview = client.post(
            "/api/v1/models/fixture-model/preview",
            json={"profile": "benchmark_greedy"},
        )
        assert preview.status_code == 200
        assert "--port" in preview.json()["argv"]
        assert "18080" in preview.json()["argv"] or "18081" in preview.json()["argv"]

        reset = client.post(
            "/api/v1/models/fixture-model/profiles/benchmark_greedy/reset"
        )
        assert reset.status_code == 200
        manifest = client.get("/api/v1/models/fixture-model/manifest").json()["manifest"]
        assert manifest["profiles"]["benchmark_greedy"]["context"] == 32768


def test_start_and_stop_fake_model(model_root: Path, tmp_path: Path) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        started = client.post(
            "/api/v1/models/fixture-model/start",
            json={"profile": "default"},
        )
        assert started.status_code == 200
        job_id = started.json()["job"]["job_id"]
        job = wait_for_state(client, job_id, "running")
        assert job["port"]
        assert job["runtime_endpoint"]
        assert job["runtime_models"] == ["fixture-model"]
        assert job["profile"] == "default"
        assert job["mtp"] is False

        runtime = client.get(job["runtime_endpoint"] + "/health")
        assert runtime.json()["status"] == "ok"

        stopped = client.post(
            "/api/v1/models/fixture-model/stop",
            json={"timeout_seconds": 2},
        )
        assert stopped.status_code == 200
        stop_job_id = stopped.json()["job"]["job_id"]
        wait_for_state(client, stop_job_id, "stopped")
        wait_for_state(client, job_id, "stopped")

        audit_path = tmp_path / "manager-data/audit.jsonl"
        audit = [json.loads(line) for line in audit_path.read_text().splitlines()]
        assert any(item["action"] == "start_requested" for item in audit)
        assert any(item["action"] == "stop_completed" for item in audit)


def test_start_uses_launch_default_port(model_root: Path, tmp_path: Path) -> None:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        default_port = probe.getsockname()[1]

    package = model_root / "fixture-model-AX8860-llama.cpp"
    manifest = json.loads((package / "model.json").read_text(encoding="utf-8"))
    manifest["launch"] = {"argv": ["--port", "{port}"], "default_port": default_port}
    (package / "model.json").write_text(json.dumps(manifest), encoding="utf-8")

    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        started = client.post(
            "/api/v1/models/fixture-model/start",
            json={"profile": "default"},
        )
        assert started.status_code == 200
        job_id = started.json()["job"]["job_id"]
        job = wait_for_state(client, job_id, "running")
        assert job["port"] == default_port

        stopped = client.post(
            "/api/v1/models/fixture-model/stop",
            json={"timeout_seconds": 2},
        )
        assert stopped.status_code == 200
        wait_for_state(client, job_id, "stopped")


def test_second_model_is_rejected_while_limit_is_reached(model_root: Path, tmp_path: Path) -> None:
    second = write_model_package(model_root / "second-model")
    manifest_path = second / "model.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["id"] = "second-model"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        first = client.post("/api/v1/models/fixture-model/start", json={})
        job_id = first.json()["job"]["job_id"]
        wait_for_state(client, job_id, "running")

        second = client.post("/api/v1/models/second-model/start", json={})
        assert second.status_code == 409
        detail = second.json()["detail"]
        assert detail["message"] == "model limit reached"
        assert detail["override_available"] is True

        forced = client.post("/api/v1/models/second-model/start", json={"force": True})
        assert forced.status_code == 200
        second_job_id = forced.json()["job"]["job_id"]
        wait_for_state(client, second_job_id, "running", timeout=10.0)
        assert client.get("http://127.0.0.1:18081/health").json()["status"] == "ok"

        for model_id, runtime_job_id in [("fixture-model", job_id), ("second-model", second_job_id)]:
            client.post(f"/api/v1/models/{model_id}/stop", json={"timeout_seconds": 2})
            wait_for_state(client, runtime_job_id, "stopped")


def test_stop_is_blocked_while_slot_is_processing_and_force_stops(model_root: Path, tmp_path: Path) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        started = client.post(
            "/api/v1/models/fixture-model/start",
            json={"profile": "default", "debug_busy": True},
        )
        job_id = started.json()["job"]["job_id"]
        wait_for_state(client, job_id, "running")

        blocked = client.post("/api/v1/models/fixture-model/stop", json={})
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["error"] == "model_in_use"

        forced = client.post(
            "/api/v1/models/fixture-model/stop",
            json={"force": True, "timeout_seconds": 2},
        )
        assert forced.status_code == 200
        stop_job_id = forced.json()["job"]["job_id"]
        wait_for_state(client, stop_job_id, "stopped")
        wait_for_state(client, job_id, "stopped")


def test_switch_stops_current_and_starts_target(model_root: Path, tmp_path: Path) -> None:
    second = write_model_package(model_root / "second-model")
    manifest_path = second / "model.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["id"] = "second-model"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        first = client.post("/api/v1/models/fixture-model/start", json={}).json()["job"]
        wait_for_state(client, first["job_id"], "running")

        switched = client.post(
            "/api/v1/models/second-model/switch-to",
            json={"context": 4096, "port": 18080, "stop_timeout_seconds": 3},
        )
        assert switched.status_code == 200
        switch_job = switched.json()["job"]
        wait_for_state(client, switch_job["job_id"], "running", timeout=10.0)
        wait_for_state(client, first["job_id"], "stopped")

        second_jobs = [
            job for job in client.get("/api/v1/jobs").json()["jobs"]
            if job["model"] == "second-model" and job["action"] == "start"
        ]
        assert second_jobs
        assert second_jobs[0]["state"] == "running"

        client.post("/api/v1/models/second-model/stop", json={"timeout_seconds": 2})
        wait_for_state(client, second_jobs[0]["job_id"], "stopped")
        wait_for_state(client, switch_job["job_id"], "stopped")


def test_restart_stops_and_starts_same_model(model_root: Path, tmp_path: Path) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        initial = client.post("/api/v1/models/fixture-model/start", json={}).json()["job"]
        wait_for_state(client, initial["job_id"], "running")

        response = client.post(
            "/api/v1/models/fixture-model/restart",
            json={"context": 4096, "stop_timeout_seconds": 2},
        )
        assert response.status_code == 200
        restart_job = response.json()["job"]
        assert restart_job["action"] == "restart"
        wait_for_state(client, restart_job["job_id"], "running", timeout=15.0)
        wait_for_state(client, initial["job_id"], "stopped")

        starts = [
            job for job in client.get("/api/v1/jobs").json()["jobs"]
            if job["model"] == "fixture-model" and job["action"] == "start"
        ]
        assert len(starts) == 2
        assert starts[0]["state"] == "running"

        client.post("/api/v1/models/fixture-model/stop", json={"timeout_seconds": 2})
        wait_for_state(client, starts[0]["job_id"], "stopped")
        wait_for_state(client, restart_job["job_id"], "stopped")


def test_start_rejects_mtp_without_mtp_kernel(model_root: Path, tmp_path: Path) -> None:
    with TestClient(create_app(control_settings(model_root, tmp_path))) as client:
        response = client.post(
            "/api/v1/models/fixture-model/start",
            json={"profile": "default", "mtp": True},
        )
        assert response.status_code == 400
        assert "MTP" in response.json()["detail"]["message"]
        # No orphan job may be left behind.
        assert client.get("/api/v1/models/fixture-model").json()["active_job"] is None


def test_launch_passes_reasoning_and_effort(model_root: Path, tmp_path: Path) -> None:
    # preview builds the real argv, so use the systemd backend (fake-subprocess
    # rewrites argv into the stub command and would hide the reasoning flags)
    settings = replace(control_settings(model_root, tmp_path), process_backend="systemd")
    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/api/v1/models/fixture-model/preview",
            json={
                "profile": "default",
                "reasoning": "on",
                "reasoning_effort": "medium",
            },
        )
        assert response.status_code == 200
        argv = response.json()["argv"]
        assert "--reasoning" in argv
        assert argv[argv.index("--reasoning") + 1] == "on"
        assert "--reasoning-effort" in argv
        assert argv[argv.index("--reasoning-effort") + 1] == "medium"


def test_launch_omits_reasoning_effort_when_default(model_root: Path, tmp_path: Path) -> None:
    settings = replace(control_settings(model_root, tmp_path), process_backend="systemd")
    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/api/v1/models/fixture-model/preview",
            json={"profile": "default", "reasoning_effort": "default"},
        )
        assert response.status_code == 200
        assert "--reasoning-effort" not in response.json()["argv"]
