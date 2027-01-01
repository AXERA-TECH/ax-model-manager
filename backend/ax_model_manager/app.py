from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

try:
    import httpx as _httpx
except ImportError:  # pragma: no cover - optional dependency on minimal board installs
    _httpx = None

from . import __version__
from .config import Settings, load_settings
from .downloader import DownloadEngine
from .jobs import Job, JobStore
from .manifest import (
    MAX_EXTRA_ARG_LENGTH,
    MAX_EXTRA_ARGS,
    PROTECTED_LLAMA_FLAGS,
    SPEC_TYPES,
    is_safe_id,
    validate_manifest,
)
from .process import (
    FakeSubprocessManager,
    ProcessSpec,
    RuntimeHandle,
    SystemdRunManager,
)
from .registry import RegistryClient, compare_models, is_safe_registry_id
from .scanner import ModelRootError, scan_models, summary


class SamplingInput(BaseModel):
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_k: int | None = Field(default=None, ge=0, le=1_000_000)
    top_p: float | None = Field(default=None, ge=0, le=1)
    min_p: float | None = Field(default=None, ge=0, le=1)
    repeat_last_n: int | None = Field(default=None, ge=0, le=1_000_000)
    repeat_penalty: float | None = Field(default=None, ge=0, le=10)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)


UNSET_ALLOWED_FIELDS = {
    "batch", "ubatch", "cache_prompt", "cache_ram", "ctxcp", "cache_reuse",
    "kv_unified", "jinja", "mtp", "spec_type", "reasoning_preserve", "ple_cmm",
    "image_max_tokens", "spec_draft_n_max", "spec_draft_sampling",
    "parallel", "threads", "http_threads", "sampling", "extra_args",
}


def _resolve_spec_type(profile: dict[str, Any]) -> str | None:
    spec_type = profile.get("spec_type")
    if spec_type in SPEC_TYPES:
        return str(spec_type)
    if "mtp" in profile:
        return "draft-mtp" if profile["mtp"] else "none"
    return None


def _is_dflash_only(record: dict[str, Any]) -> bool:
    return bool(record.get("dflash_supported", False)) and not bool(record.get("mtp_supported", False))


def _upgrade_legacy_mtp_profile(
    profile: dict[str, Any],
    *,
    override_n_max: bool = False,
    override_sampling: bool = False,
) -> dict[str, Any]:
    """Migrate a stale legacy profile (`mtp: true` without `spec_type`) to DFlash2."""

    migrated = dict(profile)
    migrated["spec_type"] = "draft-dflash"
    migrated["mtp"] = False
    if not override_n_max:
        current_n_max = migrated.get("spec_draft_n_max")
        if current_n_max is None or (isinstance(current_n_max, int) and current_n_max <= 3):
            migrated["spec_draft_n_max"] = 7
    if not override_sampling:
        migrated.pop("spec_draft_sampling", None)
    return migrated


def _merge_profile_for_record(
    base_profile: dict[str, Any],
    overrides: dict[str, Any],
    record: dict[str, Any],
) -> dict[str, Any]:
    merged = _merge_profile(base_profile, overrides)
    unset = set(overrides.get("unset_fields") or [])
    explicit_spec = (
        overrides.get("spec_type") is not None
        or overrides.get("mtp") is not None
        or "spec_type" in unset
        or "mtp" in unset
    )
    if (
        _is_dflash_only(record)
        and not explicit_spec
        and not base_profile.get("spec_type")
        and base_profile.get("mtp") is True
    ):
        merged = _upgrade_legacy_mtp_profile(
            merged,
            override_n_max=overrides.get("spec_draft_n_max") is not None,
            override_sampling=overrides.get("spec_draft_sampling") is not None,
        )
    return merged


def _merge_profile(
    base_profile: dict[str, Any],
    overrides: dict[str, Any],
) -> dict[str, Any]:
    profile = dict(base_profile)
    for field_name in overrides.get("unset_fields") or []:
        profile.pop(field_name, None)
    profile.update({
        key: value
        for key, value in overrides.items()
        if value is not None and key not in {"sampling", "unset_fields"}
    })
    if overrides.get("spec_type") is not None:
        profile["spec_type"] = overrides["spec_type"]
        profile["mtp"] = overrides["spec_type"] == "draft-mtp"
    elif overrides.get("mtp") is not None:
        profile["mtp"] = bool(overrides["mtp"])
        profile["spec_type"] = "draft-mtp" if overrides["mtp"] else "none"
    if overrides.get("sampling") is not None:
        profile["sampling"] = {
            **profile.get("sampling", {}),
            **{
                key: value
                for key, value in overrides["sampling"].items()
                if value is not None
            },
        }
    return profile


def _validate_extra_args_list(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    if len(value) > MAX_EXTRA_ARGS:
        raise ValueError(f"extra_args allows at most {MAX_EXTRA_ARGS} tokens")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_EXTRA_ARG_LENGTH:
            raise ValueError("each extra_args item must be a non-empty string within length limits")
        if any(ch in item for ch in ("\x00", "\n", "\r")):
            raise ValueError("extra_args cannot contain control characters")
        flag_head = item.split("=", 1)[0]
        if flag_head in PROTECTED_LLAMA_FLAGS:
            raise ValueError(f"extra_args cannot override protected flag {flag_head}")
        cleaned.append(item)
    return cleaned


def _validate_unset_fields_list(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    unknown = sorted(set(value) - UNSET_ALLOWED_FIELDS)
    if unknown:
        raise ValueError(f"unsupported unset_fields: {', '.join(unknown)}")
    return list(dict.fromkeys(value))


class StartRequest(BaseModel):
    profile: str = "default"
    port: int | None = Field(default=None, ge=1, le=65535)
    force: bool = False
    debug_busy: bool = False
    context: int | None = Field(default=None, ge=1024, le=100_000_000)
    batch: int | None = Field(default=None, ge=1, le=1_000_000)
    ubatch: int | None = Field(default=None, ge=1, le=1_000_000)
    cache_prompt: bool | None = None
    cache_ram: int | None = Field(default=None, ge=-1, le=1_000_000)
    ctxcp: int | None = Field(default=None, ge=0, le=128)
    cache_reuse: int | None = Field(default=None, ge=0, le=1_000_000)
    kv_unified: bool | None = None
    jinja: bool | None = None
    mtp: bool | None = None
    spec_type: str | None = Field(default=None, pattern="^(none|draft-mtp|draft-dflash)$")
    spec_draft_n_max: int | None = Field(default=None, ge=1, le=16)
    spec_draft_sampling: str | None = Field(default=None, pattern="^(greedy|probabilistic)$")
    metrics: bool | None = None
    reasoning: str | None = Field(default=None, pattern="^(off|on|auto)$")
    reasoning_effort: str | None = Field(
        default=None,
        pattern="^(default|off|low|medium|high|xhigh)$",
    )
    reasoning_preserve: bool | None = None
    ple_cmm: str | None = Field(default=None, pattern="^(default|auto|on|off)$")
    image_max_tokens: int | None = Field(default=None, ge=0, le=100_000)
    parallel: int | None = Field(default=None, ge=1, le=16)
    threads: int | None = Field(default=None, ge=1, le=1024)
    http_threads: int | None = Field(default=None, ge=1, le=1024)
    extra_args: list[str] | None = None
    unset_fields: list[str] | None = None
    sampling: SamplingInput | None = None

    @field_validator("extra_args")
    @classmethod
    def check_extra_args(cls, value: list[str] | None) -> list[str] | None:
        return _validate_extra_args_list(value)

    @field_validator("unset_fields")
    @classmethod
    def check_unset_fields(cls, value: list[str] | None) -> list[str] | None:
        return _validate_unset_fields_list(value)


class ConfigUpdateRequest(BaseModel):
    model_root: str | None = Field(default=None, min_length=1)
    max_running_models: int | None = Field(default=None, ge=1, le=10)


class ConfigValidateRequest(BaseModel):
    model_root: str = Field(min_length=1)


class StopRequest(BaseModel):
    mode: str = "block"
    timeout_seconds: int = Field(default=5, ge=1, le=3600)
    force: bool = False
    reason: str = "user_stop"


class SwitchRequest(StartRequest):
    stop_timeout_seconds: int = Field(default=15, ge=1, le=600)


class RestartRequest(StartRequest):
    stop_timeout_seconds: int = Field(default=15, ge=1, le=600)


class ProfileInput(BaseModel):
    context: int | None = Field(default=None, ge=1024, le=100_000_000)
    batch: int | None = Field(default=None, ge=1, le=1_000_000)
    ubatch: int | None = Field(default=None, ge=1, le=1_000_000)
    cache_prompt: bool | None = None
    cache_ram: int | None = Field(default=None, ge=-1, le=1_000_000)
    ctxcp: int | None = Field(default=None, ge=0, le=128)
    cache_reuse: int | None = Field(default=None, ge=0, le=1_000_000)
    kv_unified: bool | None = None
    jinja: bool | None = None
    mtp: bool | None = None
    spec_type: str | None = Field(default=None, pattern="^(none|draft-mtp|draft-dflash)$")
    spec_draft_n_max: int | None = Field(default=None, ge=1, le=16)
    spec_draft_sampling: str | None = Field(default=None, pattern="^(greedy|probabilistic)$")
    metrics: bool | None = None
    reasoning: str | None = Field(default=None, pattern="^(off|on|auto)$")
    reasoning_effort: str | None = Field(
        default=None,
        pattern="^(default|off|low|medium|high|xhigh)$",
    )
    reasoning_preserve: bool | None = None
    ple_cmm: str | None = Field(default=None, pattern="^(default|auto|on|off)$")
    image_max_tokens: int | None = Field(default=None, ge=0, le=100_000)
    parallel: int | None = Field(default=None, ge=1, le=16)
    threads: int | None = Field(default=None, ge=1, le=1024)
    http_threads: int | None = Field(default=None, ge=1, le=1024)
    extra_args: list[str] | None = None
    unset_fields: list[str] | None = None
    port: int | None = Field(default=None, ge=1, le=65_535)
    startup_timeout_seconds: int | None = Field(default=None, ge=1, le=86_400)
    sampling: SamplingInput | None = None

    @field_validator("extra_args")
    @classmethod
    def check_extra_args(cls, value: list[str] | None) -> list[str] | None:
        return _validate_extra_args_list(value)

    @field_validator("unset_fields")
    @classmethod
    def check_unset_fields(cls, value: list[str] | None) -> list[str] | None:
        return _validate_unset_fields_list(value)


def resolve_model_root(
    value: str,
    data_dir: Path,
) -> tuple[Path | None, list[str]]:
    """Validate a user-provided model root without trusting arbitrary paths."""

    errors: list[str] = []
    raw = str(value or "").strip()
    if not raw:
        return None, ["model_root is empty"]

    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        errors.append("model_root must be an absolute path")

    resolved = candidate.resolve(strict=False)
    data = data_dir.expanduser().resolve(strict=False)
    if str(resolved) == "/":
        errors.append("model_root cannot be /")
    if resolved == data or data in resolved.parents or resolved in data.parents:
        errors.append("model_root cannot overlap the manager data directory")

    if not errors:
        if not resolved.exists():
            errors.append(f"model_root does not exist: {resolved}")
        elif not resolved.is_dir():
            errors.append(f"model_root is not a directory: {resolved}")
        elif not os.access(resolved, os.R_OK):
            errors.append(f"model_root is not readable: {resolved}")

    return resolved, errors


class ProfileDuplicateRequest(BaseModel):
    target: str = Field(min_length=1, max_length=128)


class ConcurrentStreamSlotRequest(BaseModel):
    slot: int | None = Field(default=None, ge=0, le=1023)
    body: dict[str, Any]


class ConcurrentStreamRequest(BaseModel):
    target_url: str = Field(min_length=1, max_length=2048)
    api_key: str = Field(default="", max_length=4096)
    requests: list[ConcurrentStreamSlotRequest] = Field(min_length=1, max_length=32)


CONCURRENT_STREAM_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
}


def _validate_concurrent_target_url(target_url: str, request: Request) -> str:
    """Strict SSRF whitelist guard for /api/v1/concurrent-stream."""

    raw = str(target_url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail="forbidden target_url",
            headers=CONCURRENT_STREAM_CORS_HEADERS,
        ) from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise HTTPException(
            status_code=403,
            detail="target_url scheme must be http or https",
            headers=CONCURRENT_STREAM_CORS_HEADERS,
        )
    if parsed.username is not None or parsed.password is not None:
        raise HTTPException(
            status_code=403,
            detail="target_url cannot contain credentials",
            headers=CONCURRENT_STREAM_CORS_HEADERS,
        )
    try:
        _ = parsed.port
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail="invalid target_url port",
            headers=CONCURRENT_STREAM_CORS_HEADERS,
        ) from exc

    hostname = (parsed.hostname or "").strip().lower()
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    request_host = (request.url.hostname or "").strip().lower()
    if request_host:
        allowed_hosts.add(request_host)
    if not hostname or hostname not in allowed_hosts:
        raise HTTPException(
            status_code=403,
            detail=f"target_url host not allowed: {hostname or '<empty>'}",
            headers=CONCURRENT_STREAM_CORS_HEADERS,
        )

    path = parsed.path or ""
    if (
        "\\" in path
        or any(ch in path for ch in ("\x00", "\r", "\n"))
        or any(seg == ".." for seg in path.split("/"))
        or not (path.endswith("/chat/completions") or path.endswith("/completions"))
    ):
        raise HTTPException(
            status_code=403,
            detail="target_url path must end with /chat/completions or /completions",
            headers=CONCURRENT_STREAM_CORS_HEADERS,
        )
    return raw


def _concurrent_upstream_headers(api_key: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }
    key = str(api_key or "").strip()
    if key:
        headers["Authorization"] = key if key.lower().startswith("bearer ") else f"Bearer {key}"
    return headers


def _parse_sse_data_line(line: str) -> tuple[str, Any]:
    """Classify one SSE line: ('skip', None), ('done', None), or ('chunk', obj)."""

    stripped = line.rstrip("\r\n")
    if not stripped or stripped.startswith(":"):
        return "skip", None
    if not stripped.startswith("data:"):
        return "skip", None
    raw = stripped[5:].strip()
    if not raw:
        return "skip", None
    if raw == "[DONE]":
        return "done", None
    try:
        return "chunk", json.loads(raw)
    except json.JSONDecodeError:
        return "skip", None


async def _stream_slot_httpx(
    client: Any,
    target_url: str,
    headers: dict[str, str],
    slot_id: int,
    slot_body: dict[str, Any],
    queue: asyncio.Queue[dict[str, Any] | None],
) -> None:
    slot_t0 = time.monotonic()
    await queue.put({"slot": slot_id, "type": "start", "ts_ms": int(time.time() * 1000)})
    body_bytes = json.dumps(slot_body, ensure_ascii=False).encode("utf-8")
    try:
        async with client.stream("POST", target_url, headers=headers, content=body_bytes) as response:
            status = int(response.status_code)
            if status >= 400:
                raw_err = await response.aread()
                message = raw_err.decode("utf-8", errors="replace").strip()[:1000] or f"HTTP {status}"
                await queue.put({
                    "slot": slot_id,
                    "type": "error",
                    "status": status,
                    "message": message,
                })
                return

            content_type = (response.headers.get("content-type") or "").lower()
            if "application/json" in content_type:
                raw_body = await response.aread()
                try:
                    parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
                except json.JSONDecodeError as exc:
                    await queue.put({
                        "slot": slot_id,
                        "type": "error",
                        "status": 502,
                        "message": f"invalid JSON response: {exc}",
                    })
                    return
                await queue.put({"slot": slot_id, "type": "chunk", "data": parsed})
                elapsed_ms = int((time.monotonic() - slot_t0) * 1000)
                await queue.put({"slot": slot_id, "type": "done", "elapsed_ms": elapsed_ms})
                return

            async for line in response.aiter_lines():
                kind, payload = _parse_sse_data_line(line)
                if kind == "done":
                    break
                if kind == "chunk":
                    await queue.put({"slot": slot_id, "type": "chunk", "data": payload})

            elapsed_ms = int((time.monotonic() - slot_t0) * 1000)
            await queue.put({"slot": slot_id, "type": "done", "elapsed_ms": elapsed_ms})
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await queue.put({
            "slot": slot_id,
            "type": "error",
            "status": 502,
            "message": str(exc) or exc.__class__.__name__,
        })


def _stream_slot_stdlib_sync(
    loop: asyncio.AbstractEventLoop,
    target_url: str,
    headers: dict[str, str],
    slot_id: int,
    slot_body: dict[str, Any],
    queue: asyncio.Queue[dict[str, Any] | None],
    cancel_event: threading.Event,
    active_conns: set[Any],
    conns_lock: threading.Lock,
) -> None:
    def emit(event: dict[str, Any]) -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(queue.put_nowait, event)

    slot_t0 = time.monotonic()
    emit({"slot": slot_id, "type": "start", "ts_ms": int(time.time() * 1000)})
    parsed = urllib.parse.urlsplit(target_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    body_bytes = json.dumps(slot_body, ensure_ascii=False).encode("utf-8")

    conn: http.client.HTTPConnection | None = None
    try:
        if parsed.scheme.lower() == "https":
            conn = http.client.HTTPSConnection(
                host,
                port,
                timeout=10.0,
                context=ssl.create_default_context(),
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=10.0)
        with conns_lock:
            if cancel_event.is_set():
                conn.close()
                return
            active_conns.add(conn)

        conn.request("POST", path, body=body_bytes, headers=headers)
        response = conn.getresponse()
        if conn.sock is not None:
            conn.sock.settimeout(None)
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        status = int(response.status)
        if status >= 400:
            raw_err = response.read(4096)
            message = raw_err.decode("utf-8", errors="replace").strip()[:1000] or f"HTTP {status}"
            emit({
                "slot": slot_id,
                "type": "error",
                "status": status,
                "message": message,
            })
            return

        content_type = (response.getheader("Content-Type") or "").lower()
        if "application/json" in content_type:
            raw_body = response.read()
            if cancel_event.is_set():
                return
            try:
                parsed_json = json.loads(raw_body.decode("utf-8", errors="replace"))
            except json.JSONDecodeError as exc:
                emit({
                    "slot": slot_id,
                    "type": "error",
                    "status": 502,
                    "message": f"invalid JSON response: {exc}",
                })
                return
            emit({"slot": slot_id, "type": "chunk", "data": parsed_json})
            elapsed_ms = int((time.monotonic() - slot_t0) * 1000)
            emit({"slot": slot_id, "type": "done", "elapsed_ms": elapsed_ms})
            return

        buf = bytearray()
        done_marker = False
        while not cancel_event.is_set():
            chunk = response.read1(4096)
            if not chunk:
                break
            buf.extend(chunk)
            while b"\n" in buf:
                nl = buf.index(b"\n")
                raw_line = bytes(buf[:nl]).decode("utf-8", errors="replace")
                del buf[: nl + 1]
                kind, payload = _parse_sse_data_line(raw_line)
                if kind == "done":
                    done_marker = True
                    break
                if kind == "chunk":
                    emit({"slot": slot_id, "type": "chunk", "data": payload})
            if done_marker:
                break

        if not cancel_event.is_set() and not done_marker and buf:
            kind, payload = _parse_sse_data_line(bytes(buf).decode("utf-8", errors="replace"))
            if kind == "chunk":
                emit({"slot": slot_id, "type": "chunk", "data": payload})

        if not cancel_event.is_set():
            elapsed_ms = int((time.monotonic() - slot_t0) * 1000)
            emit({"slot": slot_id, "type": "done", "elapsed_ms": elapsed_ms})
    except Exception as exc:
        if not cancel_event.is_set():
            emit({
                "slot": slot_id,
                "type": "error",
                "status": 502,
                "message": str(exc) or exc.__class__.__name__,
            })
    finally:
        if conn is not None:
            with conns_lock:
                active_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass


def _validate_parallel_for_record(record: dict[str, Any], profile: dict[str, Any]) -> int:
    """Reject requested parallel > max_parallel with an actionable HTTP 400."""

    requested_parallel = int(profile.get("parallel") or 1)
    max_parallel = int(record.get("max_parallel") or 1)
    supported = record.get("supported_parallels") or [1]
    if requested_parallel > 1 and requested_parallel > max_parallel:
        supported_text = ", ".join(str(item) for item in supported)
        raise HTTPException(
            status_code=400,
            detail={
                "message": (
                    f"requested parallel={requested_parallel} exceeds model "
                    f"max_parallel={max_parallel}"
                ),
                "hint": f"supported concurrency levels for this model: [{supported_text}]",
                "max_parallel": max_parallel,
                "supported_parallels": supported,
            },
        )
    return requested_parallel


RESOURCE_MAX_PATHS = {
    "cpu_percent": ("cpu_percent",),
    "cpu_load_1m": ("load", "1"),
    "os_used_kb": ("os_memory", "used_kb"),
    "cmm_used_kb": ("cmm", "used_kb"),
    "ddr_bw_gbps": ("ddr", "used_bw_gbps"),
    "rx_mbps": ("net", "rx_mbps"),
    "tx_mbps": ("net", "tx_mbps"),
    "npu_temp_c": ("npu_max_temp_c",),
    "llama_rss_kb": ("llama", "rss_kb"),
}


def read_cpu_times(path: str = "/proc/stat") -> tuple[int, int] | None:
    """Read aggregate CPU busy/total jiffies from procfs."""

    try:
        with open(path, encoding="ascii") as handle:
            for line in handle:
                if not line.startswith("cpu "):
                    continue
                values = line.split()[1:]
                numbers = [int(value) for value in values[:8]]
                if len(numbers) < 4:
                    return None
                user, nice, system, idle = numbers[:4]
                iowait = numbers[4] if len(numbers) > 4 else 0
                irq = numbers[5] if len(numbers) > 5 else 0
                softirq = numbers[6] if len(numbers) > 6 else 0
                steal = numbers[7] if len(numbers) > 7 else 0
                busy = user + nice + system + irq + softirq + steal
                total = busy + idle + iowait
                return busy, total
    except (OSError, ValueError):
        return None
    return None


def cpu_percent_between(previous: tuple[int, int] | None, current: tuple[int, int] | None) -> float | None:
    if not previous or not current:
        return None
    busy_delta = current[0] - previous[0]
    total_delta = current[1] - previous[1]
    if busy_delta < 0 or total_delta <= 0:
        return None
    return round(min(100.0, busy_delta / total_delta * 100.0), 2)


def value_at_path(value: Any, path: tuple[str, ...]) -> float | None:
    current = value
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    if isinstance(current, bool) or not isinstance(current, (int, float)):
        return None
    return float(current)


_runtime_context_cache: dict[int, tuple[float, int | None]] = {}


def runtime_context(port: int | None, ttl: float = 5.0) -> int | None:
    """Return the live ``n_ctx`` of a llama-server runtime, or None when unknown.

    The manager only links to LiteWebUI; the UI needs the real context window
    to size its client-side token budget. ``/props`` is the authoritative
    source because it reflects the actual ``-c`` the server was started with.
    """

    if not port:
        return None
    now = time.monotonic()
    cached = _runtime_context_cache.get(port)
    if cached is not None and now - cached[0] < ttl:
        return cached[1]
    value: int | None = None
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{int(port)}/props", timeout=2
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
        value = int((payload.get("default_generation_settings") or {}).get("n_ctx") or 0) or None
    except (OSError, ValueError):
        value = None
    _runtime_context_cache[int(port)] = (now, value)
    return value


def job_payload(job: Job) -> dict[str, Any]:
    """Public job view plus the live context window of its runtime."""

    payload = job.public()
    payload["context"] = runtime_context(job.port)
    return payload


LITEWEBUI_BASE = "http://127.0.0.1:18100"
_LITEWEBUI_FEATURES = {
    # Marker in the minified bundle -> user-facing capability. Property names
    # and string literals survive minification, local function names do not.
    "context_detect": "detectServerContext",
    "copy_fallback": 'execCommand("copy")',
}
_litewebui_cache: dict[str, Any] = {"bundle": None, "expires_at": 0.0, "payload": None}


def litewebui_status(base: str = LITEWEBUI_BASE) -> dict[str, Any]:
    """Report whether the optional LiteWebUI frontend is deployed and current.

    LiteWebUI is a separate static app (usually :18100) that the manager only
    links to, so its version drifts independently. Older bundles neither
    detect the runtime context window nor fall back for copy on plain HTTP,
    which is why users see an 8K context and broken copy buttons.
    """

    now = time.monotonic()
    cached = _litewebui_cache
    if cached["payload"] is not None and now < cached["expires_at"]:
        return cached["payload"]

    status: dict[str, Any] = {
        "installed": False,
        "url": "http://<board-ip>:18100/",
        "bundle": None,
        "features": {name: False for name in _LITEWEBUI_FEATURES},
        "detail": "not installed or not reachable on :18100",
    }
    try:
        with urllib.request.urlopen(f"{base}/", timeout=3) as response:
            html = response.read(65536).decode("utf-8", errors="replace")
        match = re.search(r"assets/(index-[A-Za-z0-9_-]+\.js)", html)
        bundle = match.group(1) if match else None
        status.update({"installed": True, "bundle": bundle, "detail": "ok"})
        if bundle:
            with urllib.request.urlopen(
                f"{base}/assets/{bundle}", timeout=10
            ) as response:
                script = response.read().decode("utf-8", errors="replace")
            for name, marker in _LITEWEBUI_FEATURES.items():
                status["features"][name] = marker in script
            missing = [name for name, ok in status["features"].items() if not ok]
            if missing:
                status["detail"] = (
                    "outdated build, missing: " + ", ".join(sorted(missing))
                )
    except (OSError, ValueError) as exc:
        status["detail"] = f"probe failed: {exc}"

    _litewebui_cache.update(
        bundle=status["bundle"], expires_at=now + 30.0, payload=status
    )
    return status


def create_app(settings: Settings | None = None) -> FastAPI:
    selected = settings or load_settings()
    app = FastAPI(
        title="AXERA Model Manager",
        version=__version__,
        description="AXERA board model discovery and lifecycle manager.",
    )
    app.state.settings = selected
    app.state.jobs = JobStore(Path(selected.data_dir))
    managers = {
        "fake-subprocess": FakeSubprocessManager(),
        "systemd": SystemdRunManager(),
    }
    app.state.process_manager = managers.get(selected.process_backend)
    app.state.resource_state = {
        "lock": threading.Lock(),
        "last_cpu_times": read_cpu_times(),
        "max": {name: None for name in RESOURCE_MAX_PATHS},
        "max_reset_at": None,
        "sample_count": 0,
    }
    app.state.lifecycle_lock = threading.Lock()
    app.state.audit_lock = threading.Lock()

    def failure_code(message: str | None) -> str:
        text = str(message or "").lower()
        if "did not become ready" in text or "timeout" in text:
            return "startup_timeout"
        if "out of memory" in text or "oom" in text or "cannot allocate" in text:
            return "out_of_memory"
        if "no free llama-server port" in text or "address already in use" in text:
            return "port_conflict"
        if "binary or model artifact is missing" in text:
            return "artifact_missing"
        if "not executable" in text:
            return "binary_not_executable"
        if "exited before becoming ready" in text:
            return "runtime_exited"
        if "unauthorized" in text:
            return "unauthorized"
        return "runtime_error"

    if selected.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(selected.allowed_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "mode": "read-only" if app.state.settings.read_only else "control-enabled",
        }

    @app.get("/api/v1/config")
    async def config() -> dict[str, Any]:
        return app.state.settings.public_dict()

    # Scanning every model package (including the 32 GB H3 directory) costs
    # hundreds of milliseconds. Package metadata changes rarely, so cache the
    # scan briefly for the polling UI; explicit scans and mutations invalidate.
    scan_cache: dict[str, Any] = {"key": None, "expires_at": 0.0, "records": []}
    SCAN_CACHE_TTL = 10.0

    def invalidate_scan_cache() -> None:
        scan_cache["expires_at"] = 0.0

    app.state.registry = RegistryClient(selected, Path(selected.data_dir))
    app.state.downloads = DownloadEngine(
        selected,
        app.state.registry,
        Path(selected.data_dir),
        on_installed=lambda _model_id: invalidate_scan_cache(),
    )

    def cached_scan_models(
        model_root: Path,
        overrides_dir: Path | None = None,
        *,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        key = (str(model_root), str(overrides_dir) if overrides_dir is not None else None)
        now = time.monotonic()
        if not force and scan_cache["key"] == key and now < scan_cache["expires_at"]:
            return [dict(item) for item in scan_cache["records"]]
        records = scan_models(model_root, overrides_dir)
        scan_cache.update(key=key, expires_at=now + SCAN_CACHE_TTL, records=records)
        return [dict(item) for item in records]

    @app.get("/api/v1/models")
    async def models() -> dict[str, Any]:
        try:
            records = cached_scan_models(
                Path(app.state.settings.model_root),
                Path(app.state.settings.data_dir) / "models",
            )
        except ModelRootError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        rows = []
        for item in records:
            row = summary(item)
            active = app.state.jobs.active_for_model(str(item["id"]))
            stopping = any(
                job.model_id == str(item["id"]) and job.state == "stopping"
                for job in app.state.jobs.active()
            )
            row["stopping"] = stopping
            if active:
                row["state"] = active.state
                row["active_job"] = job_payload(active)
            else:
                row["active_job"] = None
            rows.append(row)
        return {
            "count": len(records),
            "valid_count": sum(1 for item in records if item["valid"]),
            "models": rows,
        }

    @app.post("/api/v1/models/scan")
    async def scan_model_root(request: Request) -> dict[str, Any]:
        """Rescan the configured model root without changing it."""

        try:
            records = cached_scan_models(
                Path(request.app.state.settings.model_root),
                Path(request.app.state.settings.data_dir) / "models",
                force=True,
            )
        except ModelRootError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        errors = [
            {"id": item["id"], "errors": item["errors"]}
            for item in records
            if item["errors"]
        ]
        return {
            "model_root": str(request.app.state.settings.model_root),
            "count": len(records),
            "valid_count": sum(1 for item in records if item["valid"]),
            "ready_to_start_count": sum(
                1 for item in records if item["ready_to_start"]
            ),
            "errors": errors,
            "scanned_at": time.time(),
        }

    def find_model(model_id: str) -> dict[str, Any]:
        try:
            records = cached_scan_models(
                Path(app.state.settings.model_root),
                Path(app.state.settings.data_dir) / "models",
            )
        except ModelRootError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        for record in records:
            if record["id"] == model_id:
                return record
        raise HTTPException(status_code=404, detail=f"model not found: {model_id}")

    @app.get("/api/v1/models/{model_id}")
    async def model_detail(model_id: str) -> dict[str, Any]:
        record = find_model(model_id)
        active = app.state.jobs.active_for_model(model_id)
        record["stopping"] = any(
            job.model_id == model_id and job.state == "stopping"
            for job in app.state.jobs.active()
        )
        if active:
            record["state"] = active.state
            record["active_job"] = job_payload(active)
        else:
            record["active_job"] = None
        record["recent_jobs"] = [
            job.public()
            for job in app.state.jobs.list()
            if job.model_id == model_id
        ][:10]
        return record

    @app.get("/api/v1/models/{model_id}/manifest")
    async def model_manifest(model_id: str) -> dict[str, Any]:
        record = find_model(model_id)
        return {
            "id": record["id"],
            "source": record["manifest_source"],
            "valid": record["manifest_valid"],
            "review_required": record["manifest_review_required"],
            "errors": record["errors"],
            "warnings": record["warnings"],
            "manifest": record["manifest"],
        }

    @app.get("/api/v1/models/{model_id}/validate")
    async def validate_model(model_id: str) -> dict[str, Any]:
        record = find_model(model_id)
        return {
            "id": record["id"],
            "valid": record["valid"],
            "ready_to_start": record["ready_to_start"],
            "errors": record["errors"],
            "warnings": record["warnings"],
            "artifacts": record["artifacts"],
        }

    def require_control(request: Request) -> None:
        if not request.app.state.settings.enable_control:
            raise HTTPException(status_code=404, detail="control endpoints are disabled")

    @app.post(
        "/api/v1/config/validate",
    )
    async def validate_config(
        body: ConfigValidateRequest,
        request: Request,
    ) -> dict[str, Any]:
        data_dir = Path(request.app.state.settings.data_dir)
        model_root, errors = resolve_model_root(body.model_root, data_dir)
        payload: dict[str, Any] = {
            "valid": not errors,
            "model_root": str(model_root) if model_root is not None else body.model_root,
            "errors": errors,
        }
        if not errors and model_root is not None:
            try:
                records = cached_scan_models(model_root, data_dir / "models")
                payload.update({
                    "model_count": len(records),
                    "valid_count": sum(1 for item in records if item["valid"]),
                    "ready_to_start_count": sum(
                        1 for item in records if item["ready_to_start"]
                    ),
                })
            except ModelRootError as exc:
                payload["valid"] = False
                payload["errors"] = [str(exc)]
        return payload

    @app.put(
        "/api/v1/config",
        dependencies=[Depends(require_control)],
    )
    async def update_config(body: ConfigUpdateRequest, request: Request) -> dict[str, Any]:
        if body.model_root is None and body.max_running_models is None:
            raise HTTPException(
                status_code=400,
                detail="provide model_root or max_running_models",
            )

        active_runtimes = [
            job for job in request.app.state.jobs.active()
            if job.action == "start"
        ]
        if (
            body.max_running_models is not None
            and body.max_running_models < len(active_runtimes)
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "cannot set limit below active runtime count",
                    "active_runtime_count": len(active_runtimes),
                },
            )

        new_model_root: Path | None = None
        if body.model_root is not None:
            candidate, errors = resolve_model_root(
                body.model_root,
                Path(app.state.settings.data_dir),
            )
            if errors or candidate is None:
                raise HTTPException(
                    status_code=400,
                    detail={"message": "invalid model_root", "errors": errors},
                )
            current_root = Path(app.state.settings.model_root).expanduser().resolve(
                strict=False
            )
            if candidate != current_root and active_runtimes:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "stop running models before changing model_root",
                        "active_runtime_count": len(active_runtimes),
                    },
                )
            if candidate != current_root and app.state.downloads.has_active_jobs():
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "pause or cancel active downloads before changing model_root",
                    },
                )
            new_model_root = candidate

        config_path = Path(app.state.settings.config_path)
        try:
            values = {}
            if config_path.is_file():
                values = json.loads(config_path.read_text(encoding="utf-8"))
            if new_model_root is not None:
                values["model_root"] = str(new_model_root)
            if body.max_running_models is not None:
                values["max_running_models"] = body.max_running_models
            config_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = config_path.with_suffix(config_path.suffix + ".tmp")
            temporary.write_text(
                json.dumps(values, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            # The config contains the bearer token and is replaced through a
            # sibling temporary file. Keep it private even on installations
            # that were originally created with a permissive umask.
            os.chmod(temporary, 0o600)
            os.replace(temporary, config_path)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=503, detail=f"cannot save config: {exc}") from exc

        invalidate_scan_cache()
        replacements: dict[str, Any] = {}
        if new_model_root is not None:
            replacements["model_root"] = new_model_root
        if body.max_running_models is not None:
            replacements["max_running_models"] = body.max_running_models
        app.state.settings = replace(app.state.settings, **replacements)
        app.state.downloads.update_settings(app.state.settings)
        audit(
            request,
            "config_updated",
            model_root=(
                str(new_model_root)
                if new_model_root is not None
                else str(app.state.settings.model_root)
            ),
            max_running_models=app.state.settings.max_running_models,
            config_path=str(config_path),
        )
        return app.state.settings.public_dict()

    @app.post(
        "/api/v1/models/{model_id}/manifest/confirm",
        dependencies=[Depends(require_control)],
    )
    async def confirm_manifest(model_id: str, request: Request) -> dict[str, Any]:
        record = find_model(model_id)
        if record["manifest_source"] == "user":
            return {"model": model_id, "source": "user", "changed": False}
        if not record["manifest_valid"]:
            raise HTTPException(
                status_code=400,
                detail={"message": "manifest is invalid", "errors": record["errors"]},
            )
        override_dir = Path(app.state.settings.data_dir) / "models"
        override_dir.mkdir(parents=True, exist_ok=True)
        override_path = override_dir / f"{record['relative_directory']}.json"
        temporary = override_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(record["manifest"], ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, override_path)
        invalidate_scan_cache()
        audit(request, "manifest_confirmed", model=model_id, path=str(override_path))
        updated = find_model(model_id)
        return {
            "model": model_id,
            "source": updated["manifest_source"],
            "changed": True,
            "ready_to_start": updated["ready_to_start"],
            "path": str(override_path),
        }

    def write_user_manifest(record: dict[str, Any], manifest: dict[str, Any], request: Request, action: str) -> dict[str, Any]:
        model_dir = Path(record["directory"])
        result = validate_manifest(manifest, model_dir)
        if not result.valid:
            raise HTTPException(
                status_code=400,
                detail={"message": "invalid manifest", "errors": result.errors},
            )
        override_dir = Path(app.state.settings.data_dir) / "models"
        override_dir.mkdir(parents=True, exist_ok=True)
        override_path = override_dir / f"{record['relative_directory']}.json"
        temporary = override_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(result.manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, override_path)
        invalidate_scan_cache()
        updated = find_model(str(record["id"]))
        audit(request, action, model=record["id"], profile_path=str(override_path))
        return {
            "model": updated["id"],
            "manifest_source": updated["manifest_source"],
            "ready_to_start": updated["ready_to_start"],
            "profiles": list(updated["manifest"].get("profiles", {}).keys()),
            "path": str(override_path),
        }

    def find_base_model(model_id: str) -> dict[str, Any]:
        try:
            records = cached_scan_models(Path(app.state.settings.model_root), None)
        except ModelRootError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        for record in records:
            if record["id"] == model_id:
                return record
        raise HTTPException(status_code=404, detail=f"model not found: {model_id}")

    @app.put(
        "/api/v1/models/{model_id}/profiles/{profile_id}",
        dependencies=[Depends(require_control)],
    )
    async def save_profile(
        model_id: str,
        profile_id: str,
        body: ProfileInput,
        request: Request,
    ) -> dict[str, Any]:
        if not is_safe_id(profile_id):
            raise HTTPException(status_code=400, detail="invalid profile name")
        record = find_model(model_id)
        manifest = json.loads(json.dumps(record["manifest"], ensure_ascii=False))
        profiles = manifest.setdefault("profiles", {})
        existing_profile = dict(profiles.get(profile_id, {}))
        for field_name in body.unset_fields or []:
            existing_profile.pop(field_name, None)
        clean = body.model_dump(exclude_none=True, exclude={"unset_fields"})
        if _is_dflash_only(record):
            requested_legacy_mtp = (
                clean.get("spec_type") == "draft-mtp"
                or ("spec_type" not in clean and clean.get("mtp") is True)
            )
            if requested_legacy_mtp:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "message": "legacy MTP is disabled for DFlash2 models; use DFlash2 (draft-dflash) instead",
                        "hint": "select DFlash2 (draft-dflash) or disable speculative decoding (none)",
                    },
                )
            if (
                "spec_type" not in clean
                and "mtp" not in clean
                and not existing_profile.get("spec_type")
                and existing_profile.get("mtp") is True
            ):
                existing_profile = _upgrade_legacy_mtp_profile(
                    existing_profile,
                    override_n_max="spec_draft_n_max" in clean,
                    override_sampling="spec_draft_sampling" in clean,
                )
        if "spec_type" in clean:
            clean["mtp"] = clean["spec_type"] == "draft-mtp"
        elif "mtp" in clean:
            existing_profile.pop("spec_type", None)
        if "sampling" in clean and clean["sampling"] is not None:
            incoming_sampling = {
                key: value for key, value in clean["sampling"].items()
                if value is not None
            }
            clean["sampling"] = {
                **existing_profile.get("sampling", {}),
                **incoming_sampling,
            }
        profiles[profile_id] = {**existing_profile, **clean}
        return write_user_manifest(record, manifest, request, "profile_saved")

    @app.delete(
        "/api/v1/models/{model_id}/profiles/{profile_id}",
        dependencies=[Depends(require_control)],
    )
    async def delete_profile(
        model_id: str,
        profile_id: str,
        request: Request,
    ) -> dict[str, Any]:
        if profile_id == "default":
            raise HTTPException(status_code=400, detail="default profile cannot be deleted")
        record = find_model(model_id)
        manifest = json.loads(json.dumps(record["manifest"], ensure_ascii=False))
        profiles = manifest.setdefault("profiles", {})
        if profile_id not in profiles:
            raise HTTPException(status_code=404, detail=f"profile not found: {profile_id}")
        del profiles[profile_id]
        return write_user_manifest(record, manifest, request, "profile_deleted")

    @app.post(
        "/api/v1/models/{model_id}/profiles/{profile_id}/duplicate",
        dependencies=[Depends(require_control)],
    )
    async def duplicate_profile(
        model_id: str,
        profile_id: str,
        body: ProfileDuplicateRequest,
        request: Request,
    ) -> dict[str, Any]:
        if not is_safe_id(body.target):
            raise HTTPException(status_code=400, detail="invalid target profile name")
        record = find_model(model_id)
        profiles = record["manifest"].get("profiles", {})
        if profile_id not in profiles:
            raise HTTPException(status_code=404, detail=f"profile not found: {profile_id}")
        if body.target in profiles:
            raise HTTPException(status_code=409, detail=f"profile already exists: {body.target}")
        manifest = json.loads(json.dumps(record["manifest"], ensure_ascii=False))
        manifest.setdefault("profiles", {})[body.target] = json.loads(json.dumps(
            profiles[profile_id],
            ensure_ascii=False,
        ))
        return write_user_manifest(record, manifest, request, "profile_duplicated")

    @app.post(
        "/api/v1/models/{model_id}/profiles/{profile_id}/reset",
        dependencies=[Depends(require_control)],
    )
    async def reset_profile(model_id: str, profile_id: str, request: Request) -> dict[str, Any]:
        record = find_model(model_id)
        base = find_base_model(model_id)
        base_profiles = base.get("manifest", {}).get("profiles", {})
        source_profile = profile_id if profile_id in base_profiles else "default"
        if source_profile not in base_profiles:
            raise HTTPException(
                status_code=404,
                detail="base default profile not found",
            )
        manifest = json.loads(json.dumps(record["manifest"], ensure_ascii=False))
        manifest.setdefault("profiles", {})[profile_id] = json.loads(json.dumps(
            base_profiles[source_profile],
            ensure_ascii=False,
        ))
        return write_user_manifest(record, manifest, request, "profile_reset")

    @app.get(
        "/api/v1/models/{model_id}/profiles/{left}/diff/{right}",
    )
    async def profile_diff(model_id: str, left: str, right: str) -> dict[str, Any]:
        profiles = find_model(model_id)["manifest"].get("profiles", {})
        if left not in profiles or right not in profiles:
            missing = [name for name in (left, right) if name not in profiles]
            raise HTTPException(status_code=404, detail=f"profiles not found: {', '.join(missing)}")

        def flatten(value: dict[str, Any], prefix: str = "") -> dict[str, Any]:
            rows: dict[str, Any] = {}
            for key, item in value.items():
                name = f"{prefix}.{key}" if prefix else key
                if isinstance(item, dict):
                    rows.update(flatten(item, name))
                else:
                    rows[name] = item
            return rows

        left_rows = flatten(profiles[left])
        right_rows = flatten(profiles[right])
        changes: list[dict[str, Any]] = []
        for key in sorted(set(left_rows) | set(right_rows)):
            if key not in left_rows:
                changes.append({"field": key, "left": None, "right": right_rows[key], "change": "added"})
            elif key not in right_rows:
                changes.append({"field": key, "left": left_rows[key], "right": None, "change": "removed"})
            elif left_rows[key] != right_rows[key]:
                changes.append({"field": key, "left": left_rows[key], "right": right_rows[key], "change": "changed"})
        return {"model": model_id, "left": left, "right": right, "changes": changes}

    def audit(request: Request, action: str, **values: Any) -> None:
        path = request.app.state.settings.data_dir / "audit.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"at": time.time(), "action": action, **values}
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        with request.app.state.audit_lock:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
            try:
                if path.stat().st_size > 5 * 1024 * 1024:
                    with path.open("rb") as handle:
                        handle.seek(-1024 * 1024, 2)
                        tail = handle.read().decode("utf-8", errors="replace").splitlines()[-2000:]
                    tmp = path.with_suffix(".jsonl.tmp")
                    tmp.write_text("\n".join(tail) + ("\n" if tail else ""), encoding="utf-8")
                    os.replace(tmp, path)
            except OSError:
                pass

    def allocate_port(
        request: Request,
        preferred: int | None = None,
        allow_outside_range: bool = False,
    ) -> int:
        settings = request.app.state.settings
        candidates = [preferred] if preferred else list(
            range(settings.llama_port_min, settings.llama_port_max + 1)
        )
        busy_ports = {job.port for job in request.app.state.jobs.active() if job.port}
        for port in candidates:
            if allow_outside_range:
                if not 1024 <= port <= 65535:
                    continue
            elif not settings.llama_port_min <= port <= settings.llama_port_max:
                continue
            if port in busy_ports:
                continue
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        sock.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    time.sleep(0.02)
        raise HTTPException(status_code=409, detail="no free llama-server port")

    def get_runtime_json(port: int, path: str, timeout: float = 0.5) -> Any:
        url = f"http://127.0.0.1:{port}{path}"
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def runtime_is_busy(runtime: Any) -> bool:
        """Return True when the runtime still processes a request.

        llama-server exposes /slots. Launch-template runtimes such as
        axdiffusion-server do not; they queue requests themselves and shut
        down cleanly on SIGTERM, so they are never reported as busy here.
        """

        if runtime.state != "running" or not runtime.port:
            return False
        try:
            record = find_model(runtime.model_id)
        except Exception:
            record = {}
        if (record.get("manifest") or {}).get("launch"):
            return False
        try:
            slots = get_runtime_json(runtime.port, "/slots")
        except Exception:
            return True
        return any(
            slot.get("is_processing")
            for slot in slots
            if isinstance(slot, dict)
        )

    def board_resources() -> dict[str, Any]:
        """Read the board's optional tempmon payload for the resource panel."""

        try:
            data = get_runtime_json(8080, "/api/stats", timeout=0.4)
            agent = data.get("agent") if isinstance(data.get("agent"), dict) else {}
            temperatures = [
                float(zone["c"]) for zone in data.get("zones", [])
                if isinstance(zone, dict) and isinstance(zone.get("c"), (int, float))
            ]
            cpu_frequencies = [
                float(value) for value in data.get("cpu_freqs", [])
                if isinstance(value, (int, float))
            ]
            return {
                "available": True,
                "sampled_at": data.get("time"),
                "agent": {
                    "version": agent.get("version"),
                    "bsp_version": agent.get("bsp_version"),
                    "chip_type": agent.get("chip_type"),
                },
                "load": data.get("load"),
                "cpu": {
                    "cores": data.get("cpu_cores"),
                    "frequency_mhz": cpu_frequencies,
                    "frequency_min_mhz": min(cpu_frequencies) if cpu_frequencies else None,
                    "frequency_max_mhz": max(cpu_frequencies) if cpu_frequencies else None,
                },
                "cmm": data.get("cmm"),
                "ddr": data.get("ddr"),
                "os_memory": data.get("mem"),
                "npu": data.get("npu"),
                "npu_max_temp_c": max(temperatures) if temperatures else None,
                "thermal_zones": data.get("zones", []),
                "disks": data.get("disks", []),
                "net": data.get("net"),
                "llama": data.get("llama"),
            }
        except Exception:
            return {
                "available": False,
                "sampled_at": None,
                "agent": None,
                "load": None,
                "cpu": None,
                "cmm": None,
                "ddr": None,
                "os_memory": None,
                "npu": None,
                "npu_max_temp_c": None,
                "thermal_zones": [],
                "disks": [],
                "net": None,
                "llama": None,
            }
    app.state.read_board_resources = board_resources

    def sample_resources(request: Request) -> dict[str, Any]:
        """Sample board resources and update the process-local maxima."""

        current = request.app.state.read_board_resources()
        state = request.app.state.resource_state
        with state["lock"]:
            current_cpu_times = read_cpu_times()
            cpu_percent = cpu_percent_between(state["last_cpu_times"], current_cpu_times)
            state["last_cpu_times"] = current_cpu_times or state["last_cpu_times"]
            current["cpu_percent"] = cpu_percent
            if isinstance(current.get("cpu"), dict):
                current["cpu"]["percent"] = cpu_percent

            sampled_at = current.get("sampled_at") or time.time()
            maxima = state["max"]
            for name, path in RESOURCE_MAX_PATHS.items():
                value = value_at_path(current, path)
                if value is None:
                    continue
                previous = maxima.get(name)
                if previous is None or value > previous:
                    maxima[name] = value
            state["sample_count"] += 1
            return {
                "current": current,
                "max": dict(maxima),
                "sampled_at": sampled_at,
                "sample_count": state["sample_count"],
                "max_reset_at": state["max_reset_at"],
                "sampling": "on-request",
            }

    def resource_preflight(request: Request, force: bool = False) -> dict[str, Any]:
        resources = sample_resources(request)["current"]
        if not resources.get("available"):
            if request.app.state.settings.process_backend == "systemd":
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "resource_monitor_unavailable",
                        "message": "tempmon is unavailable; cannot verify board memory",
                    },
                )
            return {"resources": resources, "ok": True, "findings": []}
        findings: list[dict[str, Any]] = []
        cmm = resources.get("cmm") or {}
        memory = resources.get("os_memory") or {}
        try:
            free_cmm_mb = (int(cmm.get("total_kb", 0)) - int(cmm.get("used_kb", 0))) / 1024
        except (TypeError, ValueError):
            free_cmm_mb = None
        try:
            os_available_mb = int(memory.get("avail_kb", 0)) / 1024
        except (TypeError, ValueError):
            os_available_mb = None
        temperature = resources.get("npu_max_temp_c")

        if free_cmm_mb is not None and free_cmm_mb < request.app.state.settings.min_free_cmm_mb:
            findings.append({
                "code": "cmm_low",
                "message": f"CMM free {free_cmm_mb:.0f}MB is below {request.app.state.settings.min_free_cmm_mb}MB",
                "value": round(free_cmm_mb, 1),
                "threshold": request.app.state.settings.min_free_cmm_mb,
            })
        if os_available_mb is not None and os_available_mb < request.app.state.settings.min_os_available_mb:
            findings.append({
                "code": "os_memory_low",
                "message": f"OS available {os_available_mb:.0f}MB is below {request.app.state.settings.min_os_available_mb}MB",
                "value": round(os_available_mb, 1),
                "threshold": request.app.state.settings.min_os_available_mb,
            })
        if isinstance(temperature, (int, float)) and temperature > request.app.state.settings.max_npu_temp_c:
            findings.append({
                "code": "npu_temperature_high",
                "message": f"NPU temperature {temperature:.1f}C is above {request.app.state.settings.max_npu_temp_c:.1f}C",
                "value": temperature,
                "threshold": request.app.state.settings.max_npu_temp_c,
            })

        result = {
            "resources": resources,
            "ok": not findings,
            "findings": findings,
        }
        if findings and not force:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "resource_check_failed",
                    "message": "; ".join(item["message"] for item in findings),
                    "findings": findings,
                },
            )
        return result

    def refresh_runtime_job(job: Job) -> None:
        if app.state.process_manager is None:
            return
        if not job.runtime_id:
            app.state.jobs.update(
                job,
                state="failed",
                error="runtime_id is missing",
                failure_code="runtime_metadata_missing",
            )
            return
        handle = RuntimeHandle(runtime_id=job.runtime_id, pid=job.pid)
        if not app.state.process_manager.is_alive(handle):
            previous_state = job.state
            app.state.jobs.update(
                job,
                state="failed" if previous_state in {"starting", "loading", "running"} else "stopped",
                error=f"runtime disappeared while {previous_state}",
                failure_code="runtime_disappeared",
            )
            return
        if job.state == "stopping":
            return
        health_path = job.health_path or "/health"
        try:
            health = get_runtime_json(job.port, health_path, timeout=0.3) if job.port else None
        except Exception:
            health = None
        if health and health.get("status") == "ok":
            advertised_models: list[str] = []
            try:
                model_list = get_runtime_json(job.port, "/v1/models", timeout=0.3)
                advertised_models = [
                    str(item.get("id"))
                    for item in model_list.get("data", [])
                    if isinstance(item, dict) and item.get("id")
                ]
            except Exception:
                pass
            app.state.jobs.update(
                job,
                state="running",
                runtime_endpoint=f"http://127.0.0.1:{job.port}",
                runtime_models=advertised_models,
            )
        elif job.state not in {"starting", "loading"}:
            app.state.jobs.update(job, state="loading")

    def runtime_orphans() -> list[dict[str, Any]]:
        if app.state.process_manager is None or not hasattr(app.state.process_manager, "list_runtimes"):
            return []
        active_runtime_ids = {
            job.runtime_id
            for job in app.state.jobs.active()
            if job.runtime_id
        }
        orphans: list[dict[str, Any]] = []
        for runtime in app.state.process_manager.list_runtimes():
            if runtime["runtime_id"] in active_runtime_ids:
                continue
            command = runtime.get("command") or ""
            port_match = re.search(r"--port[= ]([0-9]+)", command)
            original_job_match = re.search(r"job_[0-9]+_[0-9a-f]+", runtime["runtime_id"])
            original_log_path = None
            if original_job_match:
                candidate = (
                    app.state.settings.data_dir
                    / "logs"
                    / f"{original_job_match.group(0)}.log"
                )
                original_log_path = str(candidate) if candidate.is_file() else None
            runtime = {
                **runtime,
                "port": int(port_match.group(1)) if port_match else None,
                "health": None,
                "log_path": original_log_path,
            }
            if runtime["port"]:
                try:
                    runtime["health"] = get_runtime_json(runtime["port"], "/health", timeout=0.3)
                except Exception:
                    pass
            orphans.append(runtime)
        return orphans

    def reconcile_runtime_state() -> dict[str, Any]:
        for job in app.state.jobs.active():
            if job.action == "start":
                refresh_runtime_job(job)
        app.state.jobs.reconcile_composite_jobs()
        orphans = runtime_orphans()
        return {
            "reconciled_at": time.time(),
            "active_runtime_count": len([
                job for job in app.state.jobs.active()
                if job.action == "start" and job.state != "stopping"
            ]),
            "orphan_count": len(orphans),
            "orphans": orphans,
        }

    app.state.runtime_reconciliation = reconcile_runtime_state()

    def artifact_path(record: dict[str, Any], key: str) -> Path | None:
        report = next((item for item in record["artifacts"] if item["key"] == key), None)
        if not report or not report.get("path"):
            return None
        return Path(record["directory"]) / str(report["path"])

    def build_process_spec(
        request: Request,
        job: Job,
        record: dict[str, Any],
        profile_name: str,
        overrides: dict[str, Any],
        debug_busy: bool,
    ) -> ProcessSpec:
        binary = artifact_path(record, "binary")
        model = artifact_path(record, "model")
        mmproj = artifact_path(record, "mmproj")
        acoustic = artifact_path(record, "acoustic")
        template = artifact_path(record, "chat_template")
        kernels = artifact_path(record, "kernels")
        if binary is None or model is None:
            raise RuntimeError("binary or model artifact is missing")

        profile = _merge_profile_for_record(
            record["manifest"].get("profiles", {}).get(profile_name, {}),
            overrides,
            record,
        )
        sampling = profile.get("sampling", {})
        capabilities = set(record.get("capabilities", []))
        is_voxcpm2 = acoustic is not None
        is_asr_server = "audio" in capabilities and "tts" not in capabilities

        argv: list[str] = [
            str(binary),
            "-m", str(model),
            "-ngl", "99",
            "-np", str(profile.get("parallel", 1)),
        ]
        if "batch" in profile:
            argv.extend(["-b", str(profile["batch"])])
        if "ubatch" in profile:
            argv.extend(["-ub", str(profile["ubatch"])])
        if "context" in profile:
            argv.extend(["-c", str(profile["context"])])
        raw_extra_args = [str(item) for item in (profile.get("extra_args") or [])]
        if profile.get("kv_unified") is True and not any(
            item in {"-kvu", "--kv-unified"} for item in raw_extra_args
        ):
            argv.append("-kvu")
        if profile.get("cache_prompt") is True:
            argv.append("--cache-prompt")
        elif profile.get("cache_prompt") is False:
            argv.append("--no-cache-prompt")
        if "ctxcp" in profile:
            argv.extend(["-ctxcp", str(profile["ctxcp"])])
        if "cache_ram" in profile:
            argv.extend(["--cache-ram", str(profile["cache_ram"])])
        if "cache_reuse" in profile:
            argv.extend(["--cache-reuse", str(profile["cache_reuse"])])
        if "threads" in profile:
            argv.extend(["-t", str(profile["threads"])])
        if "http_threads" in profile:
            argv.extend(["--threads-http", str(profile["http_threads"])])
        if profile.get("metrics") is True:
            argv.append("--metrics")

        if is_voxcpm2:
            argv.extend(["--voxcpm2-acoustic", str(acoustic)])
        else:
            if "image_max_tokens" in profile:
                argv.extend(["--image-max-tokens", str(profile["image_max_tokens"])])
            if mmproj is not None:
                argv.extend(["--mmproj", str(mmproj)])
            if template is not None:
                argv.extend(["--chat-template-file", str(template)])
                if profile.get("jinja") is False:
                    argv.append("--no-jinja")
                else:
                    argv.append("--jinja")
            elif not is_asr_server:
                if profile.get("jinja") is True:
                    argv.append("--jinja")
                elif profile.get("jinja") is False:
                    argv.append("--no-jinja")

        if not is_voxcpm2 and not is_asr_server:
            # Product default: thinking is off unless a profile/start request
            # explicitly asks for on/auto.
            argv.extend(["--reasoning", str(profile.get("reasoning") or "off")])
            if profile.get("reasoning_preserve") is True:
                argv.append("--reasoning-preserve")
            elif profile.get("reasoning_preserve") is False:
                argv.append("--no-reasoning-preserve")
        if (
            not is_voxcpm2
            and not is_asr_server
            and profile.get("reasoning_effort") not in (None, "default")
        ):
            argv.extend(["--reasoning-effort", str(profile["reasoning_effort"])])
        effective_spec = _resolve_spec_type(profile)
        if not is_voxcpm2 and not is_asr_server and effective_spec is not None:
            if effective_spec == "draft-dflash":
                argv.extend([
                    "--spec-type", "draft-dflash",
                    "--spec-draft-n-max", str(profile.get("spec_draft_n_max", 7)),
                ])
                if "spec_draft_sampling" in profile:
                    argv.extend(["--spec-draft-sampling", str(profile["spec_draft_sampling"])])
            elif effective_spec == "draft-mtp":
                argv.extend([
                    "--spec-type", "draft-mtp",
                    "--spec-draft-n-max", str(profile.get("spec_draft_n_max", 3)),
                    "--spec-draft-sampling", str(profile.get("spec_draft_sampling", "greedy")),
                ])
            else:
                argv.extend(["--spec-type", "none"])

        if not is_voxcpm2 and not is_asr_server:
            if "temperature" in sampling:
                argv.extend(["--temp", str(sampling["temperature"])])
            if "top_k" in sampling:
                argv.extend(["--top-k", str(sampling["top_k"])])
            if "top_p" in sampling:
                argv.extend(["--top-p", str(sampling["top_p"])])
            if "min_p" in sampling:
                argv.extend(["--min-p", str(sampling["min_p"])])
            if "repeat_last_n" in sampling:
                argv.extend(["--repeat-last-n", str(sampling["repeat_last_n"])])
            if "repeat_penalty" in sampling:
                argv.extend(["--repeat-penalty", str(sampling["repeat_penalty"])])
            if "presence_penalty" in sampling:
                argv.extend(["--presence-penalty", str(sampling["presence_penalty"])])
            if "frequency_penalty" in sampling:
                argv.extend(["--frequency-penalty", str(sampling["frequency_penalty"])])
        if profile.get("extra_args"):
            argv.extend([str(item) for item in profile["extra_args"]])
        argv.extend(["--host", "0.0.0.0", "--port", str(job.port)])

        # Non-llama runtimes (e.g. axdiffusion-server) carry their own launch
        # template in the manifest. The template is expanded without a shell.
        launch = record["manifest"].get("launch") or {}
        if launch:
            substitutions = {
                "{port}": str(job.port),
                "{model_dir}": str(Path(record["directory"])),
                "{out_dir}": str(Path(record["directory"]) / launch.get("out_dir", "output")),
            }
            argv = [str(binary)]
            for item in launch.get("argv", []):
                for placeholder, value in substitutions.items():
                    item = item.replace(placeholder, value)
                argv.append(item)

        if request.app.state.settings.process_backend == "fake-subprocess":
            argv = [
                str(binary), "--port", str(job.port),
                "--ready-delay", "0.05", *(("--busy",) if debug_busy else ()),
            ]

        safe_model = "".join(
            character.lower() if character.isalnum() else "-"
            for character in record["id"]
        ).strip("-")
        backend = request.app.state.settings.process_backend
        runtime_id = f"ax-model-{safe_model}-{job.id}" if backend == "systemd" else job.id
        env = {
            "LD_LIBRARY_PATH": "/opt/lib",
            "LLAMA_SPEC_ADAPTIVE": "0",
        }
        for key, value in profile.get("env", {}).items():
            env[str(key)] = str(value)
        ple_cmm = profile.get("ple_cmm")
        if ple_cmm == "auto":
            env["GGML_AXERA_Q4E_PLE_CMM"] = "auto"
        elif ple_cmm == "on":
            env["GGML_AXERA_Q4E_PLE_CMM"] = "1"
        elif ple_cmm == "off":
            env["GGML_AXERA_Q4E_PLE_CMM"] = "0"
        if kernels is not None:
            env["GGML_AXERA_KERNEL_DIR"] = str(kernels)
        return ProcessSpec(
            argv=tuple(argv),
            cwd=Path(record["directory"]),
            log_path=request.app.state.settings.data_dir / "logs" / f"{job.id}.log",
            env=env,
            runtime_id=runtime_id,
        )

    @app.post("/api/v1/models/{model_id}/preview")
    async def preview_launch(model_id: str, body: StartRequest, request: Request) -> dict[str, Any]:
        record = find_model(model_id)
        if record.get("runtime_type") == "task":
            raise HTTPException(
                status_code=409,
                detail="one-shot task models do not expose a long-running server launch command",
            )
        profiles = record["manifest"].get("profiles", {})
        if body.profile not in profiles:
            raise HTTPException(status_code=400, detail=f"profile not found: {body.profile}")
        launch = record["manifest"].get("launch") or {}
        default_port = launch.get("default_port")
        port = allocate_port(
            request,
            body.port or default_port,
            allow_outside_range=bool(body.port is None and default_port),
        )
        preview_job = SimpleNamespace(id="preview", port=port)
        spec = build_process_spec(
            request,
            preview_job,
            record,
            body.profile,
            body.model_dump(exclude={"profile", "port", "force", "debug_busy"}),
            body.debug_busy,
        )
        return {
            "model": model_id,
            "profile": body.profile,
            "port": port,
            "argv": list(spec.argv),
            "cwd": str(spec.cwd),
            "env": spec.env,
            "log_path": str(spec.log_path),
        }

    def monitor_start(
        request: Request,
        job: Job,
        record: dict[str, Any],
        debug_busy: bool = False,
        profile_name: str = "default",
        overrides: dict[str, Any] | None = None,
    ) -> None:
        jobs = request.app.state.jobs
        handle: RuntimeHandle | None = None
        try:
            if job.state in {"stopping", "stopped"}:
                return
            spec = build_process_spec(
                request,
                job,
                record,
                profile_name,
                overrides or {},
                debug_busy,
            )
            if job.state in {"stopping", "stopped"}:
                return
            handle = request.app.state.process_manager.start(spec)
            if job.state in {"stopping", "stopped"}:
                try:
                    request.app.state.process_manager.stop(handle, timeout=5.0)
                except Exception:
                    pass
                return
            jobs.update(
                job,
                pid=handle.pid,
                runtime_id=handle.runtime_id,
                log_path=str(spec.log_path),
                state="loading",
            )
            jobs.event(job, "process_started", pid=handle.pid, runtime_id=handle.runtime_id)
            base_profile = record["manifest"].get("profiles", {}).get(profile_name, {})
            timeout = float(
                (overrides or {}).get("startup_timeout_seconds", 0)
                or base_profile.get("startup_timeout_seconds", 0)
                or 600
            )
            deadline = time.monotonic() + timeout
            health_path = job.health_path or (record["manifest"].get("launch") or {}).get("health_path", "/health")
            while time.monotonic() < deadline:
                if job.state in {"stopping", "stopped"}:
                    return
                if not request.app.state.process_manager.is_alive(handle):
                    if job.state in {"stopping", "stopped"}:
                        return
                    raise RuntimeError("runtime exited before becoming ready")
                try:
                    health = get_runtime_json(job.port, health_path, timeout=0.2)
                    if health.get("status") == "ok":
                        if job.state in {"stopping", "stopped"}:
                            return
                        try:
                            model_list = get_runtime_json(job.port, "/v1/models")
                            advertised_models = [
                                str(item.get("id"))
                                for item in model_list.get("data", [])
                                if isinstance(item, dict) and item.get("id")
                            ]
                        except Exception:
                            advertised_models = []
                        if job.state in {"stopping", "stopped"}:
                            return
                        jobs.update(
                            job,
                            state="running",
                            runtime_endpoint=f"http://127.0.0.1:{job.port}",
                            runtime_models=advertised_models,
                        )
                        jobs.event(job, "runtime_ready", port=job.port)
                        return
                except Exception:
                    time.sleep(0.05)
            if job.state in {"stopping", "stopped"}:
                return
            raise TimeoutError(f"runtime did not become ready within {timeout:g} seconds")
        except Exception as exc:
            if job.state in {"stopping", "stopped"}:
                return
            code = failure_code(str(exc))
            if handle is not None:
                try:
                    request.app.state.process_manager.stop(handle, timeout=5.0)
                except Exception as cleanup_error:
                    jobs.event(job, "cleanup_failed", error=str(cleanup_error))
            jobs.update(job, state="failed", error=str(exc), failure_code=code)
            jobs.event(job, "start_failed", error=str(exc), failure_code=code)
            audit(request, "start_failed", model=record["id"], job=job.id, error=str(exc), failure_code=code)

    def begin_start(
        request: Request,
        record: dict[str, Any],
        body: StartRequest,
        *,
        ignore_job_ids: set[str] | None = None,
    ) -> Job:
        model_id = str(record["id"])
        if record.get("runtime_type") == "task":
            raise HTTPException(
                status_code=400,
                detail="one-shot task models cannot be started as a long-running service",
            )
        if not record["ready_to_start"]:
            raise HTTPException(
                status_code=400,
                detail={"message": "model is not ready", "errors": record["errors"]},
            )
        profiles = record["manifest"].get("profiles", {})
        if body.profile not in profiles:
            raise HTTPException(status_code=400, detail=f"profile not found: {body.profile}")
        if body.debug_busy and request.app.state.settings.process_backend != "fake-subprocess":
            raise HTTPException(status_code=400, detail="debug_busy is only available with fake-subprocess")

        launch = record["manifest"].get("launch") or {}
        default_port = launch.get("default_port")
        health_path = str(launch.get("health_path") or "/health")
        profile_config = profiles[body.profile]
        merged_profile = _merge_profile_for_record(
            profile_config,
            body.model_dump(exclude={"profile", "port", "force", "debug_busy"}),
            record,
        )
        effective_parallel = _validate_parallel_for_record(record, merged_profile)
        effective_spec = _resolve_spec_type(merged_profile)
        effective_mtp = effective_spec == "draft-mtp"
        if effective_spec == "draft-mtp" and not record.get("mtp_supported", False):
            if record.get("dflash_supported", False):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "message": "legacy MTP is disabled for DFlash2 models; use DFlash2 (draft-dflash) instead",
                        "hint": "select DFlash2 (draft-dflash) or disable speculative decoding (none)",
                    },
                )
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "this model's kernels do not include MTP",
                    "hint": "disable MTP or use a package that ships an mtp kernel",
                },
            )
        if effective_spec == "draft-dflash" and not record.get("dflash_supported", False):
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "this model's kernels do not include DFlash2",
                    "hint": "disable DFlash2 or use a package that ships dflash2 kernels",
                },
            )

        with request.app.state.lifecycle_lock:
            if any(
                job.model_id == model_id and job.state == "stopping"
                for job in request.app.state.jobs.active()
            ):
                raise HTTPException(status_code=409, detail="model is stopping")
            existing = request.app.state.jobs.active_for_model(model_id)
            if existing:
                return existing
            resource_preflight(request, force=body.force)
            ignore = ignore_job_ids or set()
            active = [
                job for job in request.app.state.jobs.active()
                if job.id not in ignore and job.action == "start"
            ]
            if len(active) >= request.app.state.settings.max_running_models and not body.force:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "model limit reached",
                        "limit": request.app.state.settings.max_running_models,
                        "override_available": True,
                        "active_jobs": [item.public() for item in active],
                    },
                )
            port = allocate_port(
                request,
                body.port or default_port,
                allow_outside_range=bool(body.port is None and default_port),
            )
            job = request.app.state.jobs.create("start", model_id, "starting")
            request.app.state.jobs.update(
                job,
                port=port,
                profile=body.profile,
                parallel=effective_parallel,
                mtp=effective_mtp,
                spec_type=effective_spec,
                health_path=health_path,
            )

        audit(
            request,
            "start_requested",
            model=model_id,
            job=job.id,
            profile=body.profile,
            port=port,
            **({"force": True} if len(active) >= request.app.state.settings.max_running_models else {}),
        )
        threading.Thread(
            target=monitor_start,
            args=(request, job, record),
            kwargs={
                "debug_busy": body.debug_busy,
                "profile_name": body.profile,
                "overrides": body.model_dump(exclude={"profile", "port", "force", "debug_busy"}),
            },
            daemon=True,
        ).start()
        return job

    @app.post(
        "/api/v1/models/{model_id}/start",
        dependencies=[Depends(require_control)],
    )
    def start_model(model_id: str, body: StartRequest, request: Request) -> dict[str, Any]:
        record = find_model(model_id)
        existing = request.app.state.jobs.active_for_model(model_id)
        if existing:
            return {"job": existing.public(), "existing": True}
        job = begin_start(request, record, body)
        return {"job": job.public(), "existing": False}

    @app.get("/api/v1/litewebui")
    def litewebui() -> dict[str, Any]:
        return litewebui_status()

    @app.get("/api/v1/registry")
    def registry_info() -> dict[str, Any]:
        registry = app.state.registry
        info = registry.info()
        info["jobs"] = [job.public() for job in app.state.downloads.list()]
        return info

    @app.get("/api/v1/registry/models")
    def registry_models() -> dict[str, Any]:
        try:
            records = cached_scan_models(
                Path(app.state.settings.model_root),
                Path(app.state.settings.data_dir) / "models",
            )
        except ModelRootError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        local_models = [summary(item) for item in records]
        rows = compare_models(app.state.registry, local_models)
        return {
            "models": rows,
            "registry": app.state.registry.info(),
            "downloads": [job.public() for job in app.state.downloads.list()],
        }

    @app.post("/api/v1/registry/refresh")
    def registry_refresh() -> dict[str, Any]:
        app.state.registry.refresh()
        return app.state.registry.info()

    @app.post(
        "/api/v1/registry/models/{model_id}/install",
        dependencies=[Depends(require_control)],
    )
    def registry_install(model_id: str) -> dict[str, Any]:
        if not is_safe_registry_id(model_id):
            raise HTTPException(status_code=400, detail="invalid model id")
        if not app.state.registry.configured:
            raise HTTPException(status_code=503, detail="registry is not configured")
        entry = app.state.registry.entry(model_id)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"model not in registry: {model_id}")
        # Prevent overwriting a model directory while that model is actively running.
        active_start_ids = {
            job.model_id for job in app.state.jobs.active() if job.action == "start"
        }
        if model_id in active_start_ids:
            raise HTTPException(status_code=409, detail=f"stop running model before reinstalling: {model_id}")
        try:
            records = cached_scan_models(
                Path(app.state.settings.model_root),
                Path(app.state.settings.data_dir) / "models",
            )
            for rec in records:
                if rec.get("relative_directory") == model_id and rec.get("id") in active_start_ids:
                    raise HTTPException(
                        status_code=409,
                        detail=f"stop running model before reinstalling: {rec.get('id')}",
                    )
        except ModelRootError:
            pass
        job = app.state.downloads.submit(model_id, str(entry.get("revision") or ""))
        return {"job": job.public()}

    @app.get("/api/v1/downloads")
    def downloads() -> dict[str, Any]:
        return {"jobs": [job.public() for job in app.state.downloads.list()]}

    @app.get("/api/v1/downloads/{job_id}")
    def download_job(job_id: str) -> dict[str, Any]:
        job = app.state.downloads.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"download job not found: {job_id}")
        return job.public()

    @app.post(
        "/api/v1/downloads/{job_id}/pause",
        dependencies=[Depends(require_control)],
    )
    def download_pause(job_id: str) -> dict[str, Any]:
        job = app.state.downloads.pause(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"download job not found: {job_id}")
        return job.public()

    @app.post(
        "/api/v1/downloads/{job_id}/resume",
        dependencies=[Depends(require_control)],
    )
    def download_resume(job_id: str) -> dict[str, Any]:
        job = app.state.downloads.resume(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"download job not found: {job_id}")
        return job.public()

    @app.post(
        "/api/v1/downloads/{job_id}/cancel",
        dependencies=[Depends(require_control)],
    )
    def download_cancel(job_id: str) -> dict[str, Any]:
        job = app.state.downloads.cancel(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"download job not found: {job_id}")
        return job.public()

    @app.get("/api/v1/runtimes")
    def runtimes(request: Request) -> dict[str, Any]:
        reconciliation = reconcile_runtime_state()
        request.app.state.runtime_reconciliation = reconciliation
        return reconciliation

    @app.post(
        "/api/v1/runtimes/{runtime_id}/adopt",
        dependencies=[Depends(require_control)],
    )
    def adopt_runtime(runtime_id: str, request: Request) -> dict[str, Any]:
        orphan = next(
            (item for item in runtime_orphans() if item["runtime_id"] == runtime_id),
            None,
        )
        if not orphan:
            raise HTTPException(status_code=404, detail=f"orphan runtime not found: {runtime_id}")
        command = orphan.get("command") or ""
        records = cached_scan_models(
            Path(request.app.state.settings.model_root),
            Path(request.app.state.settings.data_dir) / "models",
        )
        def _dir_matches(directory: str) -> bool:
            if not directory:
                return False
            return bool(re.search(rf"(?:^|[\s=:\"\']){re.escape(directory)}(?:$|[\s/:\"\'])", command))

        record = next((item for item in records if _dir_matches(str(item["directory"]))), None)
        if not record:
            raise HTTPException(
                status_code=409,
                detail={"message": "cannot map orphan runtime to a model", "command": command},
            )
        port = orphan.get("port")
        if not port:
            raise HTTPException(status_code=409, detail="orphan runtime has no parseable --port")

        advertised_models: list[str] = []
        try:
            model_list = get_runtime_json(port, "/v1/models", timeout=0.3)
            advertised_models = [
                str(item.get("id"))
                for item in model_list.get("data", [])
                if isinstance(item, dict) and item.get("id")
            ]
        except Exception:
            pass
        parallel_match = re.search(r"(?:-np|--parallel)[= ]([0-9]+)", command)
        adopted_parallel = int(parallel_match.group(1)) if parallel_match else 1
        job = request.app.state.jobs.create("start", str(record["id"]), "running")
        request.app.state.jobs.update(
            job,
            port=port,
            pid=orphan.get("pid"),
            runtime_id=runtime_id,
            runtime_endpoint=f"http://127.0.0.1:{port}",
            runtime_models=advertised_models,
            log_path=orphan.get("log_path"),
            parallel=adopted_parallel,
        )
        request.app.state.jobs.event(job, "orphan_runtime_adopted", runtime_id=runtime_id)
        audit(request, "runtime_adopted", model=record["id"], job=job.id, runtime_id=runtime_id, port=port)
        return {"job": job.public(), "runtime": orphan}

    @app.post(
        "/api/v1/runtimes/{runtime_id}/stop",
        dependencies=[Depends(require_control)],
    )
    def stop_runtime(runtime_id: str, request: Request) -> dict[str, Any]:
        orphan = next(
            (item for item in runtime_orphans() if item["runtime_id"] == runtime_id),
            None,
        )
        if not orphan:
            raise HTTPException(status_code=404, detail=f"orphan runtime not found: {runtime_id}")
        exit_code = request.app.state.process_manager.stop(
            RuntimeHandle(runtime_id=runtime_id, pid=orphan.get("pid")),
            timeout=20.0,
        )
        audit(request, "orphan_runtime_stopped", runtime_id=runtime_id, exit_code=exit_code)
        return {"runtime_id": runtime_id, "stopped": True, "exit_code": exit_code}

    @app.get("/api/v1/jobs")
    async def list_jobs(request: Request) -> dict[str, Any]:
        return {"jobs": [job.public() for job in request.app.state.jobs.list()]}

    @app.get("/api/v1/jobs/{job_id}")
    async def get_job(job_id: str, request: Request) -> dict[str, Any]:
        job = request.app.state.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        return job.public()

    @app.get(
        "/api/v1/jobs/{job_id}/logs",
        response_model=None,
    )
    async def job_logs(
        job_id: str,
        request: Request,
        lines: int = Query(default=200, ge=1, le=5000),
        search: str = Query(default="", max_length=200),
        errors_only: bool = Query(default=False),
        output_format: str = Query(default="json", pattern="^(json|text)$"),
    ) -> dict[str, Any] | PlainTextResponse:
        job = request.app.state.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"job not found: {job_id}")
        path = Path(job.log_path) if job.log_path else None
        output: list[str] = []
        truncated = False
        if path and path.is_file():
            size = path.stat().st_size
            with path.open("rb") as handle:
                if size > 1024 * 1024:
                    handle.seek(-1024 * 1024, 2)
                    truncated = True
                data = handle.read().decode("utf-8", errors="replace")
            output = data.splitlines()[-lines:]
        if search:
            needle = search.lower()
            output = [line for line in output if needle in line.lower()]
        if errors_only:
            output = [
                line for line in output
                if re.search(r"error|failed|failure|exception|traceback|oom|out of memory", line, re.I)
            ]
        if output_format == "text":
            return PlainTextResponse(
                "\n".join(output) + ("\n" if output else ""),
                media_type="text/plain; charset=utf-8",
            )
        return {
            "job_id": job.id,
            "path": str(path) if path else None,
            "truncated": truncated,
            "lines": output,
        }

    @app.get("/api/v1/audit")
    def audit_records(request: Request, limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        path = request.app.state.settings.data_dir / "audit.jsonl"
        rows: list[dict[str, Any]] = []
        if path.is_file():
            with path.open("rb") as handle:
                size = path.stat().st_size
                if size > 2 * 1024 * 1024:
                    handle.seek(-2 * 1024 * 1024, 2)
                raw = handle.read().decode("utf-8", errors="replace")
            for line in raw.splitlines():
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        rows.append(value)
                except json.JSONDecodeError:
                    continue
        return {"records": rows[-limit:]}

    @app.get("/api/v1/dashboard")
    def dashboard(request: Request) -> dict[str, Any]:
        try:
            records = cached_scan_models(
                Path(request.app.state.settings.model_root),
                Path(request.app.state.settings.data_dir) / "models",
            )
            model_root_ok = True
            model_root_error = None
        except ModelRootError as exc:
            records = []
            model_root_ok = False
            model_root_error = str(exc)
        active_jobs = request.app.state.jobs.active()
        runtime_jobs = [job for job in active_jobs if job.action == "start"]
        reconciliation = reconcile_runtime_state()
        request.app.state.runtime_reconciliation = reconciliation
        active_jobs = request.app.state.jobs.active()
        runtime_jobs = [job for job in active_jobs if job.action == "start"]
        resource_monitor = sample_resources(request)
        return {
            "version": __version__,
            "config": request.app.state.settings.public_dict(),
            "model_root_ok": model_root_ok,
            "model_root_error": model_root_error,
            "model_count": len(records),
            "valid_model_count": sum(1 for item in records if item["valid"]),
            "active_job_count": len(runtime_jobs),
            "configured_model_limit": request.app.state.settings.max_running_models,
            "active_jobs": [job.public() for job in active_jobs],
            "resources": resource_monitor["current"],
            "resource_monitor": resource_monitor,
            "runtime_reconciliation": reconciliation,
        }

    @app.get("/api/v1/resources")
    def resources(request: Request) -> dict[str, Any]:
        return sample_resources(request)

    @app.get("/api/v1/resources/public", include_in_schema=False)
    def public_resources(request: Request) -> JSONResponse:
        """CORS-enabled read-only snapshot for the embedded LiteWebUI status strip."""
        current = sample_resources(request)["current"]
        cpu = current.get("cpu") if isinstance(current.get("cpu"), dict) else {}
        temp = current.get("npu_max_temp_c")
        payload = {
            "boards": [{
                "ip": request.url.hostname,
                "ok": True,
                "age_ms": 0,
                "data": {
                    "load": current.get("load"),
                    "cpu_cores": cpu.get("cores"),
                    "cpu_percent": current.get("cpu_percent"),
                    "mem": current.get("os_memory"),
                    "cmm": current.get("cmm"),
                    "ddr": current.get("ddr"),
                    "npu": current.get("npu"),
                    "zones": [{"c": temp}] if isinstance(temp, (int, float)) else [],
                },
            }],
        }
        return JSONResponse(payload, headers={"Access-Control-Allow-Origin": "*"})

    @app.options("/api/v1/concurrent-stream", include_in_schema=False)
    async def concurrent_stream_options() -> Response:
        return Response(status_code=204, headers=CONCURRENT_STREAM_CORS_HEADERS)

    @app.post("/api/v1/concurrent-stream", include_in_schema=False)
    async def concurrent_stream(
        body: ConcurrentStreamRequest,
        request: Request,
    ) -> StreamingResponse:
        """Multiplex 1..32 concurrent upstream LLM requests over a single SSE stream."""

        target_url = _validate_concurrent_target_url(body.target_url, request)
        headers = _concurrent_upstream_headers(body.api_key)
        slots = [
            (item.slot if item.slot is not None else idx, dict(item.body))
            for idx, item in enumerate(body.requests)
        ]

        async def event_stream():
            overall_t0 = time.monotonic()
            queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
            cancel_event = threading.Event()
            active_conns: set[Any] = set()
            conns_lock = threading.Lock()
            tasks: list[asyncio.Task[Any]] = []
            client: Any = None
            executor: concurrent.futures.ThreadPoolExecutor | None = None
            remaining = len(slots)

            use_httpx = _httpx is not None
            if use_httpx:
                client = _httpx.AsyncClient(
                    limits=_httpx.Limits(max_connections=64, max_keepalive_connections=32),
                    timeout=_httpx.Timeout(connect=10.0, read=None, write=30.0, pool=30.0),
                    follow_redirects=False,
                    trust_env=False,
                )
            else:
                executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=max(1, len(slots)),
                    thread_name_prefix="axmm-relay",
                )

            async def _run_slot(slot_id: int, slot_body: dict[str, Any]) -> None:
                try:
                    if client is not None:
                        await _stream_slot_httpx(
                            client,
                            target_url,
                            headers,
                            slot_id,
                            slot_body,
                            queue,
                        )
                    else:
                        loop = asyncio.get_running_loop()
                        await loop.run_in_executor(
                            executor,
                            _stream_slot_stdlib_sync,
                            loop,
                            target_url,
                            headers,
                            slot_id,
                            slot_body,
                            queue,
                            cancel_event,
                            active_conns,
                            conns_lock,
                        )
                finally:
                    await queue.put(None)

            try:
                for slot_id, slot_body in slots:
                    tasks.append(asyncio.create_task(_run_slot(slot_id, slot_body)))

                last_disconnect_check = time.monotonic()
                while remaining > 0:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=0.25)
                    except asyncio.TimeoutError:
                        last_disconnect_check = time.monotonic()
                        if await request.is_disconnected():
                            break
                        continue

                    # Zero-wait burst coalescing: drain any already-queued events from
                    # the same DFlash2/batch step into a single SSE write to slash
                    # per-token ASGI/TCP framing overhead without adding any delay.
                    out_parts: list[str] = []
                    if item is None:
                        remaining -= 1
                    else:
                        out_parts.append(f"data: {json.dumps(item, ensure_ascii=False)}\n\n")

                    while remaining > 0 and len(out_parts) < 64:
                        try:
                            nxt = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        if nxt is None:
                            remaining -= 1
                        else:
                            out_parts.append(f"data: {json.dumps(nxt, ensure_ascii=False)}\n\n")

                    now_m = time.monotonic()
                    if now_m - last_disconnect_check >= 0.2:
                        last_disconnect_check = now_m
                        if await request.is_disconnected():
                            break

                    if out_parts:
                        yield "".join(out_parts)

                if remaining == 0 and not await request.is_disconnected():
                    total_ms = int((time.monotonic() - overall_t0) * 1000)
                    yield (
                        f"data: {json.dumps({'type': 'all_done', 'elapsed_ms': total_ms}, ensure_ascii=False)}\n\n"
                    )
                    yield "data: [DONE]\n\n"
            finally:
                cancel_event.set()
                with conns_lock:
                    conns_snapshot = list(active_conns)
                for conn in conns_snapshot:
                    try:
                        sock = getattr(conn, "sock", None)
                        if sock is not None:
                            try:
                                sock.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
                        conn.close()
                    except Exception:
                        pass
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if executor is not None:
                    executor.shutdown(wait=False)
                if client is not None:
                    await client.aclose()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                **CONCURRENT_STREAM_CORS_HEADERS,
            },
        )

    @app.post("/api/v1/resources/max/reset")
    async def reset_resource_maxima(request: Request) -> dict[str, Any]:
        state = request.app.state.resource_state
        with state["lock"]:
            cleared = dict(state["max"])
            state["max"] = {name: None for name in RESOURCE_MAX_PATHS}
            state["max_reset_at"] = time.time()
            state["sample_count"] = 0
        return {
            "cleared_max": cleared,
            **sample_resources(request),
        }

    @app.post(
        "/api/v1/models/{model_id}/stop",
        dependencies=[Depends(require_control)],
    )
    def stop_model(model_id: str, body: StopRequest, request: Request) -> dict[str, Any]:
        with request.app.state.lifecycle_lock:
            candidates = [
                job for job in request.app.state.jobs.active()
                if job.action == "start"
                and job.model_id == model_id
                and job.state in {"starting", "loading", "running"}
            ]
            if not candidates:
                raise HTTPException(status_code=409, detail=f"no running model: {model_id}")
            runtime = candidates[0]
            busy = runtime_is_busy(runtime)
            if busy and not body.force:
                raise HTTPException(
                    status_code=409,
                    detail={"error": "model_in_use", "message": "slot is processing"},
                )
            request.app.state.jobs.update(runtime, state="stopping")
            stop_job = request.app.state.jobs.create("stop", model_id, "stopping")
        audit(
            request,
            "stop_requested",
            model=model_id,
            job=stop_job.id,
            runtime_job=runtime.id,
            force=body.force,
        )

        def stop_worker() -> None:
            exit_code = None
            if runtime.runtime_id or runtime.pid:
                exit_code = request.app.state.process_manager.stop(
                    RuntimeHandle(runtime_id=runtime.runtime_id or "", pid=runtime.pid),
                    timeout=float(body.timeout_seconds),
                )
            request.app.state.jobs.update(runtime, state="stopped", exit_code=exit_code)
            request.app.state.jobs.update(stop_job, state="stopped", exit_code=exit_code)
            request.app.state.jobs.reconcile_composite_jobs()
            audit(
                request,
                "stop_completed",
                model=model_id,
                job=stop_job.id,
                exit_code=exit_code,
            )

        threading.Thread(target=stop_worker, daemon=True).start()
        return {"job": stop_job.public(), "runtime_job": runtime.public()}

    @app.post(
        "/api/v1/models/{model_id}/restart",
        dependencies=[Depends(require_control)],
    )
    def restart_model(model_id: str, body: RestartRequest, request: Request) -> dict[str, Any]:
        record = find_model(model_id)
        profiles = record["manifest"].get("profiles", {})
        if not record["ready_to_start"]:
            raise HTTPException(
                status_code=400,
                detail={"message": "model is not ready", "errors": record["errors"]},
            )
        if body.profile not in profiles:
            raise HTTPException(status_code=400, detail=f"profile not found: {body.profile}")
        merged_restart = _merge_profile_for_record(
            profiles[body.profile],
            body.model_dump(exclude={"profile", "port", "force", "debug_busy", "stop_timeout_seconds"}),
            record,
        )
        _validate_parallel_for_record(record, merged_restart)

        with request.app.state.lifecycle_lock:
            runtime = request.app.state.jobs.active_for_model(model_id)
            if not runtime:
                raise HTTPException(status_code=409, detail=f"no running model: {model_id}")
            busy = runtime_is_busy(runtime)
            if busy and not body.force:
                raise HTTPException(
                    status_code=409,
                    detail={"error": "model_in_use", "message": "slot is processing"},
                )
            request.app.state.jobs.update(runtime, state="stopping")
            restart_job = request.app.state.jobs.create("restart", model_id, "stopping")
        audit(
            request,
            "restart_requested",
            model=model_id,
            job=restart_job.id,
            runtime_job=runtime.id,
            force=body.force,
        )

        def restart_worker() -> None:
            jobs = request.app.state.jobs
            try:
                exit_code = None
                if runtime.runtime_id or runtime.pid:
                    exit_code = request.app.state.process_manager.stop(
                        RuntimeHandle(runtime_id=runtime.runtime_id or "", pid=runtime.pid),
                        timeout=float(body.stop_timeout_seconds),
                    )
                jobs.update(runtime, state="stopped", exit_code=exit_code)
                jobs.update(restart_job, state="starting")

                start_job = begin_start(
                    request,
                    record,
                    body,
                    ignore_job_ids={restart_job.id},
                )
                deadline = time.monotonic() + 900.0
                while time.monotonic() < deadline:
                    current = jobs.get(start_job.id)
                    if not current:
                        raise RuntimeError("start job disappeared")
                    if current.state == "running":
                        jobs.update(
                            restart_job,
                            state="running",
                            port=current.port,
                            runtime_id=current.runtime_id,
                            parallel=current.parallel,
                        )
                        audit(
                            request,
                            "restart_completed",
                            model=model_id,
                            job=restart_job.id,
                            start_job=start_job.id,
                        )
                        return
                    if current.state == "failed":
                        jobs.update(restart_job, state="failed", error=current.error)
                        audit(
                            request,
                            "restart_failed",
                            model=model_id,
                            job=restart_job.id,
                            error=current.error,
                        )
                        return
                    if current.state in {"stopping", "stopped"}:
                        jobs.update(restart_job, state="stopped")
                        return
                    time.sleep(0.1)
                jobs.update(restart_job, state="failed", error="restart timeout")
            except Exception as exc:
                jobs.update(restart_job, state="failed", error=str(exc))
                audit(request, "restart_failed", model=model_id, job=restart_job.id, error=str(exc))

        threading.Thread(target=restart_worker, daemon=True).start()
        return {"job": restart_job.public(), "runtime_job": runtime.public()}

    @app.post(
        "/api/v1/models/{model_id}/switch-to",
        dependencies=[Depends(require_control)],
    )
    def switch_model(model_id: str, body: SwitchRequest, request: Request) -> dict[str, Any]:
        # Validate the complete target before touching the currently healthy runtime.
        target = find_model(model_id)
        profiles = target["manifest"].get("profiles", {})
        if not target["ready_to_start"]:
            raise HTTPException(
                status_code=400,
                detail={"message": "target model is not ready", "errors": target["errors"]},
            )
        if body.profile not in profiles:
            raise HTTPException(status_code=400, detail=f"profile not found: {body.profile}")
        merged_switch = _merge_profile_for_record(
            profiles[body.profile],
            body.model_dump(exclude={"profile", "port", "force", "debug_busy", "stop_timeout_seconds"}),
            target,
        )
        _validate_parallel_for_record(target, merged_switch)

        with request.app.state.lifecycle_lock:
            runtimes = [
                job for job in request.app.state.jobs.active()
                if job.action == "start" and job.state in {"starting", "loading", "running"}
            ]
            if any(job.model_id == model_id for job in runtimes):
                existing = request.app.state.jobs.active_for_model(model_id)
                return {"job": existing.public() if existing else None, "existing": True}

            busy_runtime = None
            for runtime in runtimes:
                if runtime_is_busy(runtime):
                    busy_runtime = runtime
                    break
            if busy_runtime and not body.force:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "model_in_use",
                        "message": f"current model {busy_runtime.model_id} has a processing slot",
                    },
                )
            for runtime in runtimes:
                request.app.state.jobs.update(runtime, state="stopping")
            switch_job = request.app.state.jobs.create("switch", model_id, "stopping")
        audit(
            request,
            "switch_requested",
            model=model_id,
            job=switch_job.id,
            force=body.force,
            current_models=[runtime.model_id for runtime in runtimes],
        )

        def switch_worker() -> None:
            jobs = request.app.state.jobs
            try:
                for runtime in runtimes:
                    exit_code = None
                    if runtime.runtime_id or runtime.pid:
                        exit_code = request.app.state.process_manager.stop(
                            RuntimeHandle(runtime_id=runtime.runtime_id or "", pid=runtime.pid),
                            timeout=float(body.stop_timeout_seconds),
                        )
                    jobs.update(runtime, state="stopped", exit_code=exit_code)

                jobs.update(switch_job, state="starting")
                start_body = body.model_copy(update={"port": None})
                start_job = begin_start(
                    request,
                    target,
                    start_body,
                    ignore_job_ids={switch_job.id},
                )
                deadline = time.monotonic() + 900.0
                while time.monotonic() < deadline:
                    current = jobs.get(start_job.id)
                    if not current:
                        raise RuntimeError("start job disappeared")
                    if current.state == "running":
                        jobs.update(
                            switch_job,
                            state="running",
                            port=current.port,
                            runtime_id=current.runtime_id,
                            parallel=current.parallel,
                        )
                        audit(request, "switch_completed", model=model_id, job=switch_job.id, start_job=start_job.id)
                        return
                    if current.state == "failed":
                        jobs.update(switch_job, state="failed", error=current.error)
                        audit(
                            request,
                            "switch_failed",
                            model=model_id,
                            job=switch_job.id,
                            error=current.error,
                        )
                        return
                    if current.state in {"stopping", "stopped"}:
                        jobs.update(switch_job, state="stopped")
                        return
                    time.sleep(0.1)
                jobs.update(switch_job, state="failed", error="switch timeout")
            except Exception as exc:
                jobs.update(switch_job, state="failed", error=str(exc))
                audit(request, "switch_failed", model=model_id, job=switch_job.id, error=str(exc))

        threading.Thread(target=switch_worker, daemon=True).start()
        return {
            "job": switch_job.public(),
            "stopping_jobs": [runtime.public() for runtime in runtimes],
        }

    static_dir = Path(__file__).with_name("static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        # Admin UI assets change between releases; always revalidate so a
        # browser left open on an older bundle does not keep stale JS.
        return FileResponse(
            static_dir / "index.html",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/ui/{filename}", include_in_schema=False)
    async def static_file(filename: str) -> FileResponse:
        # Keep static serving explicit and bounded instead of mounting a broad directory.
        allowed = {"styles.css", "app.js"}
        if filename not in allowed:
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            static_dir / filename,
            headers={"Cache-Control": "no-cache"},
        )

    return app


app = create_app()
