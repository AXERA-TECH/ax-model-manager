# AXERA Model Manager 用户指南

本文是 Model Manager 的详细使用说明，包括架构、模型包规范、本地开发、板端安装、
配置、API 调用、打包回归、安全说明和当前限制。

如果只需要快速跑起来，请先看根目录的 [README](../README.md)。

---

## 目标与边界

Model Manager 只做管理平面，不做推理数据面：

```text
上位机 / Web Admin UI
    ├── Model Manager API :18090      管理、配置、任务、日志、审计、资源快照
    └── llama-server :18080-18089     OpenAI-compatible 推理 API
```

聊天、图片理解、OCR、ASR、TTS 等推理请求应直接访问 llama-server。Model Manager
不代理 prompt 和 response，避免把管理服务变成推理瓶颈。

### 核心原则

1. 模型根目录可配置，一个模型一个目录。文档中的 `<模型文件夹>` 是脱敏占位符，
   部署时替换为实际路径，不要把真实路径提交到公开文档。
2. 前端和上位机不提交任意 shell 命令，只提交结构化 JSON Profile。
3. llama-server 由 `ax-model-*` systemd transient unit 托管，Manager 重启不影响推理。
4. 停止、重启、切换前检查 llama-server `/slots`，避免误杀正在处理的请求。
5. 控制动作写入 audit。
6. 模型路径必须留在配置的 model root 内，防止路径穿越和 symlink escape。
7. tempmon 保持只读，只提供设备状态。

## 架构

```text
┌────────────────────────────┐
│ Browser Web UI / 上位机     │
└────────────┬───────────────┘
             │ HTTP + Bearer token
┌────────────▼───────────────┐
│ Model Manager API :18090   │
│ ├─ Scanner                 │
│ ├─ Manifest validator      │
│ ├─ Profile store           │
│ ├─ Job manager             │
│ ├─ Process/systemd backend │
│ ├─ Audit/log store         │
│ ├─ Resource monitor        │
│ └─ Static Web Admin UI     │
└───────┬──────────────┬─────┘
        │              │
        │ systemd-run  │ localhost /api/stats
┌───────▼────────┐ ┌───▼──────────────┐
│ llama-server   │ │ tempmon :8080    │
│ :18080-18089   │ │ OS/CMM/temp/net  │
└───────┬────────┘ └──────────────────┘
        │
        ▼ OpenAI-compatible API
Chat / Vision / OCR / ASR / TTS clients
```

### 服务与端口

| 服务 | 默认端口 | 说明 |
|---|---:|---|
| [tempmon](https://github.com/AXERA-TECH/tempmon) | 8080 | 只读板卡监控 agent；systemd 控制模式的启动前资源检查依赖它 |
| llama-server | 18080-18089 | 推理端口池，可同时运行多个不同模型 |
| Model Manager | 18090 | 管理 API、Web Admin UI、OpenAPI 文档 |

## 相关资源

| 资源 | 地址 | 说明 |
|---|---|---|
| HuggingFace 模型集合 | <https://huggingface.co/collections/AXERA-TECH/ax8860-llamacpp> | AX8860 llama.cpp 模型集合，包含 LLM、视觉、OCR、ASR、TTS、生图、视频等；获取最新模型/权重 |
| ax-model-manager 源码 | <https://github.com/AXERA-TECH/ax-model-manager> | 项目源码、Release 安装包和更新说明；获取最新程序版本 |

模型下载后放到模型根目录的一级文件夹中；程序更新前先停止运行中的模型，并备份
`/etc/axera/model-manager/config.json`。

## 主要功能

### 模型发现与校验

- 扫描 model root 下的一级模型目录。
- 识别 `llama-server`、`llama-tts`、`llama-mtmd-cli`、`llama-cli`。
- 识别 `axdiffusion-server`（H3 Image / H3 Video / Ref2V）：模型包带
  `axdiffusion.json` 与 `bin/axdiffusion-server` 时，自动推断启动模板、
  `/health`、`openai-images` / `openai-videos` 接口和默认端口，不需要
  `model.json`（0.8.1+）。
- 读取并校验 `model.json`。
- 对没有 `model.json` 的包生成 inferred draft，用户确认后保存为 user manifest。
- 校验 binary、GGUF、mmproj、acoustic、chat template、kernels。
- 返回 `errors`、`warnings`、`ready_to_start`。
- 防止 symlink escape 和路径穿越。

### Profile 与启动参数

- Profile 保存、删除、复制、重置、Diff。
- 启动前可预览实际 llama-server 命令。
- 支持 context、batch、ubatch、cache RAM、ctxcp、MTP、reasoning
  （off/on/auto）、reasoning_effort（default/low/medium/xhigh）、端口、
  image token 上限、采样参数、线程、HTTP 线程和安全白名单环境变量。
- `reasoning` 默认是 `off`：Profile 未显式配置时也会追加 `--reasoning off`。
- `reasoning_effort` 只有 chat template 支持时才生效（Qwen3.8 支持
  low/medium/xhigh；Qwen3.5/3.6 会忽略），其他值会在校验阶段拒绝。
- 支持为 llama-server 追加 `--metrics`，暴露 Prometheus 累计指标。
- 常用 context 档位：4K / 8K / 16K / 32K / 64K / 128K / 256K。

### 生命周期管理

- start / stop / restart / switch。
- 多个不同模型并行运行，自动从 18080-18089 分配端口。
- `max_running_models` 达到上限时可由用户确认 `force: true`。
- 启动前检查 CMM、OS memory 和 SoC 温度阈值。
- 停止前通过 `/slots` 做 IN USE guard。
- Manager 重启后可 reconcile runtime，支持孤儿 runtime adopt / stop。
- job 状态持久化，服务重启后仍能查看历史。

### 资源观测

- `GET /api/v1/resources` 提供当前板卡资源快照。
- CPU percent 通过 `/proc/stat` 两次采样差值计算。
- 提供 CPU load、CPU/NPU 利用率、OS used、CMM used、DDR 带宽、RX/TX、SoC 温度、llama RSS 的进程内最大值。
- `POST /api/v1/resources/max/reset` 只清除 max，不改变当前值。
- Dashboard 继续返回 `resources` 当前快照，并额外包含 `resource_monitor`。

### Web Admin UI

内置 Web UI 采用「概览 / 模型 / 验证 / 任务 / 设置」五个标签：

- 概览：设备状态、CPU / NPU 使用率、CMM / OS 内存、DDR 带宽、SoC 温度环形指标、快速验证入口、OpenAI 兼容 API。
- OpenAI 兼容 API：多个运行时用标签切换，一次显示一个模型的 Base URL / 模型 ID / 请求示例；生图模型显示 Images API 和网页入口。
- 模型：模型卡片、搜索、能力筛选、状态筛选（全部 / 已启动 / 已停止 / 可启动 / 异常）、详情、manifest / artifacts 校验、启动参数。
- 启动参数的「预览命令」以 shell 脚本格式输出：`cd`、`export`、反斜杠续行，并提供「复制命令」。
- 验证：LiteWebUI 嵌入和接口地址。
- 任务：Jobs、日志尾部、错误高亮、日志下载、Audit 记录。
- 设置：模型根目录、Manager 端口、进程后端、Agent / BSP 信息、主题。
- 明暗主题。

![AXERA Model Manager Web Admin UI](../assets/web-admin-ui-v2.png)

#### Lite WebUI 快速演示

Web Admin UI 可以嵌入 Lite WebUI，用当前 running runtime 快速做一次真实
OpenAI-compatible 聊天冒烟测试。Manager 只负责生成链接：

```text
http://<board-ip>:18100/?api=http://<board-ip>:18080&model=<runtime-model-id>&ctx=<context>
```

Lite WebUI 支持 `api`、`model` 和 `ctx` URL 参数，被打开后会自动选中该 endpoint 和模型，
并把客户端上下文窗口同步成运行时的真实 `-c`（Manager 从 llama-server 的 `/props`
读取 `n_ctx`）。这样在 Manager 里把上下文改成 32K / 256K 后，演示页不会还按 8K 计算，
也就不会在 4K/8K 处误报上下文已满。
Lite WebUI 是独立静态前端，Manager 不打包、不代理、不保存它的浏览器数据。如果
未部署 Lite WebUI，请单独把它安装在：

```text
http://<board-ip>:18100/
```

### OCR / ASR / TTS 预设

当前内置稳定包推荐配置：

| 模型类型 | 预设 |
|---|---|
| MiniCPM-OCR | 4K context、batch/ubatch 256、ctxcp 8、4 GiB cache RAM |
| Qwen3-ASR | 最小 4K server 参数，不追加通用 LLM 参数 |
| VoxCPM2 | 8K context、batch 1024、8 threads、1 HTTP thread、自动加载 acoustic GGUF |
| Qwen3-TTS | 标记为 one-shot task，不作为长驻服务误启动 |

## 模型包目录规范

推荐结构：

```text
<模型文件夹>/
└── My-Model-AX8860-llama.cpp/
    ├── model.json
    ├── bin/
    │   └── llama-server
    ├── model.gguf
    ├── mmproj-model.gguf
    ├── chat_template.jinja
    └── kernels/
```

`model.json` 示例：

```json
{
  "schema_version": 1,
  "id": "my-model",
  "name": "My Model",
  "version": "1",
  "engine": "llama-server",
  "artifacts": {
    "binary": "bin/llama-server",
    "model": "model.gguf",
    "mmproj": "mmproj-model.gguf",
    "chat_template": "chat_template.jinja",
    "kernels": "kernels"
  },
  "capabilities": ["text", "image"],
  "runtime_type": "service",
  "max_context": 32768,
  "defaults": {
    "system_prompt": "You are a concise assistant.",
    "max_output_tokens": 4096,
    "kv_cache_quantization": "E4M3",
    "attention_quantization": "MXFP4",
    "speculative": {
      "type": "draft-mtp",
      "enabled": false,
      "draft_n_max": 3
    }
  },
  "profiles": {
    "default": {
      "context": 4096,
      "batch": 4096,
      "ubatch": 4096,
      "cache_ram": 0,
      "ctxcp": 0,
      "mtp": false,
      "metrics": false,
      "reasoning": "off",
      "reasoning_effort": "default",
      "sampling": {
        "temperature": 0
      }
    }
  }
}
```

说明：

- `id` 只能使用小写字母、数字、`.`、`_`、`-`。
- artifacts 路径必须位于模型目录内。
- `runtime_type=task` 的模型不能作为长驻 service 启动。
- `defaults` 是给上位机展示和生成请求用的模型包默认值，不是任意 shell 配置。
- `metrics=true` 会为 llama-server 追加 `--metrics`。

### 非 llama 运行时（图像生成等）

`engine` 支持 `llama-server`、`llama-tts`、`llama-mtmd-cli`、`llama-cli` 和
`axdiffusion-server`。非 llama 运行时通过 `launch` 模板启动，而不是 llama 参数：

```json
{
  "engine": "axdiffusion-server",
  "artifacts": {
    "binary": "bin/axdiffusion-server",
    "model": "axdiffusion.json"
  },
  "capabilities": ["image_gen"],
  "launch": {
    "argv": ["--model", ".", "--port", "{port}", "--out-dir", "output", "--lora-dir", "loras"],
    "health_path": "/health",
    "out_dir": "output",
    "default_port": 18500
  },
  "api": {
    "type": "openai-images",
    "base_path": "/v1",
    "endpoints": [
      "/v1/images/generations",
      "/v1/models",
      "/v1/loras",
      "/v1/jobs",
      "/health"
    ],
    "web_ui": "/"
  }
}
```

- `launch.argv` 是参数数组，不经过 shell；支持 `{port}`、`{model_dir}`、`{out_dir}` 占位符。
- `launch.default_port` 是该模型的首选端口（可为 18080–18089 之外的端口）；被占用时返回 409。
- `api` 是给上位机/第三方 UI 看的元数据，Manager 不校验其业务语义，只校验格式。
- 图像生成模型的完整调用方式见 [docs/image-generation.md](image-generation.md)。

## 本地开发

要求：

- Python 3.10+
- curl 可选

```bash
python3 -m venv .venv
.venv/bin/pip install -r backend/requirements-dev.txt
.venv/bin/pip install -e backend

.venv/bin/python -m pytest backend/tests -q
./scripts/dev_server.sh
```

本地服务：

```text
UI:        http://127.0.0.1:18090/
API docs:  http://127.0.0.1:18090/docs
OpenAPI:   http://127.0.0.1:18090/openapi.json
Token:     local-dev-token
```

本地模式使用 fixture 和 fake subprocess，不需要真实板卡。若端口被占用：

```bash
AX_MODEL_MANAGER_PORT=18092 ./scripts/dev_server.sh
```

## 板端安装

### 前置条件

1. A256S 板卡可运行 Python 3.10–3.13。
2. 使用 systemd，并安装 curl。
3. 模型包已放在配置的模型根目录，例如 `<模型文件夹>`。
4. tempmon agent 建议在板端 `8080` 端口运行。Release 包内置 tempmon 2.3.0，
   安装时如果未检测到已有 tempmon 会自动安装；也可以从
   [AXERA-TECH/tempmon](https://github.com/AXERA-TECH/tempmon) 单独获取。
5. llama-server 可执行文件、GGUF、mmproj、kernels 等由模型包自带。

### 安装

在板端源码目录以 root 执行：

```bash
./scripts/install.sh \
  --model-root "<模型文件夹>" \
  --data-dir /var/lib/axera-model-manager
```

首次安装会生成随机 Bearer token，并写入：

```text
/etc/axera/model-manager/config.json
```

文件权限为 `0600`。如需显式指定 token：

```bash
./scripts/install.sh \
  --model-root "<模型文件夹>" \
  --data-dir /var/lib/axera-model-manager \
  --token "<your-token>"
```

可信网络内可以关闭 Bearer token：

```bash
./scripts/install.sh \
  --model-root "<模型文件夹>" \
  --data-dir /var/lib/axera-model-manager \
  --no-token
```

`--no-token` 会写入空的 `auth_token`，API 和 Web UI 无需登录即可访问。仅建议在隔离或可信网络中使用。

#### 同时安装 LiteWebUI

LiteWebUI 是独立的静态前端，默认不随 Manager 安装。需要「验证」页的演示功能时：

```bash
# 从 GitHub Release 下载最新版
./scripts/install.sh --model-root "<模型文件夹>" --with-litewubui

# 指定版本
./scripts/install.sh --model-root "<模型文件夹>" --with-litewubui=1.0.0

# 离线安装（板子访问不了 GitHub 时）
./scripts/install.sh --model-root "<模型文件夹>" \
  --litewebui-tarball /path/to/lite-webui-1.0.0.tar.gz
```

安装到 `/opt/litewebui`，用 `litewebui.service` 在 `:18100` 提供服务。
下载地址：<https://github.com/AXERA-TECH/lite_webui/releases>

Release 包内置 aarch64 离线 wheelhouse（CPython 3.10–3.13）和 tempmon 2.3.0，
安装时不需要外网；源码安装则需要 PyPI。不想安装内置 tempmon 时可以加 `--no-tempmon`。

`--data-dir` 默认 `/var/lib/axera-model-manager`，存放 job 日志、审计记录和用户
manifest 覆盖文件；模型文件不放在这里。

安装位置：

```text
/opt/axera-model-manager
/etc/axera/model-manager/config.json
/var/lib/axera-model-manager
```

系统服务：

```text
axera-model-manager.service
axera-model-manager-rotate.timer
axera-model-manager-rotate.service
ax-model-*.service
```

安装脚本会创建 systemd hardening 配置，并为没有 logrotate 的镜像提供每小时
copytruncate 旋转 timer。单个日志超过 50 MiB 时压缩，默认保留 14 个。

### 验证

```bash
systemctl status axera-model-manager.service --no-pager
curl http://127.0.0.1:18090/health
```

浏览器访问：

```text
http://<board-ip>:18090/
```

API 文档：

```text
http://<board-ip>:18090/docs
```

### 升级 / 回滚 / 卸载

```bash
# 升级；只停止 Manager，不停止已经运行的 ax-model-* 推理服务
./scripts/upgrade.sh

# 查看与恢复升级备份
./scripts/rollback.sh --list
./scripts/rollback.sh

# 卸载；默认保留 config、数据、日志和推理 runtime
./scripts/uninstall.sh

# 确认没有推理任务后，停止 runtime 或清理状态
./scripts/uninstall.sh --stop-runtimes
./scripts/uninstall.sh --stop-runtimes --purge
```

## 配置

参考 `config.example.json`：

```json
{
  "model_root": "<模型文件夹>",
  "manager_port": 18090,
  "llama_port_min": 18080,
  "llama_port_max": 18089,
  "data_dir": "/var/lib/axera-model-manager",
  "read_only": true,
  "enable_control": false,
  "process_backend": "none",
  "max_running_models": 1,
  "min_free_cmm_mb": 1024,
  "min_os_available_mb": 1024,
  "max_npu_temp_c": 85.0,
  "auth_token": "",
  "allowed_origins": []
}
```

关键字段：

| 字段 | 说明 |
|---|---|
| `model_root` | 模型包根目录；可在 Web Admin UI 的 Settings 中修改 |
| `llama_port_min/max` | llama-server 端口池 |
| `read_only` | true 时只允许读取 |
| `enable_control` | true 时允许启动/停止/重启/切换 |
| `process_backend` | `none`、`fake-subprocess` 或 `systemd` |
| `max_running_models` | 最大并行模型数 |
| `min_free_cmm_mb` | 启动前最小 CMM 余量 |
| `min_os_available_mb` | 启动前最小 OS 可用内存 |
| `max_npu_temp_c` | 启动前 SoC 温度阈值（字段名保留 npu 以兼容 API） |
| `auth_token` | Manager API Bearer token |
| `allowed_origins` | 浏览器跨源访问白名单 |

配置文件权限应保持 `0600`，不要提交真实 token。

### 修改模型根目录

Web Admin UI 右上角 `⚙`，或「设置」标签里的「修改配置」，可以修改 `model_root`：

```text
Model root directory
[ <model-root> ]
[Validate] [Save & Scan]
```

`Save & Scan` 会：

1. 校验路径必须是存在的绝对目录；
2. 拒绝 `/`、Manager data_dir 及其子目录；
3. 有运行中的模型时拒绝修改；
4. 保存配置；
5. 立即重新扫描该目录。

也可以直接调用：

```bash
curl -X PUT "$MANAGER/api/v1/config" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model_root": "<model-root>"}'

curl -X POST "$MANAGER/api/v1/models/scan" \
  -H "Authorization: Bearer $TOKEN"
```

`POST /api/v1/models/scan` 返回发现的模型数量、可启动数量和扫描错误。

模型目录扫描有 **10 秒缓存**：自动轮询复用缓存，`POST /api/v1/models/scan`（或 UI 的「刷新」按钮）会强制重扫。配置变更、Profile 保存 / 重置 / 删除、manifest 确认会使缓存失效。

注意：修改 `model_root` 不会移动已有模型；旧路径下的模型会从列表中消失。

## API 调用方式

除 `/health` 外，主要 API 都需要认证：

```http
Authorization: Bearer <your-token>
```

### 1. 检查服务

```bash
MANAGER=http://<board-ip>:18090
TOKEN=<your-token>

curl "$MANAGER/health"
curl -H "Authorization: Bearer $TOKEN" "$MANAGER/api/v1/config"
```

### 2. 获取模型列表

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "$MANAGER/api/v1/models"
```

返回模型摘要、能力、manifest 状态、profiles、active job 和校验结果。

### 3. 校验模型

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "$MANAGER/api/v1/models/<model-id>/validate"
```

### 4. 预览启动命令

```bash
curl -X POST "$MANAGER/api/v1/models/<model-id>/preview" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "profile": "default",
    "context": 4096,
    "batch": 4096,
    "ubatch": 4096,
    "mtp": false,
    "metrics": false,
    "sampling": {"temperature": 0}
  }'
```

### 5. 启动模型

```bash
curl -X POST "$MANAGER/api/v1/models/<model-id>/start" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "profile": "default",
    "context": 4096,
    "batch": 4096,
    "ubatch": 4096,
    "mtp": false,
    "metrics": false,
    "sampling": {"temperature": 0}
  }'
```

返回 job。启动是异步的，需要轮询：

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "$MANAGER/api/v1/jobs/<job-id>"
```

job 进入 `running` 后，从返回值读取：

```text
port
runtime_endpoint
runtime_models
log_path
```

注意：`runtime_endpoint` 是板端本机视角，通常是 `http://127.0.0.1:<port>`。
上位机应访问：

```text
http://<board-ip>:<port>
```

### 6. 直接调用 llama-server

先查询实际 model ID：

```bash
RUNTIME=http://<board-ip>:18080
curl "$RUNTIME/v1/models"
```

发送 chat 请求：

```bash
curl -X POST "$RUNTIME/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "<runtime-model-id>",
    "messages": [
      {"role": "user", "content": "你好，请介绍一下你自己。"}
    ],
    "stream": true
  }'
```

最终 usage / timings 可提供：

```text
prompt_tokens
completion_tokens
cached_tokens
prompt_ms
prompt_per_second
predicted_ms
predicted_per_second
predicted_per_token_ms
```

上位机可自行记录 wall time 来计算 TTFT 和 E2E。

### 7. 查看资源状态

```bash
curl -H "Authorization: Bearer $TOKEN" "$MANAGER/api/v1/resources"
```

返回当前 OS/CMM、CPU percent、NPU 利用率、DDR 带宽、load、SoC 温度、磁盘、网络、llama 进程，以及
Manager 进程内维护的资源最大值：

```json
{
  "current": {
    "cpu_percent": 3.25,
    "os_memory": {},
    "cmm": {},
    "net": {},
    "npu": {}
  },
  "max": {
    "cpu_percent": 3.25,
    "os_used_kb": 1,
    "cmm_used_kb": 1,
    "rx_mbps": 0.0,
    "tx_mbps": 0.0,
    "npu_temp_c": 40.0,
    "llama_rss_kb": 1
  },
  "sample_count": 1,
  "sampling": "on-request"
}
```

清除最大值：

```bash
curl -X POST "$MANAGER/api/v1/resources/max/reset" \
  -H "Authorization: Bearer $TOKEN"
```

聚合视图仍可使用：

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "$MANAGER/api/v1/dashboard"
```

### 8. 停止模型

```bash
curl -X POST "$MANAGER/api/v1/models/<model-id>/stop" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mode": "block", "timeout_seconds": 5}'
```

如果 `/slots` 显示模型正在处理请求，默认停止会被拒绝。确认风险后可传：

```json
{"mode": "block", "timeout_seconds": 5, "force": true}
```

### 9. 查看任务日志与审计

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "$MANAGER/api/v1/jobs/<job-id>/logs?lines=200"

curl -H "Authorization: Bearer $TOKEN" \
  "$MANAGER/api/v1/audit"
```

## API 总览

| Method | Path | 说明 |
|---|---|---|
| GET | `/health` | 公开健康检查、版本和模式 |
| GET | `/api/v1/config` | 读取配置，不返回 token |
| PUT | `/api/v1/config` | 修改最大并行模型数 |
| GET | `/api/v1/models` | 模型列表 |
| GET | `/api/v1/models/{id}` | 模型详情和最近任务 |
| GET | `/api/v1/models/{id}/manifest` | 读取 manifest |
| POST | `/api/v1/models/{id}/manifest/confirm` | 确认 inferred manifest |
| GET | `/api/v1/models/{id}/validate` | 校验 manifest 和 artifacts |
| PUT | `/api/v1/models/{id}/profiles/{profile}` | 保存 profile |
| DELETE | `/api/v1/models/{id}/profiles/{profile}` | 删除 profile |
| POST | `/api/v1/models/{id}/profiles/{profile}/duplicate` | 复制 profile |
| POST | `/api/v1/models/{id}/profiles/{profile}/reset` | 重置 profile |
| GET | `/api/v1/models/{id}/profiles/{left}/diff/{right}` | Profile diff |
| POST | `/api/v1/models/{id}/preview` | 预览启动命令 |
| POST | `/api/v1/models/{id}/start` | 启动模型 |
| POST | `/api/v1/models/{id}/stop` | 停止模型 |
| POST | `/api/v1/models/{id}/restart` | 重启模型 |
| POST | `/api/v1/models/{id}/switch-to` | 切换模型 |
| GET | `/api/v1/runtimes` | Runtime reconcile 和孤儿扫描 |
| POST | `/api/v1/runtimes/{runtime_id}/adopt` | 接管孤儿 runtime |
| POST | `/api/v1/runtimes/{runtime_id}/stop` | 停止孤儿 runtime |
| GET | `/api/v1/jobs` | Job 列表 |
| GET | `/api/v1/jobs/{job_id}` | Job 状态 |
| GET | `/api/v1/jobs/{job_id}/logs` | Job 日志 |
| GET | `/api/v1/audit` | 审计记录 |
| GET | `/api/v1/dashboard` | 聚合 dashboard 与资源快照 |
| GET | `/api/v1/resources` | 当前资源、CPU percent 和资源最大值 |
| POST | `/api/v1/resources/max/reset` | 清除资源最大值 |

机器可读接口定义：

```text
/openapi.json
/docs
```

## 打包与回归

```bash
./scripts/package.sh

AX_MODEL_MANAGER_TOKEN="$TOKEN" \
  ./scripts/regression.sh http://<board-ip>:18090
```

Release 包不包含 `.git`、`.venv`、`dist`、`.secrets` 和本地 fixture。

日常真板生命周期测试默认使用小型文本模型；大模型只用于内存、长上下文、性能或
客户指定专项，不作为默认回归模型。

## 安全说明

- Manager 控制 API 使用单一 Bearer token，适合调试和单机送测阶段。
- token 保存在板端配置文件中，配置权限应为 `0600`。
- 不要把 token、真实板卡 IP、密码或私有模型路径提交到 Git。
- 浏览器 Web 上位机直连 Manager 时需要配置 `allowed_origins`。
- 当前没有多用户、角色、租户和细粒度权限体系。
- 生产暴露到不可信网络前，应增加 HTTPS、反向代理、审计和权限控制。

## 当前限制

- 不负责模型下载或 Hugging Face 差异化更新。
- 不代理 OpenAI 推理流量。
- NPU utilization 由 tempmon 2.2.0+ 提供（`npu.util_avg`）；Manager 只做透传和展示。
- 资源 max 保存在 Manager 进程内，Manager 重启后重建。
- llama-server 当前由 Manager 固定以 `-np 1` 启动，多个请求会在同一服务内排队。
- Manager 的多模型并行不等价于同一个模型的多 batch 并行推理。
- ViT 单独耗时未从 llama-server response 中拆出。

## 目录结构

```text
backend/
  ax_model_manager/   FastAPI 服务、扫描、manifest、进程与 job 管理
  static/             内置 Web Admin UI
  tests/              单元与 API 测试
scripts/
  install.sh          板端安装
  upgrade.sh          升级
  rollback.sh         回滚
  uninstall.sh        卸载
  package.sh          打包
  regression.sh       API/UI 冒烟回归
```

上位机开发同事可按本文的 “目标与边界”、“API 调用方式” 和 “当前限制” 章节对接。
第三方 UI / 上位机团队优先阅读
[`docs/third-party-ui-integration.md`](docs/third-party-ui-integration.md)。

更偏项目维护者和 coding agent 的架构上下文、开发守则见
[`docs/skills.md`](docs/skills.md)。

---

## License

MIT License，见 [LICENSE](../LICENSE)。
