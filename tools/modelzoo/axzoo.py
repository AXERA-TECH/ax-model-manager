#!/usr/bin/env python3
"""axzoo — 内网模型仓库（ModelZoo）命令行工具。

只依赖标准库，可直接拷到服务器运行。

子命令：
  add     把一个模型目录复制进仓库
  build   重新计算 manifest.json / index.json（内容寻址的 revision）
  list    列出仓库模型
  verify  校验文件 sha256
  serve   启动静态 HTTP 服务（支持 Range 断点续传）
  info    打印仓库摘要

示例：
  python3 axzoo.py --root /data/qtang/modelzoo-ax8860 build
  python3 axzoo.py --root /data/qtang/modelzoo-ax8860 serve --port 8090
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

CHUNK = 8 * 1024 * 1024
MANIFEST_NAME = "manifest.json"
INDEX_NAME = "index.json"
REGISTRY_ID = "axera-internal"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path, chunk: int = CHUNK) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def iter_model_files(model_dir: Path) -> Iterator[tuple[Path, str]]:
    """Yield (path, relative posix path) for files that belong to the package."""
    for path in sorted(model_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(model_dir).as_posix()
        # manifest.json is generated metadata, not a package artifact.
        if rel == MANIFEST_NAME:
            continue
        # Skip hidden files/directories (e.g. .git, .staging, .DS_Store).
        if any(part.startswith(".") for part in Path(rel).parts):
            continue
        yield path, rel


def content_revision(files: list[dict[str, Any]]) -> str:
    """Deterministic revision: changes iff any file path/hash changes."""
    digest = hashlib.sha256()
    for item in files:
        digest.update(item["path"].encode())
        digest.update(b"\0")
        digest.update(item["sha256"].encode())
        digest.update(b"\n")
    return digest.hexdigest()


def minimal_infer_manifest(model_dir: Path) -> dict[str, Any]:
    """Mirror of ax_model_manager.manifest.infer_manifest (kept in sync manually).

    Only used when ax_model_manager is not importable on this machine.
    """

    def rel(path: Path) -> str:
        return path.relative_to(model_dir).as_posix()

    binaries = sorted(p for p in (model_dir / "bin").glob("llama-*") if p.is_file()) \
        if (model_dir / "bin").is_dir() else []
    preference = ["llama-server", "llama-tts", "llama-mtmd-cli", "llama-cli"]
    binary = next((p for name in preference for p in binaries if p.name == name), None)
    binary = binary or (binaries[0] if binaries else model_dir / "bin" / "llama-server")

    ggufs = [
        p for p in model_dir.rglob("*.gguf")
        if p.is_file() and ".staging" not in p.parts
        and not p.name.lower().startswith("mmproj-")
    ]
    model_file = max(ggufs, key=lambda p: p.stat().st_size, default=None)
    mmproj = next(
        (p for p in model_dir.rglob("*.gguf") if p.is_file() and "mmproj" in p.name.lower()),
        None,
    )
    template = model_dir / "chat_template.jinja"
    kernels = model_dir / "kernels"

    artifacts: dict[str, str] = {"binary": rel(binary)}
    if model_file:
        artifacts["model"] = rel(model_file)
    if mmproj:
        artifacts["mmproj"] = rel(mmproj)
    if template.is_file():
        artifacts["chat_template"] = rel(template)
    if kernels.is_dir():
        artifacts["kernels"] = rel(kernels)

    capabilities = ["text", "image"] if mmproj else ["text"]
    return {
        "schema_version": 1,
        "id": model_dir.name.removesuffix("-AX8860-llama.cpp").lower(),
        "name": model_dir.name,
        "version": "1",
        "engine": "llama-server",
        "runtime_type": "service",
        "artifacts": artifacts,
        "capabilities": capabilities,
        "max_context": 32768,
        "profiles": {
            "default": {
                "context": 32768,
                "batch": 4096,
                "ubatch": 4096,
                "cache_ram": 0,
                "ctxcp": 0,
                "mtp": False,
                "reasoning": "off",
            }
        },
    }


def ensure_model_json(model_dir: Path) -> dict[str, Any]:
    """Generate model.json if the package does not ship one."""

    path = model_dir / "model.json"
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"[warn] invalid model.json: {path}", file=sys.stderr)

    manifest: dict[str, Any]
    try:
        from ax_model_manager.manifest import infer_manifest  # type: ignore

        manifest = infer_manifest(model_dir)
    except Exception:
        manifest = minimal_infer_manifest(model_dir)

    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[info] generated {path}")
    return manifest


def build_model(root: Path, model_dir: Path) -> dict[str, Any]:
    package = ensure_model_json(model_dir)
    files: list[dict[str, Any]] = []
    for path, rel in iter_model_files(model_dir):
        files.append({
            "path": rel,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
            "executable": os.access(path, os.X_OK),
        })
    files.sort(key=lambda item: item["path"])

    revision_full = content_revision(files)
    manifest = {
        "schema_version": 1,
        "id": model_dir.name,
        "name": package.get("name") or model_dir.name,
        "revision": revision_full[:12],
        "revision_full": revision_full,
        "updated_at": now_iso(),
        "synced_at": now_iso(),
        "size_bytes": sum(item["size"] for item in files),
        "file_count": len(files),
        "capabilities": package.get("capabilities", []),
        "engine": package.get("engine"),
        "max_context": package.get("max_context"),
        "source": {"type": "local", "path": str(model_dir)},
        "files": files,
    }
    (model_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[ok] {model_dir.name}  rev={manifest['revision']}  "
          f"{manifest['size_bytes'] / 1e9:.2f} GB  files={manifest['file_count']}")
    return manifest


def build_index(root: Path) -> dict[str, Any]:
    models: list[dict[str, Any]] = []
    for model_dir in sorted((root / "models").glob("*")):
        if not model_dir.is_dir():
            continue
        manifest_path = model_dir / MANIFEST_NAME
        if not manifest_path.is_file():
            print(f"[warn] missing manifest, run build: {model_dir.name}", file=sys.stderr)
            continue
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        models.append({
            "id": data["id"],
            "revision": data["revision"],
            "size_bytes": data["size_bytes"],
            "updated_at": data["updated_at"],
            "capabilities": data.get("capabilities", []),
            "summary": data.get("name"),
        })
    index = {
        "schema_version": 1,
        "registry": REGISTRY_ID,
        "generated_at": now_iso(),
        "model_count": len(models),
        "models": models,
    }
    (root / INDEX_NAME).write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[ok] index.json  models={len(models)}")
    return index


def cmd_add(args: argparse.Namespace) -> int:
    source = Path(args.source).expanduser().resolve()
    if not source.is_dir():
        print(f"not a directory: {source}", file=sys.stderr)
        return 2
    model_id = args.id or source.name
    target = args.root / "models" / model_id
    if target.exists() and not args.force:
        print(f"already exists (use --force): {target}", file=sys.stderr)
        return 2
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    print(f"[info] copying {source} -> {target}")
    shutil.copytree(source, target, symlinks=False)
    build_model(args.root, target)
    build_index(args.root)
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    models_dir = args.root / "models"
    targets = [models_dir / args.model] if args.model else sorted(models_dir.glob("*"))
    for model_dir in targets:
        if model_dir.is_dir():
            build_model(args.root, model_dir)
    build_index(args.root)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    index_path = args.root / INDEX_NAME
    if not index_path.is_file():
        print("index.json missing; run build first", file=sys.stderr)
        return 2
    index = json.loads(index_path.read_text(encoding="utf-8"))
    print(f"{'MODEL':<45} {'REVISION':<14} {'SIZE':>10}  CAPS")
    for item in index["models"]:
        size = item["size_bytes"]
        human = f"{size / 1e9:.2f} GB" if size >= 1e9 else f"{size / 1e6:.1f} MB"
        print(f"{item['id']:<45} {item['revision']:<14} {human:>10}  {','.join(item.get('capabilities', []))}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    models_dir = args.root / "models"
    targets = [models_dir / args.model] if args.model else sorted(models_dir.glob("*"))
    failures = 0
    for model_dir in targets:
        manifest_path = model_dir / MANIFEST_NAME
        if not model_dir.is_dir() or not manifest_path.is_file():
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for item in manifest["files"]:
            path = model_dir / item["path"]
            if not path.is_file():
                print(f"[fail] missing {model_dir.name}/{item['path']}")
                failures += 1
                continue
            if path.stat().st_size != item["size"]:
                print(f"[fail] size {model_dir.name}/{item['path']}")
                failures += 1
                continue
            if sha256_file(path) != item["sha256"]:
                print(f"[fail] sha256 {model_dir.name}/{item['path']}")
                failures += 1
        print(f"[ok] verified {model_dir.name}")
    return 1 if failures else 0


def cmd_info(args: argparse.Namespace) -> int:
    index_path = args.root / INDEX_NAME
    print(f"root      : {args.root}")
    print(f"index     : {'ok' if index_path.is_file() else 'missing'}")
    if index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
        total = sum(item["size_bytes"] for item in index["models"])
        print(f"models    : {index['model_count']}")
        print(f"total     : {total / 1e9:.2f} GB")
        print(f"generated : {index['generated_at']}")
    return 0


class RangeHandler(SimpleHTTPRequestHandler):
    """Static file server with byte-range support (RFC 7233)."""

    server_version = "axzoo/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if os.environ.get("AXZOO_VERBOSE"):
            super().log_message(fmt, *args)

    def end_headers(self) -> None:
        self.send_header("Accept-Ranges", "bytes")
        super().end_headers()

    def send_head(self):  # noqa: ANN201
        path = self.translate_path(self.path)
        if os.path.isdir(path):
            return super().send_head()
        if not os.path.isfile(path):
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return None

        try:
            file_handle = open(path, "rb")
        except OSError:
            self.send_error(HTTPStatus.FORBIDDEN, "Permission denied")
            return None

        size = os.fstat(file_handle.fileno()).st_size
        content_type = self.guess_type(path)
        etag = f'"{size:x}-{int(os.path.getmtime(path)):x}"'
        last_modified = self.date_time_string(int(os.path.getmtime(path)))

        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if range_header and range_header.startswith("bytes=") and "," not in range_header:
            spec = range_header[6:].strip()
            if spec.startswith("-"):
                length = int(spec[1:])
                start = max(0, size - length)
                end = size - 1
            else:
                parts = spec.split("-", 1)
                start = int(parts[0])
                end = int(parts[1]) if parts[1] else size - 1
            if start >= size or start > end:
                file_handle.close()
                self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                return None
            end = min(end, size - 1)
            partial = True

        if self.headers.get("If-None-Match") == etag:
            file_handle.close()
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.end_headers()
            return None

        length = end - start + 1
        self.send_response(HTTPStatus.PARTIAL_CONTENT if partial else HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", last_modified)
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        if self.command == "HEAD":
            file_handle.close()
            return None
        file_handle.seek(start)
        remaining = length
        return _RangeFile(file_handle, remaining)


class _RangeFile:
    """File wrapper that stops after `remaining` bytes."""

    def __init__(self, handle, remaining: int) -> None:
        self.handle = handle
        self.remaining = remaining

    def read(self, size: int = -1) -> bytes:  # noqa: A003
        if self.remaining <= 0:
            return b""
        if size < 0 or size > self.remaining:
            size = self.remaining
        data = self.handle.read(size)
        self.remaining -= len(data)
        return data

    def close(self) -> None:
        self.handle.close()


def cmd_serve(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    if not (root / INDEX_NAME).is_file():
        print(f"[warn] {root / INDEX_NAME} missing; clients will see 404", file=sys.stderr)
    handler = lambda *n, **kw: RangeHandler(*n, directory=str(root), **kw)  # noqa: E731
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"[ok] serving {root} on http://{args.host}:{args.port}")
    print(f"     index   : http://{args.host}:{args.port}/{INDEX_NAME}")
    print(f"     models  : http://{args.host}:{args.port}/models/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[bye]")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="axzoo", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=os.environ.get("AXZOO_ROOT", "/data/qtang/modelzoo-ax8860"),
                        help="仓库根目录（默认 $AXZOO_ROOT 或 /data/qtang/modelzoo-ax8860）")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="把模型目录复制进仓库")
    add.add_argument("source")
    add.add_argument("--id", help="模型 ID（默认目录名）")
    add.add_argument("--force", action="store_true", help="覆盖已有模型")
    add.set_defaults(func=cmd_add)

    build = sub.add_parser("build", help="生成 manifest.json / index.json")
    build.add_argument("--model", help="只处理指定模型")
    build.set_defaults(func=cmd_build)

    listing = sub.add_parser("list", help="列出仓库模型")
    listing.set_defaults(func=cmd_list)

    verify = sub.add_parser("verify", help="校验文件 sha256")
    verify.add_argument("--model", help="只校验指定模型")
    verify.set_defaults(func=cmd_verify)

    info = sub.add_parser("info", help="打印仓库摘要")
    info.set_defaults(func=cmd_info)

    serve = sub.add_parser("serve", help="启动静态 HTTP 服务")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8090)
    serve.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    args.root = Path(args.root).expanduser()
    started = time.time()
    code = args.func(args)
    if os.environ.get("AXZOO_VERBOSE"):
        print(f"[time] {time.time() - started:.1f}s", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
