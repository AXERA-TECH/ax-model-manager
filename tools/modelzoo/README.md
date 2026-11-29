# axzoo — 内网模型仓库工具

把一台内网服务器变成 AX8860 的模型仓库（ModelZoo）：
模型按 HF repo 名放在 `models/<id>/`，工具生成 `manifest.json`（每个文件的
sha256 / size / revision）和根目录的 `index.json`，再用自带 HTTP 服务对外提供，
板端用 HTTP Range 断点续传下载。

只依赖 Python 3.10+ 标准库，可直接 `scp` 到服务器运行。

## 目录结构

```text
<root>/
├── index.json                 # 全局索引
├── models/
│   └── Qwen3.5-0.8B-AX8860-llama.cpp/
│       ├── manifest.json      # 文件清单 + sha256 + revision
│       ├── model.json         # 板端 ax-model-manager 用的包描述（缺失时自动生成）
│       ├── *.gguf
│       ├── bin/
│       └── kernels/
└── .sync/
    └── logs/
```

## 用法

```bash
# 1) 加入一个模型（复制进来）
python3 axzoo.py add /mnt/tangqi/Qwen3.5-0.8B-AX8860-llama.cpp

# 2) 重新生成 manifest / index（内容变了就重跑）
python3 axzoo.py build

# 3) 查看
python3 axzoo.py list
python3 axzoo.py info

# 4) 校验
python3 axzoo.py verify

# 5) 对外服务（默认 0.0.0.0:8090）
python3 axzoo.py serve --host 0.0.0.0 --port 8090
```

`--root` 默认取 `$AXZOO_ROOT`，否则 `/data/qtang/modelzoo-ax8860`。

## revision 规则

本地模型用**内容寻址**：

```text
revision = sha256(每个文件的 "path\0sha256\n" 拼接)[:12]
```

任何文件变化 → revision 变化；内容不变 → 重建也得到同一个 revision。
板端只比 revision 就能判断"有没有更新"，比完再按 `sha256` 做增量下载。

## HTTP 接口

| 路径 | 说明 |
|---|---|
| `GET /index.json` | 模型列表（id / revision / size / updated_at / capabilities） |
| `GET /models/<id>/manifest.json` | 单个模型的文件清单 |
| `GET /models/<id>/<path>` | 文件本体，支持 `Range: bytes=` |
| `HEAD /models/<id>/<path>` | 探测大小 / ETag |

响应头带 `Accept-Ranges: bytes`、`Content-Length`、`ETag`、`Last-Modified`。

## 常驻运行

```bash
# systemd 示例
[Unit]
Description=AXERA internal model zoo
After=network.target

[Service]
ExecStart=/usr/bin/python3 /opt/axzoo/axzoo.py --root /data/qtang/modelzoo-ax8860 serve --port 8090
Restart=always
User=qtang

[Install]
WantedBy=multi-user.target
```

## 待补（Phase 1+）

- `sync`：从 HF / ModelScope 同步（走 `hf-mirror.com`），按 commit 增量
- `serve` 的 token 校验 / HTTPS
- Web 管理页（同步 / 日志 / 增删模型）
