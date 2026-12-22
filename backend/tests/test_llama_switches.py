from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from ax_model_manager.app import create_app
from ax_model_manager.config import Settings
from ax_model_manager.manifest import validate_manifest
from conftest import write_model_package


def _make_client(model_root: Path, tmp_path: Path) -> TestClient:
    settings = Settings(
        model_root=model_root,
        data_dir=tmp_path / "data",
        read_only=False,
        enable_control=True,
        process_backend="systemd",
    )
    return TestClient(create_app(settings))


def _make_llm_package(model_root: Path, name: str = "qwen4-test") -> Path:
    pkg = write_model_package(model_root / name, manifest={
        "schema_version": 1,
        "id": name,
        "name": "Qwen4 Test",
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
        "max_context": 32768,
        "profiles": {
            "default": {
                "context": 32768,
                "batch": 4096,
                "ubatch": 4096,
                "cache_ram": 0,
                "ctxcp": 0,
                "image_max_tokens": 768,
                "mtp": True,
                "reasoning": "off",
                "sampling": {"temperature": 0.2, "top_k": 20},
            },
        },
    })
    (pkg / "kernels" / "mtp_block_t1.axmodel").write_bytes(b"mtp")
    return pkg


def test_explicit_llama_switches_and_unset_fields(model_root: Path, tmp_path: Path) -> None:
    _make_llm_package(model_root)
    with _make_client(model_root, tmp_path) as client:
        # 1) Explicitly enable all flags and override MTP/cache/template/extra_args
        resp = client.post("/api/v1/models/qwen4-test/preview", json={
            "cache_prompt": True,
            "cache_ram": -1,
            "ctxcp": 4,
            "cache_reuse": 256,
            "jinja": True,
            "reasoning_preserve": False,
            "image_max_tokens": 1024,
            "mtp": True,
            "spec_draft_n_max": 2,
            "spec_draft_sampling": "probabilistic",
            "parallel": 2,
            "threads": 8,
            "http_threads": 4,
            "metrics": True,
            "extra_args": ["--slot-prompt-similarity", "0.5", "--no-context-shift"],
        })
        assert resp.status_code == 200
        argv = resp.json()["argv"]
        assert "--cache-prompt" in argv
        assert "--no-cache-prompt" not in argv
        assert argv[argv.index("--cache-ram") + 1] == "-1"
        assert argv[argv.index("-ctxcp") + 1] == "4"
        assert argv[argv.index("--cache-reuse") + 1] == "256"
        assert "--jinja" in argv
        assert "--no-reasoning-preserve" in argv
        assert argv[argv.index("--image-max-tokens") + 1] == "1024"
        assert argv[argv.index("--spec-draft-n-max") + 1] == "2"
        assert argv[argv.index("--spec-draft-sampling") + 1] == "probabilistic"
        assert argv[argv.index("-np") + 1] == "2"
        assert argv[argv.index("-t") + 1] == "8"
        assert argv[argv.index("--threads-http") + 1] == "4"
        assert "--metrics" in argv
        assert "--slot-prompt-similarity" in argv
        assert argv[argv.index("--slot-prompt-similarity") + 1] == "0.5"
        assert "--no-context-shift" in argv
        # Extra args must appear before --host
        assert argv.index("--no-context-shift") < argv.index("--host")

        # 2) Explicitly disable cache_prompt and unset cache_ram/ctxcp/image_max_tokens/sampling
        resp2 = client.post("/api/v1/models/qwen4-test/preview", json={
            "cache_prompt": False,
            "jinja": False,
            "reasoning_preserve": True,
            "unset_fields": ["cache_ram", "ctxcp", "image_max_tokens", "sampling"],
        })
        assert resp2.status_code == 200
        argv2 = resp2.json()["argv"]
        assert "--no-cache-prompt" in argv2
        assert "--no-jinja" in argv2
        assert "--reasoning-preserve" in argv2
        assert "--cache-ram" not in argv2
        assert "-ctxcp" not in argv2
        assert "--image-max-tokens" not in argv2
        assert "--temp" not in argv2
        assert "--top-k" not in argv2


def test_save_profile_persists_explicit_switches_and_unsets(model_root: Path, tmp_path: Path) -> None:
    _make_llm_package(model_root)
    with _make_client(model_root, tmp_path) as client:
        put_resp = client.put("/api/v1/models/qwen4-test/profiles/default", json={
            "context": 32768,
            "cache_prompt": True,
            "ctxcp": 4,
            "jinja": True,
            "reasoning_preserve": False,
            "extra_args": ["--no-context-shift"],
            "unset_fields": ["cache_ram", "sampling"],
        })
        assert put_resp.status_code == 200

        detail = client.get("/api/v1/models/qwen4-test").json()
        prof = detail["manifest"]["profiles"]["default"]
        assert prof["cache_prompt"] is True
        assert prof["ctxcp"] == 4
        assert prof["jinja"] is True
        assert prof["reasoning_preserve"] is False
        assert prof["extra_args"] == ["--no-context-shift"]
        assert "cache_ram" not in prof
        assert "sampling" not in prof
        assert "unset_fields" not in prof

        preview = client.post("/api/v1/models/qwen4-test/preview", json={}).json()
        argv = preview["argv"]
        assert "--cache-prompt" in argv
        assert "--cache-ram" not in argv
        assert argv[argv.index("-ctxcp") + 1] == "4"
        assert "--jinja" in argv
        assert "--no-reasoning-preserve" in argv
        assert "--no-context-shift" in argv
        assert "--temp" not in argv


def test_extra_args_rejects_protected_flags_and_control_chars(model_root: Path, tmp_path: Path) -> None:
    pkg = _make_llm_package(model_root)
    with _make_client(model_root, tmp_path) as client:
        for bad in (["--port", "9999"], ["--host=127.0.0.1"], ["-m", "/etc/passwd"], ["bad\narg"]):
            r = client.post("/api/v1/models/qwen4-test/preview", json={"extra_args": bad})
            assert r.status_code == 422

    bad_manifest = json.loads((pkg / "model.json").read_text(encoding="utf-8"))
    bad_manifest["profiles"]["default"]["extra_args"] = ["--port", "9999"]
    res = validate_manifest(bad_manifest, pkg)
    assert not res.valid
    assert any("protected flag" in err for err in res.errors)


def test_ui_exposes_explicit_llama_switches(model_root: Path, tmp_path: Path) -> None:
    _make_llm_package(model_root)
    with _make_client(model_root, tmp_path) as client:
        html = client.get("/").text
        for elem_id in (
            "cache-prompt",
            "enable-cache-ram",
            "cache-ram",
            "enable-ctxcp",
            "ctxcp",
            "enable-cache-reuse",
            "enable-image-max-tokens",
            "jinja",
            "reasoning-preserve",
            "spec-draft-n-max",
            "spec-draft-sampling",
            "enable-parallel",
            "enable-threads",
            "enable-http-threads",
            "extra-args",
            "enable-sampling",
        ):
            assert f'id="{elem_id}"' in html


def test_infer_manifest_sets_default_image_max_tokens_for_multimodal(tmp_path: Path) -> None:
    from ax_model_manager.manifest import infer_manifest

    pkg = write_model_package(tmp_path / "qwen-vl-demo", manifest=False)
    manifest = infer_manifest(pkg)
    assert manifest["profiles"]["default"]["image_max_tokens"] == 768
    assert manifest["profiles"]["default"]["sampling"] == {"temperature": 0.0}

    (pkg / "run.sh").write_text("#!/bin/sh\n./bin/llama-server --image-max-tokens 1024\n", encoding="utf-8")
    manifest2 = infer_manifest(pkg)
    assert manifest2["profiles"]["default"]["image_max_tokens"] == 1024


def _add_dflash2_kernels(pkg: Path) -> None:
    kernels_dir = pkg / "kernels"
    kernels_dir.mkdir(exist_ok=True)
    kernel_map = {
        "draft": "qwen4_dflash2_draft_fused_v248320.axmodel",
        "ctx_prefill": "qwen4_dflash2_ctx_prefill_c256.axmodel",
        "verify8": "qwen4_verify8_fused_v248320.axmodel",
        "tap_prefill": "qwen4_dflash2_tap_prefill_c256.axmodel",
        "lm_head8": "qwen4_lm_head8_v248320.axmodel",
    }
    (kernels_dir / "dflash2-banks.json").write_text(
        json.dumps({"format": 1, "block_size": 8, "kernels": kernel_map}),
        encoding="utf-8",
    )
    for filename in kernel_map.values():
        (kernels_dir / filename).write_bytes(b"dflash")


def test_dflash2_detection_preview_profile_and_validation(model_root: Path, tmp_path: Path) -> None:
    pkg = _make_llm_package(model_root, name="qwen4-dflash")
    # Without DFlash2 kernels, scanner reports dflash_supported=False and /start rejects draft-dflash
    with _make_client(model_root, tmp_path) as client:
        detail = client.get("/api/v1/models/qwen4-dflash").json()
        assert detail["dflash_supported"] is False

        bad_start = client.post(
            "/api/v1/models/qwen4-dflash/start",
            json={"spec_type": "draft-dflash"},
        )
        assert bad_start.status_code == 400
        assert "DFlash2" in bad_start.json()["detail"]["message"]

        # Preview still formats draft-dflash with default n_max=7 and custom n_max
        prev_default = client.post(
            "/api/v1/models/qwen4-dflash/preview",
            json={"spec_type": "draft-dflash"},
        )
        assert prev_default.status_code == 200
        argv = prev_default.json()["argv"]
        assert argv[argv.index("--spec-type") + 1] == "draft-dflash"
        assert argv[argv.index("--spec-draft-n-max") + 1] == "7"
        assert "--spec-draft-sampling" not in argv

        prev_custom = client.post(
            "/api/v1/models/qwen4-dflash/preview",
            json={"spec_type": "draft-dflash", "spec_draft_n_max": 5},
        )
        assert prev_custom.status_code == 200
        argv2 = prev_custom.json()["argv"]
        assert argv2[argv2.index("--spec-type") + 1] == "draft-dflash"
        assert argv2[argv2.index("--spec-draft-n-max") + 1] == "5"

        # Add full DFlash2 kernel bundle and rescan
        _add_dflash2_kernels(pkg)
        client.post("/api/v1/models/scan")
        detail2 = client.get("/api/v1/models/qwen4-dflash").json()
        assert detail2["dflash_supported"] is True

        # Save draft-dflash to profile and verify persistence + default preview
        put_resp = client.put(
            "/api/v1/models/qwen4-dflash/profiles/default",
            json={"spec_type": "draft-dflash", "spec_draft_n_max": 7},
        )
        assert put_resp.status_code == 200
        saved_prof = client.get("/api/v1/models/qwen4-dflash").json()["manifest"]["profiles"]["default"]
        assert saved_prof["spec_type"] == "draft-dflash"
        assert saved_prof["spec_draft_n_max"] == 7
        assert saved_prof["mtp"] is False

        prev_saved = client.post("/api/v1/models/qwen4-dflash/preview", json={}).json()["argv"]
        assert prev_saved[prev_saved.index("--spec-type") + 1] == "draft-dflash"
        assert prev_saved[prev_saved.index("--spec-draft-n-max") + 1] == "7"

        # Switching back to none via spec_type overrides saved draft-dflash
        prev_off = client.post(
            "/api/v1/models/qwen4-dflash/preview",
            json={"spec_type": "none"},
        ).json()["argv"]
        assert prev_off[prev_off.index("--spec-type") + 1] == "none"

        # UI exposes draft-dflash option inside the speculative selector
        html = client.get("/").text
        assert 'value="dflash"' in html


def test_dflash2_incomplete_bundle_and_infer_manifest(tmp_path: Path) -> None:
    from ax_model_manager.manifest import infer_manifest
    from ax_model_manager.scanner import _dflash_supported

    pkg = write_model_package(tmp_path / "qwen4-dflash-infer", manifest=False)
    # Missing referenced kernel file -> dflash_supported must be False
    (pkg / "kernels" / "dflash2-banks.json").write_text(
        json.dumps({"format": 1, "kernels": {"draft": "missing.axmodel"}}),
        encoding="utf-8",
    )
    assert _dflash_supported(pkg) is False

    # Complete kernel bundle + run.sh with draft-dflash -> detected & inferred
    _add_dflash2_kernels(pkg)
    assert _dflash_supported(pkg) is True
    (pkg / "run.sh").write_text(
        "#!/bin/sh\n./bin/llama-server --spec-type draft-dflash --spec-draft-n-max 7\n",
        encoding="utf-8",
    )
    manifest = infer_manifest(pkg)
    assert manifest["profiles"]["default"]["spec_type"] == "draft-dflash"
    assert manifest["profiles"]["default"]["spec_draft_n_max"] == 7


def test_dflash2_start_records_job_spec_type(model_root: Path, tmp_path: Path) -> None:
    pkg = _make_llm_package(model_root, name="qwen4-dflash-run")
    _add_dflash2_kernels(pkg)
    settings = Settings(
        model_root=model_root,
        data_dir=tmp_path / "data",
        read_only=False,
        enable_control=True,
        process_backend="fake-subprocess",
    )
    with TestClient(create_app(settings)) as client:
        resp = client.post(
            "/api/v1/models/qwen4-dflash-run/start",
            json={"spec_type": "draft-dflash", "spec_draft_n_max": 7},
        )
        assert resp.status_code == 200
        job = resp.json()["job"]
        assert job["spec_type"] == "draft-dflash"
        assert job["mtp"] is False
        client.post("/api/v1/models/qwen4-dflash-run/stop", json={"timeout_seconds": 5})


def test_ple_cmm_detection_preview_env_and_profile_persistence(model_root: Path, tmp_path: Path) -> None:
    plain_pkg = _make_llm_package(model_root, name="plain-llm")
    qwen4_pkg = _make_llm_package(model_root, name="qwen4-ple")
    (qwen4_pkg / "kernels" / "qwen4exp.json").write_text("{}", encoding="utf-8")

    settings = Settings(
        model_root=model_root,
        data_dir=tmp_path / "data",
        read_only=False,
        enable_control=True,
        process_backend="fake-subprocess",
    )
    with TestClient(create_app(settings)) as client:
        plain_detail = client.get("/api/v1/models/plain-llm").json()
        assert plain_detail["ple_cmm_supported"] is False

        qwen4_detail = client.get("/api/v1/models/qwen4-ple").json()
        assert qwen4_detail["ple_cmm_supported"] is True

        # Default leaves GGML_AXERA_Q4E_PLE_CMM unset
        p_def = client.post("/api/v1/models/qwen4-ple/preview", json={"profile": "default"}).json()
        assert "GGML_AXERA_Q4E_PLE_CMM" not in p_def["env"]

        # off -> "0", on -> "1", auto -> "auto"
        for mode, expected in (("off", "0"), ("on", "1"), ("auto", "auto")):
            p = client.post(
                "/api/v1/models/qwen4-ple/preview",
                json={"profile": "default", "ple_cmm": mode},
            )
            assert p.status_code == 200, p.text
            assert p.json()["env"]["GGML_AXERA_Q4E_PLE_CMM"] == expected

        # Save profile with ple_cmm=off and confirm preview inherits it
        saved = client.put(
            "/api/v1/models/qwen4-ple/profiles/default",
            json={"context": 32768, "ple_cmm": "off"},
        )
        assert saved.status_code == 200, saved.text
        p_saved = client.post("/api/v1/models/qwen4-ple/preview", json={"profile": "default"}).json()
        assert p_saved["env"]["GGML_AXERA_Q4E_PLE_CMM"] == "0"

        # Unset ple_cmm restores default (unset)
        cleared = client.put(
            "/api/v1/models/qwen4-ple/profiles/default",
            json={"context": 32768, "unset_fields": ["ple_cmm"]},
        )
        assert cleared.status_code == 200, cleared.text
        p_cleared = client.post("/api/v1/models/qwen4-ple/preview", json={"profile": "default"}).json()
        assert "GGML_AXERA_Q4E_PLE_CMM" not in p_cleared["env"]

        # Direct manifest env whitelist accepts GGML_AXERA_Q4E_PLE_CMM & HEADROOM_MIB
        manifest_data = qwen4_detail["manifest"]
        manifest_data["profiles"]["default"]["env"] = {
            "GGML_AXERA_Q4E_PLE_CMM": "0",
            "GGML_AXERA_Q4E_PLE_CMM_HEADROOM_MIB": "2048",
        }
        from ax_model_manager.manifest import validate_manifest
        res = validate_manifest(manifest_data, qwen4_pkg)
        assert res.valid, res.errors

        # Web UI exposes the PLE CMM dropdown
        html = client.get("/").text
        assert 'id="ple-cmm"' in html
        assert "GGML_AXERA_Q4E_PLE_CMM" in html


def test_dflash2_model_disables_legacy_mtp_and_migrates_stale_profile(model_root: Path, tmp_path: Path) -> None:
    # Qwen4-like package carrying both DFlash2 kernels AND legacy mtp_* manifest entries,
    # plus a stale profile override with `mtp: true` and `spec_draft_n_max: 3` (no `spec_type`).
    qwen4_pkg = _make_llm_package(model_root, name="qwen4-dflash-only")
    (qwen4_pkg / "kernels" / "qwen4exp.json").write_text("{}", encoding="utf-8")
    (qwen4_pkg / "kernels" / "manifest.json").write_text(
        json.dumps({"kernels": {"decode.group": {}, "mtp.t1": {}}}),
        encoding="utf-8",
    )
    _add_dflash2_kernels(qwen4_pkg)
    manifest_data = json.loads((qwen4_pkg / "model.json").read_text(encoding="utf-8"))
    manifest_data["profiles"]["default"]["spec_draft_n_max"] = 3
    manifest_data["profiles"]["default"]["spec_draft_sampling"] = "greedy"
    (qwen4_pkg / "model.json").write_text(json.dumps(manifest_data), encoding="utf-8")

    # Sibling non-DFlash2 MTP model must remain unaffected.
    mtp_only_pkg = _make_llm_package(model_root, name="qwen38-mtp-only")
    (mtp_only_pkg / "kernels" / "manifest.json").write_text(
        json.dumps({"kernels": {"decode.group": {}, "mtp.t1": {}}}),
        encoding="utf-8",
    )

    # 1) Verify scanner flags and auto-migrated llama-server preview argv (systemd backend)
    with _make_client(model_root, tmp_path / "preview") as preview_client:
        q4 = preview_client.get("/api/v1/models/qwen4-dflash-only").json()
        assert q4["dflash_supported"] is True
        assert q4["mtp_supported"] is False
        assert q4["ple_cmm_supported"] is True

        mtp_only = preview_client.get("/api/v1/models/qwen38-mtp-only").json()
        assert mtp_only["dflash_supported"] is False
        assert mtp_only["mtp_supported"] is True

        # Stale legacy `mtp: true` profile auto-migrates to draft-dflash (n_max=7) in preview
        prev = preview_client.post("/api/v1/models/qwen4-dflash-only/preview", json={})
        assert prev.status_code == 200, prev.text
        argv = prev.json()["argv"]
        assert argv[argv.index("--spec-type") + 1] == "draft-dflash"
        assert argv[argv.index("--spec-draft-n-max") + 1] == "7"
        assert "--spec-draft-sampling" not in argv

    # 2) Verify start, explicit legacy MTP rejection, profile healing, and non-DFlash2 MTP model
    settings = Settings(
        model_root=model_root,
        data_dir=tmp_path / "data",
        read_only=False,
        enable_control=True,
        process_backend="fake-subprocess",
    )
    with TestClient(create_app(settings)) as client:
        started = client.post("/api/v1/models/qwen4-dflash-only/start", json={})
        assert started.status_code == 200, started.text
        assert started.json()["job"]["spec_type"] == "draft-dflash"
        assert started.json()["job"]["mtp"] is False
        client.post("/api/v1/models/qwen4-dflash-only/stop", json={"timeout_seconds": 5})

        # Explicit draft-mtp or mtp=True on start or profile save is rejected with 400
        for payload in ({"spec_type": "draft-mtp"}, {"mtp": True}):
            bad_start = client.post("/api/v1/models/qwen4-dflash-only/start", json=payload)
            assert bad_start.status_code == 400
            assert "DFlash2" in bad_start.json()["detail"]["message"]

            bad_put = client.put("/api/v1/models/qwen4-dflash-only/profiles/default", json=payload)
            assert bad_put.status_code == 400
            assert "DFlash2" in bad_put.json()["detail"]["message"]

        # Saving unrelated fields heals the legacy profile on disk to draft-dflash
        healed = client.put(
            "/api/v1/models/qwen4-dflash-only/profiles/default",
            json={"context": 65536},
        )
        assert healed.status_code == 200, healed.text
        healed_prof = client.get("/api/v1/models/qwen4-dflash-only").json()["manifest"]["profiles"]["default"]
        assert healed_prof["spec_type"] == "draft-dflash"
        assert healed_prof["mtp"] is False
        assert healed_prof["spec_draft_n_max"] == 7
        assert "spec_draft_sampling" not in healed_prof

        # Non-DFlash2 MTP model still starts cleanly with draft-mtp
        ok_mtp = client.post("/api/v1/models/qwen38-mtp-only/start", json={"spec_type": "draft-mtp"})
        assert ok_mtp.status_code == 200, ok_mtp.text
        assert ok_mtp.json()["job"]["spec_type"] == "draft-mtp"
        assert ok_mtp.json()["job"]["mtp"] is True
        client.post("/api/v1/models/qwen38-mtp-only/stop", json={"timeout_seconds": 5})
