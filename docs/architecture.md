# 架构

## 分层

```
┌─────────────────────────────┐
│ MCP 宿主 / 终端              │
└──────────┬──────────────────┘
           │ stdio (JSON-RPC)        或        shell
┌──────────▼──────────────────┐   ┌──────────────────┐
│ server.py                    │   │ cli.py            │
│ 13 个工具 · 参数校验 · 审计   │◄──│ argparse 转发     │
└──────────┬──────────────────┘   └──────────────────┘
           │
┌──────────▼──────────────────┐   ┌──────────────────┐
│ win32/                       │   │ dexter/service.py │
│ structures · dpi · window    │   │ 启停 · pid · 看门狗│
│ input · capture · background │   └────────┬─────────┘
└──────────┬──────────────────┘            │ subprocess
           │ ctypes                        ▼
┌──────────▼──────────────────┐   ┌──────────────────┐
│ Win32 API                    │   │ dexter/driver.py  │
│ user32 / kernel32 / gdi32    │   │ 闭环 websocket 客户端│
└─────────────────────────────┘   └──────────────────┘
```

## 模块职责

| 模块 | 职责 | 依赖约束 |
|---|---|---|
| `server.py` | 工具契约（名称/参数/文档字符串）、入参校验、审计、dexter_act 编排 | `mcp`、`Pillow` |
| `cli.py` | 与 MCP 同能力的命令行入口 | 复用 `server` |
| `win32/structures.py` | 结构体、常量、函数原型 | 仅 ctypes |
| `win32/dpi.py` | DPI awareness、虚拟桌面尺寸 | ctypes |
| `win32/window.py` | 枚举、查找、前台、z-order、矩形 | ctypes |
| `win32/input.py` | SendInput、Unicode、点击、滚轮、拖动基础 | ctypes |
| `win32/capture.py` | PrintWindow 离屏渲染、图片编码 | Pillow |
| `win32/background.py` | post 鼠标/菜单消息的纯实现 | ctypes |
| `win32/process.py` | 提权状态、token 完整性级别（UIPI）、进程映像路径 | ctypes |
| `dexter/service.py` | 服务就绪探测、冷启动、pid 接管、空闲停服 | `mcp`（ToolError） |
| `dexter/driver.py` | 单条指令的闭环：截屏→发帧→执行手势→结果 JSON | dexter venv（websockets/vla_protocol/Pillow） |
| `probe.py` | selftest 专用临时窗口：记录 WM_CHAR、Ctrl 组合键、左键点击 | 仅 ctypes |
| `selftest.py` | stdio 握手、只读冒烟、真实注入与焦点落点自检 | stdlib + `probe` |
| `config.py` | 包路径、仓库根、数据目录 | 仅 stdlib |
| `audit.py` | JSON-lines 审计，带进程内锁 | 仅 stdlib |

`win32/` 下的模块刻意不 import `mcp`、`websockets`，因为 `dexter/driver.py` 要在 **dexter/server 的 venv** 里运行，那个解释器没有装本项目的 MCP 依赖。

## 请求路径

### MCP 工具调用

1. 宿主通过 stdio 发 `tools/call`。
2. `@server.tool()` 包装的函数执行参数校验；异常经 `@safe` 转成 `ToolError`（保留消息、避免 SDK 打完整 traceback）。
3. 变更类工具写一条 `actions.log`：UTC 毫秒时间戳 + 工具名 + 参数/结果摘要。
4. 向目标窗口注入前，`win32/process.py` 读取目标与自身的 token 完整性级别（`TokenIntegrityLevel`）；目标更高时立即抛 `ToolError`，不聚焦、不恢复窗口、不注入（UIPI）。
5. `WINCONTROL_DRY_RUN=1` 时，变更类工具在参数/目标校验后、真正调用 Win32 前返回 `{dry_run: true, ...}`，并写带 `dry_run: true` 的审计；只读工具不受影响。
6. Win32 调用是同步的；`SendInput`/`mouse_event` 在调用线程执行。

### CLI

`python -m wincontrol_mcp <cmd>` 走 `cli.py`：解析参数后直接调用 `server` 模块里的同名函数，因此审计、Dexter 生命周期、错误文案与 MCP 路径完全一致。

### dexter_act

1. **参数预检**：区域参数成组、`window` 与区域互斥、窗口存在性——全部在冷启动之前完成。
2. `ensure_server()`：探测 8765；未监听则用 dexter venv 的 `dexter-server.exe serve` 后台拉起，最多等 90s。
3. 计算 1280×800 捕获框：窗口模式锚左上角，区域模式居中，统一滑回虚拟桌面内。
4. `subprocess.run(driver)`：cwd 为 dexter/server，stdout 里解析 `RESULT_JSON`。
5. 写审计，`touch()` 重置空闲计时。

## 线程模型

- **空闲看门狗**：`dexter/service.py` 里一个 daemon 线程，每 20s 检查一次；停服前在 `_dexter_start_lock` 内复检，避免与刚通过端口探测的调用竞态。
- **driver 接收线程**：`Receiver` 持续读 websocket 消息进队列，主循环按 20fps 发观测帧，避免帧 pacing 被网络读阻塞。
- **审计锁**：`audit.py` 的 `_lock` 只保护单次写入，I/O 失败静默忽略（审计不能影响主操作）。

## 错误处理

| 场景 | 行为 |
|---|---|
| 工具参数错误 | `ValueError` → `ToolError`，消息原样返回给 agent |
| Win32 调用失败 | `OSError`/`ToolError`，包含 lastError 或实际状态 |
| 窗口不存在 | 明确提示用 `window(action="list")` |
| Dexter 未配置 | 指出缺失路径与对应环境变量 |
| 服务启动失败 | 附带 `dexter_server.log` 路径 |
| driver 无 `RESULT_JSON` | 返回码 + stderr/stdout 尾部 400 字符 |

服务启动时把 fd 2 重定向到 `var/server_stderr.log`：mcp 2.2.0 在父进程不读 stderr 管道时，大 traceback 可能塞满管道并卡死事件循环。

## 坐标与 DPI

- 进程启动即调用 `SetProcessDpiAwareness(2)`（per-monitor v2），所有坐标都是物理像素。
- 虚拟桌面可能从负坐标开始（副屏在主屏左侧），所有区域计算都基于 `virtual_screen()`。
- `dexter_act` 的捕获框固定 1280×800（Dexter 服务的 served grid），位置任意。

## 兼容层

根目录的 `server.py`、`wincontrol_cli.py`、`dexter_driver.py` 是 shim：把 `src/` 插入 `sys.path` 后转发到包内实现。目的是不破坏已有 MCP 配置、脚本和文档链接；新用法一律推荐 `python -m wincontrol_mcp...`。

## 运行时数据

| 文件 | 内容 |
|---|---|
| `var/actions.log` | 所有变更操作的 JSON 行 |
| `var/server_stderr.log` | 服务器 stderr |
| `var/dexter_server.log` | Dexter 服务 stdout/stderr |
| `var/dexter_server.pid` | 自动拉起服务的 PID |
| `var/dexter_runs/run_*/` | 每次 dexter_act 的前后截图 |
| `var/selftest.png` | 自检截图 |

数据目录选择顺序：`WINCONTROL_DATA_DIR` → 仓库 `var/`（可写时）→ `%LOCALAPPDATA%\wincontrol-mcp`。
