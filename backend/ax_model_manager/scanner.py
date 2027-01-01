from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .manifest import (
    ManifestResult,
    check_artifact,
    detect_kernel_parallels,
    infer_manifest,
    parse_manifest_file,
    validate_manifest,
)


def _looks_like_model(directory: Path) -> bool:
    """Ignore report/work directories that contain neither binaries nor model weights."""

    if (directory / "model.json").is_file():
        return True
    bin_dir = directory / "bin"
    if bin_dir.is_dir() and any(item.is_file() for item in bin_dir.glob("llama-*")):
        return True
    # Non-llama runtimes (e.g. axdiffusion-server) carry their own descriptor.
    if (directory / "axdiffusion.json").is_file():
        return True
    return any(
        item.is_file() and not item.name.lower().startswith("mmproj-")
        for item in directory.rglob("*.gguf")
    )


class ModelRootError(RuntimeError):
    pass


def _directory_stats(model_dir: Path) -> tuple[int, int]:
    total = 0
    count = 0
    root = model_dir.resolve(strict=False)
    for current, directories, files in os.walk(model_dir, followlinks=False):
        current_path = Path(current)
        # Do not descend into hidden/staging directories or symlinked directories.
        directories[:] = sorted(
            item for item in directories
            if not item.startswith(".") and item != ".staging"
            and not (current_path / item).is_symlink()
        )
        for filename in sorted(files):
            path = current_path / filename
            if filename.startswith("."):
                continue
            try:
                resolved = path.resolve(strict=False)
                if resolved != root and root not in resolved.parents:
                    continue
                total += resolved.stat().st_size
                count += 1
            except OSError:
                continue
    return total, count


def _artifact_reports(model_dir: Path, artifacts: dict[str, Any]) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    for key in ("binary", "model", "mmproj", "acoustic", "chat_template", "kernels"):
        reports.append(check_artifact(
            model_dir,
            key,
            artifacts.get(key),
            required=key in {"binary", "model"},
        ))
    return reports


def _mtp_supported(model_dir: Path) -> bool:
    """Whether the package ships an MTP kernel.

    Enabling speculative decoding on a package whose kernels manifest has no
    MTP entry makes llama-server abort at load time ("has no kernel for mtp.t1"),
    so the manager has to know before offering the toggle.
    """

    path = model_dir / "kernels" / "manifest.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    kernels = data.get("kernels") or {}
    names = kernels.keys() if isinstance(kernels, dict) else [
        item.get("name") for item in kernels if isinstance(item, dict)
    ]
    return any("mtp" in str(name).lower() for name in names)


def _dflash_supported(model_dir: Path) -> bool:
    """Whether the package ships DFlash2 speculative decoding kernels.

    DFlash2 packages ship ``kernels/dflash2-banks.json`` referencing their
    compiled ``.axmodel`` kernels (and/or a ``dflash`` entry in
    ``kernels/manifest.json``). Checking before launch prevents llama-server
    from aborting at load time on packages without DFlash2 artifacts.
    """

    kernels_dir = model_dir / "kernels"
    if not kernels_dir.is_dir():
        return False

    banks_path = kernels_dir / "dflash2-banks.json"
    if banks_path.is_file():
        try:
            data = json.loads(banks_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        kernels = data.get("kernels") if isinstance(data, dict) else None
        if isinstance(kernels, dict) and kernels:
            return all(
                isinstance(filename, str)
                and bool(filename)
                and (kernels_dir / filename).is_file()
                for filename in kernels.values()
            )
        return any(item.is_file() for item in kernels_dir.glob("*dflash*.axmodel"))

    manifest_path = kernels_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        kernels = data.get("kernels") or {}
        names = kernels.keys() if isinstance(kernels, dict) else [
            item.get("name") for item in kernels if isinstance(item, dict)
        ]
        if any("dflash" in str(name).lower() for name in names):
            return True

    return False


def _ple_cmm_supported(model_dir: Path) -> bool:
    """Whether the package uses Qwen4 PLE embeddings (GGML_AXERA_Q4E_PLE_CMM)."""

    kernels_dir = model_dir / "kernels"
    if not kernels_dir.is_dir():
        return False
    return (kernels_dir / "qwen4exp.json").is_file() or (kernels_dir / "ple.axmodel").is_file()


def _supported_parallels(model_dir: Path, manifest: dict[str, Any]) -> list[int]:
    """Return sorted multi-user concurrency tiers supported by this model package.

    Non-llama-server engines and single-stream specialized models (axdiffusion,
    llama-tts, ASR, VoxCPM2) always report ``[1]``. For general LLM packages,
    detect compiled batch4/8/16 kernels from ``kernels/`` and union any
    explicit ``parallel`` / ``max_parallel`` declarations in ``manifest``.
    """

    engine = manifest.get("engine")
    if engine not in {None, "", "llama-server"}:
        return [1]
    if manifest.get("runtime_type") == "task":
        return [1]

    raw_caps = manifest.get("capabilities")
    capabilities = {str(c).lower() for c in raw_caps} if isinstance(raw_caps, list) else set()
    artifacts = manifest.get("artifacts") if isinstance(manifest.get("artifacts"), dict) else {}
    ident = f"{manifest.get('id') or ''} {model_dir.name}".lower()
    if (
        "image_gen" in capabilities
        or "tts" in capabilities
        or ("audio" in capabilities and "text" not in capabilities)
        or artifacts.get("acoustic")
        or "voxcpm2" in ident
        or "asr" in ident
    ):
        return [1]

    parallels: set[int] = set(detect_kernel_parallels(model_dir))
    parallels.add(1)

    raw_profiles = manifest.get("profiles")
    if isinstance(raw_profiles, dict):
        for profile in raw_profiles.values():
            if not isinstance(profile, dict):
                continue
            value = profile.get("parallel")
            if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 16:
                parallels.add(value)

    explicit_max = manifest.get("max_parallel")
    if isinstance(explicit_max, int) and not isinstance(explicit_max, bool) and 1 <= explicit_max <= 16:
        parallels.add(explicit_max)
        for tier in (1, 4, 8, 16):
            if tier <= explicit_max:
                parallels.add(tier)

    return sorted(parallels)


def inspect_model_directory(
    model_root: Path,
    directory: Path,
    override_manifest: Path | None = None,
) -> dict[str, Any]:
    root = model_root.expanduser().resolve(strict=False)
    model_dir = directory.expanduser().resolve(strict=False)
    if model_dir != root and root not in model_dir.parents:
        raise ModelRootError(f"model directory escapes model root: {directory}")

    raw_relative_dir = directory.name
    errors: list[str] = []
    warnings: list[str] = []
    source = "draft"
    manifest: dict[str, Any] = {}
    inferred_axdiffusion = False

    package_manifest = override_manifest or directory / "model.json"
    if package_manifest.is_file():
        try:
            manifest = parse_manifest_file(package_manifest)
            source = "user" if override_manifest else "package"
        except ValueError as exc:
            errors.append(str(exc))
            source = "invalid"
            manifest = infer_manifest(model_dir)
    else:
        manifest = infer_manifest(model_dir)
        inferred_axdiffusion = manifest.get("engine") == "axdiffusion-server"
        if inferred_axdiffusion:
            warnings.append("model.json is missing; inferred from axdiffusion.json")
        else:
            warnings.append("model.json is missing; a draft manifest was inferred")

    result: ManifestResult = validate_manifest(manifest, model_dir)
    errors.extend(result.errors)
    warnings.extend(result.warnings)
    normalized = result.manifest if isinstance(result.manifest, dict) else {}
    artifacts = normalized.get("artifacts") if isinstance(normalized.get("artifacts"), dict) else {}
    artifact_reports = _artifact_reports(model_dir, artifacts)
    for report in artifact_reports:
        errors.extend(report["errors"])

    binary_report = next((item for item in artifact_reports if item["key"] == "binary"), None)
    if binary_report and binary_report["exists"] and not binary_report["executable"]:
        errors.append("artifact.binary is not executable")

    size_bytes, file_count = _directory_stats(model_dir)
    model_id = normalized.get("id") or raw_relative_dir
    valid = not errors
    runtime_type = str(normalized.get("runtime_type", "service"))
    # axdiffusion packages carry an authoritative descriptor (axdiffusion.json);
    # the inferred template is deterministic and safe to start without a manual
    # manifest review. Other draft manifests still require confirmation.
    ready_to_start = valid and (source != "draft" or inferred_axdiffusion) and runtime_type != "task"
    raw_api = normalized.get("api")
    api_type = raw_api.get("type") if isinstance(raw_api, dict) else None
    raw_profiles = normalized.get("profiles")
    profile_names = list(raw_profiles.keys()) if isinstance(raw_profiles, dict) else []
    raw_defaults = normalized.get("defaults")
    defaults = raw_defaults if isinstance(raw_defaults, dict) else {}
    raw_caps = normalized.get("capabilities")
    capabilities = raw_caps if isinstance(raw_caps, list) else ["text"]

    dflash_supported = _dflash_supported(model_dir)
    # Packages that ship DFlash2 (e.g. Qwen4) supersede legacy MTP in ax-model-manager:
    # expose only DFlash2 (and off) so legacy MTP cannot be selected accidentally.
    mtp_supported = False if dflash_supported else _mtp_supported(model_dir)
    supported_parallels = _supported_parallels(model_dir, normalized)

    return {
        "id": model_id,
        "name": normalized.get("name") or raw_relative_dir,
        "version": normalized.get("version") or "",
        "state": "discovered",
        "directory": str(directory),
        "relative_directory": raw_relative_dir,
        "manifest_source": source,
        "manifest_valid": result.valid,
        "manifest_review_required": source not in {"package", "user"} and not inferred_axdiffusion,
        "ready_to_start": ready_to_start,
        "valid": valid,
        "errors": sorted(set(errors)),
        "warnings": sorted(set(warnings)),
        "capabilities": capabilities,
        "api_type": api_type,
        "runtime_type": runtime_type,
        "max_context": normalized.get("max_context"),
        "defaults": defaults,
        "estimated_cmm_mb": normalized.get("estimated_cmm_mb"),
        "profiles": profile_names,
        "mtp_supported": mtp_supported,
        "dflash_supported": dflash_supported,
        "ple_cmm_supported": _ple_cmm_supported(model_dir),
        "supported_parallels": supported_parallels,
        "max_parallel": max(supported_parallels),
        "size_bytes": size_bytes,
        "file_count": file_count,
        "artifacts": artifact_reports,
        "manifest": normalized,
    }


def scan_models(
    model_root: Path,
    overrides_dir: Path | None = None,
) -> list[dict[str, Any]]:
    root = model_root.expanduser()
    if not root.is_dir():
        raise ModelRootError(f"model root does not exist or is not a directory: {root}")

    resolved_root = root.resolve(strict=False)
    models: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if entry.name.startswith(".") or entry.name == ".staging":
            continue
        if not entry.is_dir() and not entry.is_symlink():
            continue
        try:
            resolved_entry = entry.resolve(strict=False)
            if resolved_entry != resolved_root and resolved_root not in resolved_entry.parents:
                record = {
                    "id": entry.name,
                    "name": entry.name,
                    "version": "",
                    "state": "invalid",
                    "directory": str(entry),
                    "relative_directory": entry.name,
                    "manifest_source": "invalid",
                    "manifest_valid": False,
                    "manifest_review_required": True,
                    "ready_to_start": False,
                    "valid": False,
                    "errors": ["model directory symlink escapes model root"],
                    "warnings": [],
                    "capabilities": [],
                    "api_type": None,
                    "runtime_type": "service",
                    "max_context": None,
                    "defaults": {},
                    "estimated_cmm_mb": None,
                    "profiles": [],
                    "supported_parallels": [1],
                    "max_parallel": 1,
                    "size_bytes": 0,
                    "file_count": 0,
                    "artifacts": [],
                    "manifest": {},
                }
                models.append(record)
                continue
            if not entry.is_dir():
                continue
            if not _looks_like_model(entry):
                continue

            override_path = (
                overrides_dir / f"{entry.name}.json"
                if overrides_dir is not None
                else None
            )
            record = inspect_model_directory(
                root,
                entry,
                override_path if override_path and override_path.is_file() else None,
            )
            if record["id"] in seen_ids:
                record["valid"] = False
                record["ready_to_start"] = False
                record["errors"] = sorted(set(record["errors"] + [f"duplicate model id: {record['id']}"]))
            seen_ids.add(record["id"])
            models.append(record)
        except (OSError, ModelRootError) as exc:
            models.append({
                "id": entry.name,
                "name": entry.name,
                "version": "",
                "state": "invalid",
                "directory": str(entry),
                "relative_directory": entry.name,
                "manifest_source": "invalid",
                "manifest_valid": False,
                "manifest_review_required": True,
                "ready_to_start": False,
                "valid": False,
                "errors": [str(exc)],
                "warnings": [],
                "capabilities": [],
                "api_type": None,
                "runtime_type": "service",
                "max_context": None,
                "defaults": {},
                "estimated_cmm_mb": None,
                "profiles": [],
                "supported_parallels": [1],
                "max_parallel": 1,
                "size_bytes": 0,
                "file_count": 0,
                "artifacts": [],
                "manifest": {},
            })
    return models


def summary(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key not in {"manifest", "artifacts"}}
