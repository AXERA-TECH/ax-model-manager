from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import ax_model_manager.app as app_module
from ax_model_manager.app import create_app
from ax_model_manager.config import Settings
from ax_model_manager.manifest import (
    detect_kernel_parallels,
    infer_manifest,
    parse_manifest_file,
    validate_manifest,
)
from ax_model_manager.scanner import _supported_parallels, scan_models
from conftest import write_model_package


def _make_client(
    model_root: Path,
    tmp_path: Path,
    *,
    process_backend: str = "systemd",
) -> TestClient:
    settings = Settings(
        model_root=model_root,
        data_dir=tmp_path / "data",
        read_only=False,
        enable_control=True,
        process_backend=process_backend,
    )
    return TestClient(create_app(settings))


def _wait_for_job_state(
    client: TestClient,
    job_id: str,
    target_states: set[str],
    timeout: float = 5.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/api/v1/jobs/{job_id}")
        if resp.status_code == 200:
            last = resp.json()
            if last.get("state") in target_states:
                return last
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach {target_states}; last={last}")


def _make_tiered_llm(
    model_root: Path,
    name: str,
    *,
    kernel_files: list[str] | None = None,
    kernels_manifest: dict[str, Any] | None = None,
    dflash_banks: dict[str, Any] | None = None,
    profiles: dict[str, Any] | None = None,
    extra_manifest: dict[str, Any] | None = None,
) -> Path:
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "id": name,
        "name": f"Model {name}",
        "version": "1",
        "engine": "llama-server",
        "runtime_type": "service",
        "artifacts": {
            "binary": "bin/llama-server",
            "model": "fixture.gguf",
            "mmproj": "mmproj-fixture.gguf",
            "kernels": "kernels",
        },
        "capabilities": ["text", "image"],
        "max_context": 262144,
        "profiles": profiles or {
            "default": {
                "context": 32768,
                "batch": 4096,
                "ubatch": 4096,
                "cache_ram": 4096,
                "ctxcp": 8,
                "mtp": False,
                "reasoning": "off",
            },
        },
    }
    if extra_manifest:
        manifest.update(extra_manifest)
    pkg = write_model_package(model_root / name, manifest=manifest)
    kernels_dir = pkg / "kernels"
    for filename in kernel_files or []:
        (kernels_dir / filename).write_bytes(b"ax")
    if kernels_manifest is not None:
        (kernels_dir / "manifest.json").write_text(
            json.dumps(kernels_manifest),
            encoding="utf-8",
        )
    if dflash_banks is not None:
        (kernels_dir / "dflash2-banks.json").write_text(
            json.dumps(dflash_banks),
            encoding="utf-8",
        )
    return pkg


def test_supported_parallels_detection_tiers_and_non_llm(
    model_root: Path,
    tmp_path: Path,
) -> None:
    _make_tiered_llm(
        model_root,
        "tier-1-prefill-b16s",
        kernel_files=["qwen38_27b_prefill128_b16s_mx4_npu4.axmodel"],
    )
    _make_tiered_llm(
        model_root,
        "tier-4-filename",
        kernel_files=["qwen_verify_4x8_fused.axmodel"],
    )
    _make_tiered_llm(
        model_root,
        "tier-8-manifest",
        kernels_manifest={"kernels": {"decode.group": {}, "decode.verify.dflash8x4": {}}},
    )
    _make_tiered_llm(
        model_root,
        "tier-16-banks",
        dflash_banks={"format": 1, "kernels": {"draft16x8": "qwen_dflash2_draft_16x8.axmodel"}},
    )
    _make_tiered_llm(
        model_root,
        "tier-16-batch16",
        kernel_files=["dec_loop40_batch16_v248320.axmodel"],
    )
    _make_tiered_llm(
        model_root,
        "explicit-manifest-union",
        profiles={
            "default": {"context": 32768, "parallel": 1},
            "custom-6": {"context": 32768, "parallel": 6},
        },
        extra_manifest={"max_parallel": 8},
    )

    # Non-llama-server / specialized models must stay at [1]
    axdiff = model_root / "minimax-h3-image"
    (axdiff / "bin").mkdir(parents=True)
    axdiff_bin = axdiff / "bin" / "axdiffusion-server"
    axdiff_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    axdiff_bin.chmod(0o755)
    (axdiff / "axdiffusion.json").write_text(
        json.dumps({"arch": "minimax-h3-image", "tasks": ["txt2img"]}),
        encoding="utf-8",
    )
    (axdiff / "kernels").mkdir()
    (axdiff / "kernels" / "dummy_batch16.axmodel").write_bytes(b"ax")

    asr = _make_tiered_llm(
        model_root,
        "qwen3-asr-test",
        kernel_files=["dummy_batch16.axmodel"],
        extra_manifest={"capabilities": ["audio"]},
    )
    assert asr.is_dir()

    vox = _make_tiered_llm(
        model_root,
        "voxcpm2-test",
        kernel_files=["dummy_batch16.axmodel"],
        extra_manifest={"capabilities": ["tts"]},
    )
    assert vox.is_dir()

    records = {item["id"]: item for item in scan_models(model_root)}
    assert records["tier-1-prefill-b16s"]["supported_parallels"] == [1]
    assert records["tier-1-prefill-b16s"]["max_parallel"] == 1
    assert records["tier-4-filename"]["supported_parallels"] == [1, 4]
    assert records["tier-4-filename"]["max_parallel"] == 4
    assert records["tier-8-manifest"]["supported_parallels"] == [1, 4, 8]
    assert records["tier-8-manifest"]["max_parallel"] == 8
    assert records["tier-16-banks"]["supported_parallels"] == [1, 4, 8, 16]
    assert records["tier-16-banks"]["max_parallel"] == 16
    assert records["tier-16-batch16"]["supported_parallels"] == [1, 4, 8, 16]
    assert records["tier-16-batch16"]["max_parallel"] == 16
    assert records["explicit-manifest-union"]["supported_parallels"] == [1, 4, 6, 8]
    assert records["explicit-manifest-union"]["max_parallel"] == 8
    assert records["minimax-h3-image"]["supported_parallels"] == [1]
    assert records["minimax-h3-image"]["max_parallel"] == 1
    assert records["qwen3-asr-test"]["supported_parallels"] == [1]
    assert records["voxcpm2-test"]["supported_parallels"] == [1]

    with _make_client(model_root, tmp_path) as client:
        listed = {m["id"]: m for m in client.get("/api/v1/models").json()["models"]}
        assert listed["tier-16-batch16"]["supported_parallels"] == [1, 4, 8, 16]
        assert listed["tier-16-batch16"]["max_parallel"] == 16
        detail = client.get("/api/v1/models/tier-8-manifest").json()
        assert detail["supported_parallels"] == [1, 4, 8]
        assert detail["max_parallel"] == 8


def test_max_parallel_400_rejection_and_active_job_parallel(
    model_root: Path,
    tmp_path: Path,
) -> None:
    _make_tiered_llm(model_root, "single-only")
    _make_tiered_llm(
        model_root,
        "multi-8-model",
        kernel_files=["model_batch_decode_b8.axmodel"],
    )

    with _make_client(model_root, tmp_path, process_backend="fake-subprocess") as client:
        bad1 = client.post("/api/v1/models/single-only/start", json={"parallel": 4})
        assert bad1.status_code == 400
        detail1 = bad1.json()["detail"]
        assert detail1["max_parallel"] == 1
        assert detail1["supported_parallels"] == [1]
        assert "1" in detail1["hint"]

        bad2 = client.post("/api/v1/models/multi-8-model/start", json={"parallel": 16})
        assert bad2.status_code == 400
        detail2 = bad2.json()["detail"]
        assert detail2["max_parallel"] == 8
        assert detail2["supported_parallels"] == [1, 4, 8]
        assert "1, 4, 8" in detail2["hint"]

        ok = client.post("/api/v1/models/multi-8-model/start", json={"parallel": 8})
        assert ok.status_code == 200, ok.text
        job = ok.json()["job"]
        assert job["parallel"] == 8
        _wait_for_job_state(client, job["job_id"], {"running"})

        # Active model summary and detail expose running parallel slot count
        models_by_id = {m["id"]: m for m in client.get("/api/v1/models").json()["models"]}
        assert models_by_id["multi-8-model"]["active_job"]["parallel"] == 8

        # Restart with unsupported parallel=16 is rejected synchronously without stopping runtime
        bad_restart = client.post("/api/v1/models/multi-8-model/restart", json={"parallel": 16})
        assert bad_restart.status_code == 400
        assert bad_restart.json()["detail"]["max_parallel"] == 8

        stopped = client.post("/api/v1/models/multi-8-model/stop", json={"timeout_seconds": 5})
        assert stopped.status_code == 200
        _wait_for_job_state(client, stopped.json()["job"]["job_id"], {"stopped"})


def test_kv_unified_argv_generation_dedup_and_profile_persistence(
    model_root: Path,
    tmp_path: Path,
) -> None:
    _make_tiered_llm(
        model_root,
        "kvu-model",
        kernel_files=["model_verify_16x8.axmodel"],
    )

    with _make_client(model_root, tmp_path, process_backend="systemd") as client:
        # 1) kv_unified=True emits -kvu
        prev1 = client.post(
            "/api/v1/models/kvu-model/preview",
            json={"parallel": 8, "kv_unified": True},
        )
        assert prev1.status_code == 200, prev1.text
        argv1 = prev1.json()["argv"]
        assert argv1.count("-kvu") == 1
        assert argv1[argv1.index("-np") + 1] == "8"

        # 2) Deduplication when -kvu or --kv-unified already present in extra_args
        prev2 = client.post(
            "/api/v1/models/kvu-model/preview",
            json={"parallel": 8, "kv_unified": True, "extra_args": ["-kvu", "--no-context-shift"]},
        )
        assert prev2.status_code == 200
        argv2 = prev2.json()["argv"]
        assert argv2.count("-kvu") == 1
        assert "--no-context-shift" in argv2

        prev3 = client.post(
            "/api/v1/models/kvu-model/preview",
            json={"parallel": 8, "kv_unified": True, "extra_args": ["--kv-unified"]},
        )
        assert prev3.status_code == 200
        argv3 = prev3.json()["argv"]
        assert "-kvu" not in argv3
        assert argv3.count("--kv-unified") == 1

        # 3) kv_unified=False does not emit -kvu
        prev4 = client.post(
            "/api/v1/models/kvu-model/preview",
            json={"parallel": 1, "kv_unified": False},
        )
        assert prev4.status_code == 200
        assert "-kvu" not in prev4.json()["argv"]

        # 4) Profile save & unset persistence for kv_unified
        saved = client.put(
            "/api/v1/models/kvu-model/profiles/multi-16",
            json={
                "context": 131072,
                "parallel": 16,
                "kv_unified": True,
                "ctxcp": 2,
                "cache_ram": 1024,
            },
        )
        assert saved.status_code == 200, saved.text
        prof = client.get("/api/v1/models/kvu-model").json()["manifest"]["profiles"]["multi-16"]
        assert prof["kv_unified"] is True
        assert prof["parallel"] == 16

        prev_saved = client.post(
            "/api/v1/models/kvu-model/preview",
            json={"profile": "multi-16"},
        )
        assert prev_saved.status_code == 200
        assert "-kvu" in prev_saved.json()["argv"]

        cleared = client.put(
            "/api/v1/models/kvu-model/profiles/multi-16",
            json={"context": 131072, "unset_fields": ["kv_unified"]},
        )
        assert cleared.status_code == 200
        prof_after = client.get("/api/v1/models/kvu-model").json()["manifest"]["profiles"]["multi-16"]
        assert "kv_unified" not in prof_after


def test_infer_manifest_auto_generates_multi_profiles(tmp_path: Path) -> None:
    # 1) 4-way kernel -> multi-4 only
    pkg4 = write_model_package(tmp_path / "llm-4way", manifest=False)
    (pkg4 / "kernels" / "verify_4x8.axmodel").write_bytes(b"ax")
    m4 = infer_manifest(pkg4)
    assert set(m4["profiles"].keys()) == {"default", "multi-4"}
    assert m4["profiles"]["multi-4"]["parallel"] == 4
    assert m4["profiles"]["multi-4"]["kv_unified"] is True
    assert m4["profiles"]["multi-4"]["context"] == 131072
    assert m4["profiles"]["multi-4"]["ctxcp"] == 6
    assert m4["profiles"]["multi-4"]["cache_ram"] == 1024
    assert validate_manifest(m4, pkg4).valid

    # 2) 16-way kernel + DFlash2 + multimodal -> multi-4, multi-8, multi-16 preserving spec & image_max_tokens
    pkg16 = write_model_package(tmp_path / "llm-16way", manifest=False)
    (pkg16 / "kernels" / "dflash2-banks.json").write_text(
        json.dumps({"format": 1, "kernels": {"draft16x8": "draft_16x8.axmodel"}}),
        encoding="utf-8",
    )
    (pkg16 / "kernels" / "draft_16x8.axmodel").write_bytes(b"ax")
    (pkg16 / "run.sh").write_text(
        "#!/bin/sh\n./bin/llama-server --image-max-tokens 1024 --spec-type draft-dflash --spec-draft-n-max 7\n",
        encoding="utf-8",
    )
    m16 = infer_manifest(pkg16)
    assert set(m16["profiles"].keys()) == {"default", "multi-4", "multi-8", "multi-16"}
    assert m16["max_context"] >= 131072
    for tier, exp_ctxcp, exp_ram in ((4, 6, 1024), (8, 4, 1024), (16, 2, 1024)):
        prof = m16["profiles"][f"multi-{tier}"]
        assert prof["parallel"] == tier
        assert prof["kv_unified"] is True
        assert prof["context"] == 131072
        assert prof["ctxcp"] == exp_ctxcp
        assert prof["cache_ram"] == exp_ram
        assert prof["spec_type"] == "draft-dflash"
        assert prof["spec_draft_n_max"] == 7
        assert prof["image_max_tokens"] == 1024
    res = validate_manifest(m16, pkg16)
    assert res.valid, res.errors
    assert detect_kernel_parallels(pkg16) == [1, 4, 8, 16]

    # 3) ASR package must NOT get multi-* profiles even if a batch16 file exists
    asr = write_model_package(tmp_path / "Qwen3-ASR-1.7B-AX8860-llama.cpp", manifest=False)
    (asr / "kernels" / "batch16.axmodel").write_bytes(b"ax")
    m_asr = infer_manifest(asr)
    assert list(m_asr["profiles"].keys()) == ["default"]


def _parse_sse_events(raw_text: str) -> list[Any]:
    events: list[Any] = []
    for line in raw_text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            events.append("[DONE]")
        elif payload:
            events.append(json.loads(payload))
    return events


class _MockUpstreamState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.received_auth: list[str] = []
        self.active_count = 0
        self.peak_concurrent = 0
        self.disconnect_detected = threading.Event()
        self.slow_started = threading.Event()


def _start_mock_upstream() -> tuple[ThreadingHTTPServer, int, _MockUpstreamState]:
    state = _MockUpstreamState()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            auth = self.headers.get("Authorization") or ""
            with state.lock:
                state.received_auth.append(auth)
                state.active_count += 1
                if state.active_count > state.peak_concurrent:
                    state.peak_concurrent = state.active_count
            try:
                if body.get("trigger_error"):
                    err = json.dumps({"error": "upstream boom"}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if body.get("stream") is False:
                    payload = json.dumps({
                        "id": f"cmpl-{body.get('tag', 'x')}",
                        "choices": [{"text": f"json-{body.get('tag', 'x')}"}],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                # Chunked streaming SSE response
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                def send_chunk(text: str) -> None:
                    data = text.encode("utf-8")
                    self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
                    self.wfile.flush()

                if body.get("slow_stream"):
                    state.slow_started.set()
                    try:
                        for i in range(40):
                            chunk_obj = {"choices": [{"delta": {"content": f"t{i}"}}]}
                            send_chunk(f"data: {json.dumps(chunk_obj)}\n\n")
                            time.sleep(0.05)
                        send_chunk("data: [DONE]\n\n")
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        state.disconnect_detected.set()
                    return

                tag = body.get("tag", "s")
                delay = float(body.get("delay", 0.03))
                for tok in (f"{tag}-0", f"{tag}-1"):
                    time.sleep(delay)
                    chunk_obj = {"choices": [{"delta": {"content": tok}}]}
                    send_chunk(f"data: {json.dumps(chunk_obj)}\n\n")
                send_chunk("data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            finally:
                with state.lock:
                    state.active_count -= 1

        def log_message(self, *_args: object) -> None:
            return

    class _BacklogHTTPServer(ThreadingHTTPServer):
        request_queue_size = 64
        allow_reuse_address = True

    server = _BacklogHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, state


@pytest.mark.parametrize("use_httpx", [True, False])
def test_concurrent_stream_sse_multiplexing_and_json_fallback(
    model_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_httpx: bool,
) -> None:
    if not use_httpx:
        monkeypatch.setattr(app_module, "_httpx", None)

    server, port, state = _start_mock_upstream()
    try:
        with _make_client(model_root, tmp_path) as client:
            # CORS preflight
            opt = client.options("/api/v1/concurrent-stream")
            assert opt.status_code == 204
            assert opt.headers.get("access-control-allow-origin") == "*"
            assert "POST" in (opt.headers.get("access-control-allow-methods") or "")
            assert "Authorization" in (opt.headers.get("access-control-allow-headers") or "")

            # 1) 4-slot concurrent SSE fan-out + 1 upstream error slot
            resp = client.post(
                "/api/v1/concurrent-stream",
                json={
                    "target_url": f"http://127.0.0.1:{port}/v1/chat/completions",
                    "api_key": "test-secret",
                    "requests": [
                        {"slot": 0, "body": {"tag": "a", "stream": True}},
                        {"slot": 1, "body": {"tag": "b", "stream": True}},
                        {"slot": 2, "body": {"tag": "c", "stream": True}},
                        {"slot": 3, "body": {"trigger_error": True}},
                    ],
                },
            )
            assert resp.status_code == 200
            assert resp.headers.get("content-type", "").startswith("text/event-stream")
            assert resp.headers.get("cache-control") == "no-cache"
            assert resp.headers.get("x-accel-buffering") == "no"
            assert resp.headers.get("access-control-allow-origin") == "*"

            events = _parse_sse_events(resp.text)
            assert events[-1] == "[DONE]"
            assert events[-2]["type"] == "all_done"
            assert isinstance(events[-2]["elapsed_ms"], int)

            # Verify auth propagated and real concurrency occurred
            assert all(auth == "Bearer test-secret" for auth in state.received_auth)
            assert state.peak_concurrent >= 2

            by_slot: dict[int, list[dict[str, Any]]] = {}
            for ev in events[:-2]:
                by_slot.setdefault(ev["slot"], []).append(ev)

            for slot_id, tag in ((0, "a"), (1, "b"), (2, "c")):
                slot_events = by_slot[slot_id]
                assert slot_events[0]["type"] == "start"
                assert isinstance(slot_events[0]["ts_ms"], int)
                chunks = [
                    e["data"]["choices"][0]["delta"]["content"]
                    for e in slot_events
                    if e["type"] == "chunk"
                ]
                assert chunks == [f"{tag}-0", f"{tag}-1"]
                assert slot_events[-1]["type"] == "done"
                assert isinstance(slot_events[-1]["elapsed_ms"], int)

            err_events = by_slot[3]
            assert err_events[0]["type"] == "start"
            assert err_events[-1]["type"] == "error"
            assert err_events[-1]["status"] == 500
            assert "upstream boom" in err_events[-1]["message"]

            # 2) Non-streaming application/json response on /v1/completions
            resp_json = client.post(
                "/api/v1/concurrent-stream",
                json={
                    "target_url": f"http://127.0.0.1:{port}/v1/completions",
                    "api_key": "",
                    "requests": [
                        {"slot": 7, "body": {"tag": "plain", "stream": False}},
                    ],
                },
            )
            assert resp_json.status_code == 200
            json_events = _parse_sse_events(resp_json.text)
            assert json_events[-1] == "[DONE]"
            slot7 = [e for e in json_events[:-2] if e.get("slot") == 7]
            assert [e["type"] for e in slot7] == ["start", "chunk", "done"]
            assert slot7[1]["data"]["choices"][0]["text"] == "json-plain"

            # 3) 16-way true concurrent fan-out (exceeds browser HTTP/1.1 6-conn limit and 8-core threadpool default)
            state.peak_concurrent = 0
            resp16 = client.post(
                "/api/v1/concurrent-stream",
                json={
                    "target_url": f"http://127.0.0.1:{port}/v1/chat/completions",
                    "api_key": "",
                    "requests": [
                        {"slot": i, "body": {"tag": f"u{i}", "stream": True, "delay": 0.1}}
                        for i in range(16)
                    ],
                },
            )
            assert resp16.status_code == 200
            events16 = _parse_sse_events(resp16.text)
            assert events16[-1] == "[DONE]"
            assert events16[-2]["type"] == "all_done"
            assert state.peak_concurrent >= 12
            done_slots = {e["slot"] for e in events16[:-2] if e.get("type") == "done"}
            assert done_slots == set(range(16))
    finally:
        server.shutdown()
        server.server_close()


def test_concurrent_stream_ssrf_whitelist_rejection(
    model_root: Path,
    tmp_path: Path,
) -> None:
    forbidden_urls = [
        "http://example.com/v1/chat/completions",
        "https://169.254.169.254/v1/chat/completions",
        "http://10.0.0.1:18080/v1/chat/completions",
        "http://127.0.0.1@evil.com/v1/chat/completions",
        "file:///etc/passwd/completions",
        "ftp://127.0.0.1:18080/v1/completions",
        "http://127.0.0.1:18080/v1/models",
        "http://127.0.0.1:18080/api/v1/config",
        "http://127.0.0.1:18080/admin/../chat/completions",
        "http://localhost:18080/health",
    ]
    with _make_client(model_root, tmp_path) as client:
        for bad_url in forbidden_urls:
            resp = client.post(
                "/api/v1/concurrent-stream",
                json={
                    "target_url": bad_url,
                    "requests": [{"slot": 0, "body": {"messages": []}}],
                },
            )
            assert resp.status_code == 403, f"expected 403 for {bad_url}, got {resp.status_code}"
            assert resp.headers.get("access-control-allow-origin") == "*"

        # Empty or >32 requests rejected with 422
        r_empty = client.post(
            "/api/v1/concurrent-stream",
            json={
                "target_url": "http://127.0.0.1:18080/v1/chat/completions",
                "requests": [],
            },
        )
        assert r_empty.status_code == 422

        r_many = client.post(
            "/api/v1/concurrent-stream",
            json={
                "target_url": "http://127.0.0.1:18080/v1/chat/completions",
                "requests": [{"slot": i, "body": {}} for i in range(33)],
            },
        )
        assert r_many.status_code == 422

        # Board's own hostname (from Host header) is whitelisted
        from starlette.requests import Request as StarletteRequest

        dummy_req = StarletteRequest({
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/concurrent-stream",
            "headers": [(b"host", b"192.168.50.10:18090")],
            "query_string": b"",
            "server": ("192.168.50.10", 18090),
        })
        assert app_module._validate_concurrent_target_url(
            "http://192.168.50.10:18080/v1/chat/completions",
            dummy_req,
        ) == "http://192.168.50.10:18080/v1/chat/completions"


@pytest.mark.parametrize("use_httpx", [True, False])
def test_concurrent_stream_cancels_upstream_on_client_disconnect(
    model_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_httpx: bool,
) -> None:
    if not use_httpx:
        monkeypatch.setattr(app_module, "_httpx", None)

    server, port, state = _start_mock_upstream()
    try:
        from starlette.requests import Request as StarletteRequest

        # Simulate client disconnecting right after the slow upstream stream starts emitting
        async def fake_is_disconnected(self: StarletteRequest) -> bool:
            return state.slow_started.is_set() and calls["chunks"] >= 1

        calls = {"chunks": 0}
        orig_parse = app_module._parse_sse_data_line

        def counting_parse(line: str) -> tuple[str, Any]:
            kind, payload = orig_parse(line)
            if kind == "chunk":
                calls["chunks"] += 1
            return kind, payload

        monkeypatch.setattr(app_module, "_parse_sse_data_line", counting_parse)
        monkeypatch.setattr(StarletteRequest, "is_disconnected", fake_is_disconnected)

        with _make_client(model_root, tmp_path) as client:
            resp = client.post(
                "/api/v1/concurrent-stream",
                json={
                    "target_url": f"http://127.0.0.1:{port}/v1/chat/completions",
                    "requests": [
                        {"slot": 0, "body": {"slow_stream": True}},
                        {"slot": 1, "body": {"slow_stream": True}},
                    ],
                },
            )
            assert resp.status_code == 200
            events = _parse_sse_events(resp.text)
            # Disconnected early -> must NOT emit all_done / [DONE]
            assert "[DONE]" not in events
            assert not any(isinstance(e, dict) and e.get("type") == "all_done" for e in events)
            # Upstream must observe the connection close promptly (no zombie slots)
            assert state.slow_started.wait(timeout=2.0)
            assert state.disconnect_detected.wait(timeout=2.0)
    finally:
        server.shutdown()
        server.server_close()


def test_ui_exposes_np16_controls_and_concurrent_bench_link(
    model_root: Path,
    tmp_path: Path,
) -> None:
    with _make_client(model_root, tmp_path) as client:
        html = client.get("/").text
        for needle in (
            'id="kv-unified"',
            'id="parallel-pills"',
            'data-np="1"',
            'data-np="4"',
            'data-np="8"',
            'data-np="16"',
            'id="parallel-ple-hint"',
            'id="lite-webui-concurrent"',
            "48G CMM 机型建议关闭 PLE 常驻 (ple_cmm=off)",
        ):
            assert needle in html

        app_js = client.get("/ui/app.js").text
        for needle in (
            "concurrentBenchUrl",
            "mode=concurrent",
            "/api/v1/concurrent-stream",
            "多用户并发测速",
            "当前模型内核未包含该并发档位",
            "kv_unified",
        ):
            assert needle in app_js


def test_hf_release_model_json_manifests_valid() -> None:
    hf_root = Path("/data/qtang/hf_release")
    if not hf_root.is_dir():
        pytest.skip("/data/qtang/hf_release not present in this environment")

    expected_packages = [
        "Qwen3.8-27B-AX8860-llama.cpp",
        "Qwen3.6-35B-A3B-AX8860-llama.cpp",
        "Qwen4-35B-A3B-AX8860-llama.cpp",
    ]
    for pkg_name in expected_packages:
        pkg_dir = hf_root / pkg_name
        manifest_path = pkg_dir / "model.json"
        assert manifest_path.is_file(), f"missing model.json for {pkg_name}"
        manifest = parse_manifest_file(manifest_path)
        result = validate_manifest(manifest, pkg_dir)
        assert result.valid, f"{pkg_name} validation errors: {result.errors}"
        parallels = _supported_parallels(pkg_dir, result.manifest)
        assert parallels == [1, 4, 8, 16], f"{pkg_name} parallels={parallels}"

    q38_manifest = parse_manifest_file(hf_root / "Qwen3.8-27B-AX8860-llama.cpp" / "model.json")
    assert q38_manifest["id"] == "qwen3.8-27b"
    assert q38_manifest["artifacts"]["model"] == "qwen3.8-27b-mxfp4.gguf"
    assert q38_manifest["artifacts"]["mmproj"] == "mmproj-qwen3.8-27b-bf16.gguf"
    assert q38_manifest["artifacts"]["chat_template"] == "chat_template.jinja"
    for prof_name in (
        "default",
        "greedy",
        "single-128k-think",
        "single-256k",
        "multi-4",
        "multi-8",
        "multi-16",
    ):
        assert prof_name in q38_manifest["profiles"]
    assert q38_manifest["profiles"]["multi-4"]["parallel"] == 4
    assert q38_manifest["profiles"]["multi-4"]["kv_unified"] is True
    assert q38_manifest["profiles"]["multi-8"]["parallel"] == 8
    assert q38_manifest["profiles"]["multi-8"]["kv_unified"] is True
    assert q38_manifest["profiles"]["multi-16"]["parallel"] == 16
    assert q38_manifest["profiles"]["multi-16"]["kv_unified"] is True
    assert q38_manifest["profiles"]["multi-16"]["ctxcp"] == 2
    assert q38_manifest["profiles"]["multi-16"]["cache_ram"] == 1024
