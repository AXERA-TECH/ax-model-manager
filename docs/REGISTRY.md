# 内网模型仓库（ModelZoo）

Model Manager 可以从一个**内网 HTTP 仓库**发现、安装和增量更新模型，板端不需要访问
Hugging Face / ModelScope。公网同步只在仓库服务器上做。

```text
HF / ModelScope          （仅仓库服务器访问）
        │ ax-model-zoo sync
        ▼
内网 ModelZoo（nginx / axzoo，静态文件 + index.json + manifest.json）
        │ HTTP Range
        ▼
AX8860 板子：ax-model-manager「仓库」Tab
```

## 目录规范

```text
<root>/
├── index.json                     # 全局索引
└── models/
    └── <repo-name>/               # 目录名 = 模型 ID = HF repo 名
        ├── manifest.json          # 文件清单 + sha256 + revision
        ├── model.json             # 板端启动描述（可选，缺失时由 Manager 推断）
        └── ...                    # gguf / bin / kernels
```

`<repo-name>` 与板端 `model_root` 下的一级目录一一对应，安装后 scanner 直接识别。

## manifest.json

```json
{
  "schema_version": 1,
  "id": "Qwen3.5-0.8B-AX8860-llama.cpp",
  "name": "Qwen3.5-0.8B",
  "revision": "504512101c2d",
  "revision_full": "504512101c2d1ba9ff4fadbda82dfe41bd7c8031f67679502c205ac69bdca97f",
  "updated_at": "2026-11-29T13:24:12+08:00",
  "synced_at": "2026-11-29T13:24:12+08:00",
  "size_bytes": 1190337056,
  "file_count": 34,
  "capabilities": ["text", "image"],
  "engine": "llama-server",
  "max_context": 32768,
  "source": {"type": "local", "path": "/srv/modelzoo/models/Qwen3.5-0.8B-AX8860-llama.cpp"},
  "files": [
    {"path": "qwen3.5-0.8b-q8_0.gguf", "size": 833592256, "sha256": "63b6...", "executable": false},
    {"path": "bin/llama-server", "size": 16179280, "sha256": "ab12...", "executable": true}
  ]
}
```

| 字段 | 说明 |
|---|---|
| `revision` | 内容寻址：`sha256(每个文件的 "path\0sha256\n")[:12]`；内容变就变 |
| `files[].sha256` | 板端完整性校验 + 增量更新的依据 |
| `files[].executable` | 下载后 `chmod 755` |
| `size_bytes` | 全部文件之和，用于磁盘预检 |

## index.json

```json
{
  "schema_version": 1,
  "registry": "axera-internal",
  "generated_at": "2026-11-29T13:24:12+08:00",
  "model_count": 1,
  "models": [
    {
      "id": "Qwen3.5-0.8B-AX8860-llama.cpp",
      "revision": "504512101c2d",
      "size_bytes": 1190337056,
      "updated_at": "2026-11-29T13:24:12+08:00",
      "capabilities": ["text", "image"],
      "summary": "Qwen3.5-0.8B"
    }
  ]
}
```

## 板端配置

`/etc/axera/model-manager/config.json`：

```json
{
  "registry_enabled": true,
  "registry_url": "http://10.126.x.x:8090",
  "registry_token": "",
  "registry_cache_ttl_seconds": 300,
  "download_max_concurrency": 1,
  "download_speed_limit_mbps": 0
}
```

| 字段 | 说明 |
|---|---|
| `registry_enabled` | 是否启用「仓库」Tab 与下载 API |
| `registry_url` | 仓库根地址（`http://` 或 `https://`） |
| `registry_token` | 可选，`Authorization: Bearer <token>` |
| `registry_cache_ttl_seconds` | `index.json` 内存缓存时间 |
| `download_speed_limit_mbps` | 预留字段，0 表示不限速 |

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/registry` | 仓库可达性、模型数、索引时间、下载任务 |
| GET | `/api/v1/registry/models` | 远端列表 + 本地状态 |
| POST | `/api/v1/registry/refresh` | 强制刷新索引 |
| POST | `/api/v1/registry/models/{id}/install` | 创建安装 / 更新任务 |
| GET | `/api/v1/downloads` | 下载任务列表 |
| GET | `/api/v1/downloads/{job_id}` | 进度（字节 / 速度 / ETA / 当前文件） |
| POST | `/api/v1/downloads/{job_id}/pause` | 暂停（断点保留） |
| POST | `/api/v1/downloads/{job_id}/resume` | 继续 / 重试 |
| POST | `/api/v1/downloads/{job_id}/cancel` | 取消并清理临时文件 |

### 状态

| 状态 | 含义 |
|---|---|
| `installed` | 本地 `.registry.json` 的 revision 与仓库一致 |
| `outdated` | revision 不一致，可增量更新 |
| `untracked` | 本地有该目录，但不是从仓库安装的（无 `.registry.json`） |
| `not_installed` | 仅仓库有 |
| `local_only` | 仅板子有 |

### 下载状态机

```text
queued → downloading → verifying → installing → done
              │             │
              ├── paused    └── failed
              └── cancelled
```

服务重启后 `queued` / `downloading` / `verifying` / `installing` 的任务会变成 `paused`，
点「继续」从 `.part` 断点续传。

## 仓库服务器

仓库服务端是独立项目 **[ax-model-zoo](https://github.com/AXERA-TECH/ax-model-zoo)**，
协议的权威定义也在那边。Manager 只实现客户端，不包含服务端工具。

服务端常用命令：

```bash
axzoo --root /srv/modelzoo add /path/to/models/Qwen3.5-0.8B-AX8860-llama.cpp
axzoo --root /srv/modelzoo build
axzoo --root /srv/modelzoo serve --port 8090
```

也可以直接用 nginx 托管同一个目录（需要 `Accept-Ranges: bytes`）。
目录规范、`manifest.json` / `index.json` 字段定义见
[ax-model-zoo/docs/REGISTRY.md](https://github.com/AXERA-TECH/ax-model-zoo/blob/main/docs/REGISTRY.md)。

## 安全

- 纯内网 HTTP；需要跨网段时建议 HTTPS 反代。
- `registry_token` 可选。
- 每个 `manifest.json` 都带 `sha256`，下载后逐文件校验，损坏会自动重试。
- 安装过程写入 `<model_root>/.staging/`，校验通过后 `os.replace` 原子切换，
  不会出现「半截模型被 scanner 扫到」。
