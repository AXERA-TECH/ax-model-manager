# Releases

## 0.8.8 — 2027-01-01

NP=16 multi-user concurrency capability detection, first-class `-kvu` (`kv_unified`) support, auto-generated `multi-4/8/16` profiles, multiplexed concurrent streaming relay API, and Web UI concurrency controls.

- **每模型并发档位自动识别**：`scanner` 新增 `_supported_parallels`（扫描 `kernels/` 文件名、`kernels/manifest.json`、`kernels/dflash2-banks.json` 及 manifest 显式 `parallel` / `max_parallel` 声明），在 `/api/v1/models` 与 `/api/v1/models/{id}` 暴露 `supported_parallels` 与 `max_parallel`；非 `llama-server` / 专用模型（`axdiffusion-server`、`llama-tts`、ASR、VoxCPM2）固定为 `[1]`；启动/重启/切换超过 `max_parallel` 时返回 HTTP 400 及清晰档位提示
- **一等 `kv_unified` (`-kvu`) 与自动多用户 Profile**：`manifest`、`StartRequest`、`ProfileInput` 新增 `kv_unified` 布尔字段并自动去重追加 `-kvu`；`infer_manifest` 对具备 4/8/16 并发算子的通用 LLM 自动生成 `multi-4` / `multi-8` / `multi-16` Profile；运行时 `job.public()` 暴露活跃 `parallel` 并发槽位数
- **多路并发流式聚合中继 (`POST /api/v1/concurrent-stream`)**：单条 SSE 连接内并发扇出 1–32 路请求突破浏览器 HTTP/1.1 6 连接限制，内置严格 SSRF 白名单（仅允许本机/本板 IP 且路径为 `/chat/completions` 或 `/completions`）、CORS 预检支持、`httpx.AsyncClient` + 零依赖 stdlib `http.client`（含 `TCP_NODELAY` 与零等待队列突发合并写优化）双通道以及客户端断连立即取消上游任务
- **Web UI 多用户并发升级**：模型卡片展示并发能力与运行中 `NP=N` 标识；启动弹窗升级 `[1] [4] [8] [16]` 快捷并发档位（自动联动 `-kvu`、`ctxcp`、`cache_ram` 与 Qwen4 48G CMM `ple_cmm=off` 提示）及「统一 KV 缓存 (`-kvu`)」复选框；运行中卡片与 API/验证页新增「多用户并发测速」一键跳转 LiteWebUI 并发测速模式

## 0.8.7 — 2026-12-22

DFlash2-only speculative decoding policy for DFlash2-capable models (such as Qwen4) and automatic migration of stale legacy MTP user overrides.

- **DFlash2 模型停用旧版 MTP**：`scanner` 检测到模型包具备完整 DFlash2 内核（`dflash_supported=true`）时，自动将 `mtp_supported` 置为 `false`（即便包内仍保留旧版 `mtp_*` kernel），仅保留 `DFlash2 (draft-dflash)` 与 `关闭 (none)`；无 DFlash2 的模型（如 Qwen3.8-27B）保持原有 MTP 行为不变
- **旧版 Profile 覆盖自动迁移与显式拦截**：对板上已有旧版用户覆盖（`"mtp": true` 且无 `spec_type`），在命令预览、启动与保存其他字段时自动迁移至 `draft-dflash`（`spec_draft_n_max=7`）避免直接报错；显式下发 `spec_type="draft-mtp"` 或 `mtp=true` 时返回 400 并提示改用 DFlash2
- **Web UI 下拉精简**：支持 DFlash2 的模型在启动弹窗的「投机解码」下拉框中隐藏旧版 MTP 选项，仅展示 `关闭 (none)` 与 `DFlash2 (draft-dflash)`
- 新增 DFlash2-only 策略、旧版覆盖自动迁移与回归测试

## 0.8.6 — 2026-12-17

Configurable Qwen4 PLE-in-CMM (`GGML_AXERA_Q4E_PLE_CMM`) support across scanner, manifest, API, launch preview, and Web UI.

- **PLE_CMM 能力识别**：`scanner` 新增 `ple_cmm_supported` 检测（识别含 `kernels/qwen4exp.json` 或 `kernels/ple.axmodel` 的模型包）
- **Profile 与 API 支持**：`manifest`、`/start`、`/preview` 与 Profile 保存新增 `ple_cmm`（`default` / `auto` / `on` / `off`），按需注入 `GGML_AXERA_Q4E_PLE_CMM`（`auto` / `1` / `0`）；同时在 `env` 白名单纳入 `GGML_AXERA_Q4E_PLE_CMM` 与 `GGML_AXERA_Q4E_PLE_CMM_HEADROOM_MIB`
- **Web UI 启动选项**：启动弹窗新增「PLE 常驻 CMM」下拉选择（默认不传 / `auto` / 强制常驻 `1` / 关闭走 SSD 页缓存 `0`），非 PLE 模型自动置灰提示，且在“预览命令”中完整展示导出的环境变量
- 新增 PLE_CMM 识别、环境变量注入、Profile 持久化与 UI 回归测试

## 0.8.5 — 2026-12-17

Native DFlash2 speculative decoding (`--spec-type draft-dflash`) and Qwen4 reasoning effort (`off` / `low` / `high` / `xhigh`) support across scanner, API, profiles, and Web UI.

- **DFlash2 内核自动识别**：`scanner` 新增 `dflash_supported` 检测（校验 `kernels/dflash2-banks.json` 及其引用的 `.axmodel` 内核文件，或 `kernels/manifest.json` 中的 `dflash` 条目），在模型列表、详情接口与启动前校验中暴露，缺少 DFlash2 内核时拒绝启动并返回清晰提示
- **通用投机解码配置 (`spec_type`)**：`manifest`、`/start`、`/preview` 与 Profile 保存新增 `spec_type`（`none` / `draft-mtp` / `draft-dflash`），与既有 `mtp` 布尔字段保持完全向后兼容；选择 `draft-dflash` 时默认下发 `--spec-type draft-dflash --spec-draft-n-max 7`；`infer_manifest` 支持从 `run.sh` + `dflash2-banks.json` 自动识别 DFlash2 默认配置，并在 `env` 白名单中支持 `GGML_AXERA_DFLASH_ADAPTIVE`
- **Qwen4 思考强度档位兼容**：`reasoning_effort` 校验、API 参数与 Web UI 下拉框扩展支持 `off` / `low` / `medium` / `high` / `xhigh`（同时兼容 Qwen4 原生四档与 Qwen3.8）
- **Web UI 投机解码选择器与状态展示**：启动弹窗将 MTP 下拉升级为「投机解码 (`--spec-type`)」，独立检测并启用/禁用 MTP 与 DFlash2 选项，切换模式时自动联动 Draft N 默认值（MTP `3` / DFlash2 `7`）与采样选项；概览、模型卡片与任务记录同步展示 `DFlash2` / `MTP` 状态标识
- 新增 DFlash2 检测、启动校验、命令预览、Profile 持久化、Qwen4 `reasoning_effort` 与 UI 回归测试

## 0.8.4 — 2026-12-14

Explicit `llama-server` launch switches, unsettable profile fields, and multimodal / greedy defaults.

- **`llama-server` 显式开关与反选支持**：启动接口、Profile 校验与 Web UI 新增 `--cache-prompt` / `--no-cache-prompt`、`--cache-ram`（支持 `-1` 不限 / `0` 关闭 / 自定义 MiB）、`-ctxcp`、`--cache-reuse`、`--image-max-tokens`、`--jinja` / `--no-jinja`、`--reasoning-preserve` / `--no-reasoning-preserve`、`--spec-draft-n-max`、`--spec-draft-sampling`、`-np`、`-t`、`--threads-http`、自定义采样开关以及带安全校验的 `extra_args`（禁止覆盖 `-m`/`--model`/`--host`/`--port`）；支持 `unset_fields` 显式取消指定参数以跟随 `llama-server` 内置默认
- **多模态与贪心快路径默认值**：`infer_manifest` 对多模态模型自动从 `run.sh` 提取 `--image-max-tokens`（缺省为 `768`），通用 LLM 默认设置 `sampling.temperature = 0.0` 以启用 `greedy fast path` / `fused lm_head` 采样加速
- 新增 5 项回归测试（共 116 个 pytest 用例）

## 0.8.3 — 2026-12-12

Security hardening, lifecycle locking, embedded memory bounds, and ops script fixes.

- **安全与权限加固**：校验内网仓库 `model_id` / `revision` 与文件相对路径防止路径穿越；为 `/api/v1/downloads/{job_id}/pause|resume|cancel` 补齐 `require_control` 守卫；禁止覆盖正在运行的模型目录
- **生命周期与稳定性**：新增 `lifecycle_lock` 串行化启停/切换/重启及端口分配，同步置 `stopping` 状态；修复 `process_backend="none"` 存在持久化任务时启动崩溃；修复单个畸形 `model.json` 导致扫描接口 500；运行时巡检支持自定义 `health_path`；阻塞路由改为线程池执行；修改 `model_root` 同步刷新 `DownloadEngine`
- **嵌入式内存与资源防泄漏**：为 `JobStore`、`DownloadEngine`、`RegistryClient` 缓存与 `audit.jsonl` 增加容量上限及自动裁剪；修复 `FakeSubprocessManager` 日志 FD 泄漏
- **下载器、前端与运维脚本修复**：修复下载 `cancel()` 清理暂停任务、`existing == item.size` 避免 416、并发与限速生效；修复前端仓库页最新下载任务被旧任务覆盖、启动弹窗 Profile 操作及 `image_gen` 强制启动；修复 `install.sh` `--with-litewebui` 参数拼写与 `ReadWritePaths`、`package.sh` 排除未跟踪目录、`rotate_logs.py` 先压缩后截断、`rollback.sh` 短名与预校验
- 新增 11 项回归测试（共 111 个 pytest 用例）

## 0.8.2 — 2026-12-07

Remove Manager bearer-token authentication.

- **移除令牌鉴权**：Web UI 和 API 不再需要 Bearer token，打开页面即可访问，
  降低板端演示和同事试用的心智负担
- 安装脚本不再生成随机 token；已有配置中的 `auth_token` 会被忽略（兼容旧配置）
- 移除 UI 上的「访问令牌」输入框和「连接」按钮
- 更新文档、回归脚本和测试；回归脚本改为验证 API 无需鉴权即可访问

## 0.8.1 — 2026-12-06

Auto-detect H3 image/video packages without `model.json`.

- **H3 Image / Video 自动识别**：扫描到 `axdiffusion.json` + `bin/axdiffusion-server`
  时，自动推断 `axdiffusion-server` 启动模板（`--model . --port {port} --out-dir
  output --lora-dir loras`、`/health`、`openai-images` / `openai-videos`、默认端口
  18500 / 18501 / 18502、CMM 估算 34–40GB），不再要求 `model.json` 或手工登记
- 修复在其他板子安装后 H3 Image 被误判为 llama-server 模型，报
  `artifact binary does not exist or is not a file: bin/llama-server`、
  `artifacts.model is required` 的问题
- H3 包没有 `model.json` 时仍显示为 draft，但校验通过即可直接启动，无需手动
  「确认 manifest」
- 新增 3 个测试（共 101 个）

## 0.8.0 — 2026-12-05

Live status strip feed for LiteWebUI.

- **资源快照**：新增 `GET /api/v1/resources/public`，只读、带 CORS 头的
  aggregator 格式快照，供 LiteWebUI 的 chat 状态条读取 CPU / NPU / CMM / OS /
  SoC 温度 / DDR 带宽
- **验证页集成**：`liteWebUiUrl()` 自动带上 `metrics`、`modelName`、`mtp`，
  内嵌 LiteWebUI 开箱即用，无需手动配置 Device Metrics
- 配合 LiteWebUI 1.2.0 的常驻状态条使用（支持会话峰值保留和折叠）

## 0.7.0 — 2026-12-03

Reasoning mode, reasoning effort and an MTP selector.

- **思考模式**：启动对话框与 Profile 支持 `reasoning`（off/on/auto），默认 off；
  未显式配置时自动追加 `--reasoning off`，与产品默认保持一致
- **思考强度**：新增 `reasoning_effort`（default/low/medium/xhigh）。Qwen3.8-27B
  的 chat template 支持 low/medium/xhigh，其他值会被模板拒绝
- **MTP 下拉框**：启动对话框的 MTP 由 checkbox 改为「开启 / 关闭」下拉框，
  kernels 不含 MTP 算子时禁用并提示
- 修复 `reasoning` 校验：此前接受 low/medium/high，但 llama-server 的
  `--reasoning` 只接受 off/on/auto，写 low 会导致模型启动失败；保存 Profile
  也不再强制把思考模式刷成 off

## 0.6.1 — 2026-12-02

Installer support for LiteWebUI.

- `install.sh --with-litewebui` downloads the latest LiteWebUI release from
  GitHub and serves it on :18100 via `litewebui.service`
- `--with-litewubui=<version>` pins a version; `--litewebui-tarball <path>`
  installs an offline bundle for boards without GitHub access
- `--litewebui-dir` / `--litewebui-port` override the install path and port
- README / USER_GUIDE document the new options


## 0.6.0 — 2026-12-02

A256S branding and LiteWebUI build visibility.

- **A256S 产品名**：概览页眉、设备标题和「设备标识」卡片改用 A256S；
  `chip_type` 原始值仍保留在 `/api/v1/resources`，不影响依赖它的工具
- **LiteWebUI 版本检测**：新增 `GET /api/v1/litewebui`，探测 :18100 的构建并
  报告是否具备「上下文自动探测」和「Copy 兼容 HTTP」；验证页直接显示结果，
  版本偏旧时明确提示缺少哪一项
- README / USER_GUIDE / skills 中的产品描述同步为 A256S，截图重新拍摄

## 0.5.0 — 2026-12-01

Internal model registry, LiteWebUI context sync and MTP visibility.

- **内网模型仓库**：新增「仓库」Tab，可浏览内网 ModelZoo、按 revision 判断更新、
  按 sha256 增量下载、HTTP Range 断点续传、校验后原子安装（协议见 `docs/REGISTRY.md`）
- 新增 `registry.py` / `downloader.py`，以及 `/api/v1/registry/*`、`/api/v1/downloads/*` 接口
- **LiteWebUI 上下文同步**：Manager 从 llama-server `/props` 读取真实 `n_ctx`，
  通过 `?ctx=` 传给 LiteWebUI；修复演示页按 8K 计算、在 4K/8K 处误报上下文已满的问题
- **MTP 状态可见**：模型卡片、API 面板、LiteWebUI 面板显示 MTP 是否开启与启动 profile
- **MTP kernel 校验**：从 `kernels/manifest.json` 推导 `mtp_supported`；没有 MTP 算子的包
  会禁用开关并在 API 层拒绝。此前这类包开 MTP 会让 llama-server 在加载时直接崩溃
- 模型图标修正：仅名称含 OCR 的包显示 OCR，视觉语言模型显示 LLM
- 模型列表与详情新增 `mtp_supported`，运行时 job 新增 `profile` / `mtp` / `context`

## 0.4.0 — 2026-11-26

Chinese tabbed Web UI and DDR/resource monitoring release.

- Chinese Web Admin UI with Overview / Models / Verify / Jobs / Settings tabs
- CPU / NPU utilization, OS / CMM memory, DDR bandwidth and SoC temperature rings
- Model status filter (all / started / stopped / ready / invalid)
- Runtime tabs for multiple running models; Images API and web UI link for image_gen
- Terminal-style job log, copyable shell command preview, styled confirm dialogs
- Stopping state with duplicate-start guard
- 10-second model scan cache with forced rescan from Refresh
- `--no-token` installer option for trusted networks
- `--no-tempmon` option and bundled tempmon 2.3.0 (auto-installed when absent)
- Offline aarch64 wheelhouse for CPython 3.10–3.13; no PyPI access needed
- Automatic GitHub Release workflow on `v*` tags
- axdiffusion image-generation runtime support

## 0.3.1 — 2026-11-19

Web Admin UI demo integration.

- Embed an optional Lite WebUI runtime smoke test
- Generate Lite WebUI launch links with endpoint and model preselection
- Add a public Web Admin UI screenshot to the README
- Document the optional Lite WebUI deployment boundary

## 0.3.0 — 2026-11-19

Third-party integration and resource-monitoring release.

- `GET /api/v1/resources` with current board state and process-local maxima
- CPU percent computed from `/proc/stat` deltas
- `POST /api/v1/resources/max/reset`
- dashboard now includes a compatibility `resource_monitor` payload
- model manifests can declare client defaults: system prompt, max output tokens,
  KV cache/attention quantization, and speculative decoding metadata
- profiles can enable llama-server `--metrics`
- public third-party integration guide: `docs/skills.md`

## 0.2.1 — 2026-11-17

Stable OCR / ASR / TTS package presets.

- MiniCPM-OCR recommended 4K server profile
- Qwen3-ASR minimal 4K server profile
- VoxCPM2 8K server profile with acoustic model, threads, HTTP threads, and malloc environment
- Qwen3-TTS packages marked as one-shot tasks instead of long-running services
- 4K / 8K context choices in the launch dialog
- optional launch fields remain unset instead of being replaced by generic LLM defaults

## 0.2.0 — 2026-11-17

First installable single-board release candidate.

- Model discovery and manifest validation
- systemd-run model lifecycle management
- start / stop / restart / switch
- concurrent model runtimes with a port pool
- profile save / duplicate / reset / diff / preview
- runtime reconciliation and orphan adopt/stop
- job logs, filtering, download, and audit
- Web Admin UI and tempmon-backed device status
- install / upgrade / rollback / uninstall tooling
- release tarball and API/UI regression script
- systemd hardening and log rotation compatible with images without logrotate
