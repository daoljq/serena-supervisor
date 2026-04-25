# serena-supervisor

`serena-supervisor` 是一个本地 MCP Supervisor，用来把多个上游会话路由到按项目隔离的 Serena Worker。

它解决的核心问题是：当 Codex 或其他 MCP 客户端频繁开启新会话时，不再为每个会话单独启动一个 Serena 进程，而是按“项目”复用 Worker，并在需要时自动拉起新的 Worker。

## 适用场景

- 同一个项目有多个并行会话，希望共享同一个 Serena Worker
- 不同项目要彼此隔离，但不想每次都手动管理 Serena 进程
- 希望 Supervisor 统一管理 worker 生命周期、空闲回收、状态查看和关闭
- 希望通过一个固定的 MCP URL 暴露 Serena，而不是每次都走 `stdio`

## 主要能力

- 同项目多会话共享同一个 Serena Worker
- 不同项目自动拉起不同 Worker
- 路径归一化到项目根，降低同一项目被重复激活的概率
- 上游会话与下游 session 一一绑定，避免响应串线
- 会话空闲回收
- Worker 空闲回收
- Supervisor 关闭时清理它拉起的全部 Serena Worker
- 本地固定 Serena 源码和运行时，支持单独更新

## 工作方式

启动后，`serena-supervisor` 会在本地监听一个固定 HTTP 入口：

- MCP: `http://127.0.0.1:9120/mcp/`
- 健康检查: `http://127.0.0.1:9120/health`
- 状态接口: `http://127.0.0.1:9120/__supervisor/status`
- 关闭接口: `http://127.0.0.1:9120/__supervisor/shutdown`

启动流程大致如下：

1. 检查并准备本地数据目录
2. 检查并准备 Serena 源码目录 `vendor/serena`
3. 检查并准备 Serena 运行时目录 `.serena-runtime`
4. 启动一个临时 Serena Worker，读取工具目录
5. 启动 Supervisor HTTP 服务
6. 等待上游客户端通过 MCP 调用 `activate_project`
7. 根据目标项目复用或新建对应 Worker

## 目录结构

```text
serena-supervisor/
├─ serena_supervisor/        # 项目源码
├─ scripts/                  # Windows 启停脚本
├─ vendor/                   # 本地 Serena 源码目录（运行时下载）
├─ .serena-runtime/          # 本地 Serena 专用虚拟环境（运行时生成）
├─ logs/                     # Worker 日志（运行时生成）
├─ run/                      # 运行状态文件（运行时生成）
├─ pyproject.toml
└─ README.md
```

## 安装方式

### 方式 1：直接安装 wheel

先构建：

```powershell
python -m pip wheel --no-deps --wheel-dir dist .
```

再安装：

```powershell
python -m pip install .\dist\serena_supervisor-0.1.0-py3-none-any.whl
```

安装后会得到命令：

```powershell
serena-supervisor
```

### 方式 2：使用 uv 安装为独立工具

如果你希望既不污染全局 Python 环境，又能直接使用命令行启动，推荐：

```powershell
uv tool install .\dist\serena_supervisor-0.1.0-py3-none-any.whl
```

安装完成后可以直接运行：

```powershell
serena-supervisor start --worker-log-output console
```

## 常用命令

启动：

```powershell
serena-supervisor start --worker-log-output console
```

查看状态：

```powershell
serena-supervisor status
```

停止：

```powershell
serena-supervisor stop
```

初始化或修复 Serena runtime：

```powershell
serena-supervisor ensure-serena-runtime
```

更新 Serena runtime：

```powershell
serena-supervisor update-serena-runtime
```

查看本地 Serena runtime 状态：

```powershell
serena-supervisor runtime-status
```

## 常用启动参数

```powershell
serena-supervisor start `
  --host 127.0.0.1 `
  --port 9120 `
  --session-idle-timeout-sec 7200 `
  --worker-idle-timeout-sec 7200 `
  --worker-log-output console
```

主要参数：

- `--host`
- `--port`
- `--log-level`
- `--data-dir`
- `--session-idle-timeout-sec`
- `--worker-idle-timeout-sec`
- `--healthcheck-interval-sec`
- `--startup-timeout-sec`
- `--request-timeout-sec`
- `--max-workers`
- `--max-sessions-per-worker`
- `--worker-log-output {console,file}`

## 数据目录规则

默认行为分两种：

1. 源码模式  
   当你直接在仓库里运行时，默认数据目录就是项目根目录。

2. 安装模式  
   当你通过 wheel 或工具安装后，默认数据目录会切到用户数据目录：
   - Windows: `%LOCALAPPDATA%\serena-supervisor`
   - Linux/macOS: `XDG_DATA_HOME/serena-supervisor` 或 `~/.local/share/serena-supervisor`

也可以通过 `--data-dir` 显式指定：

```powershell
serena-supervisor start --data-dir C:\serena-supervisor-data --worker-log-output console
```

## Codex 接入方式

推荐把 Codex 中的 Serena MCP 改成 URL 模式：

```toml
[mcp_servers.serena]
url = "http://127.0.0.1:9120/mcp/"
```

这样 Codex 就会把请求发送给 `serena-supervisor`，由它再分发到实际 Serena Worker。

## 开发

本地开发时推荐使用项目虚拟环境：

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -e .
```

直接运行：

```powershell
python -m serena_supervisor start --worker-log-output console
```

Windows 脚本：

- `scripts/start-serena-supervisor.ps1`
- `scripts/status-serena-supervisor.ps1`
- `scripts/stop-serena-supervisor.ps1`
- `scripts/update-serena-runtime.ps1`

