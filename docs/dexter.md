# Dexter-1 接入

`dexter_act` 之外的工具都不需要 Dexter。这份文档覆盖 `dexter_act` 的接入、协议、生命周期和实测数据。

## 组件

| 组件 | 位置 | 运行环境 |
|---|---|---|
| Dexter 服务 | `../dexter/server`（可覆盖） | dexter/server 的 venv，`cuda:0` |
| 闭环驱动 | `src/wincontrol_mcp/dexter/driver.py` | 同上（需要 websockets / vla_protocol / Pillow） |
| 生命周期管理 | `src/wincontrol_mcp/dexter/service.py` | MCP 进程（mcp + Pillow） |

## 接入步骤

1. **代码**：`git clone https://github.com/Steelman-Labs/dexter`
2. **权重**：`SteelmanLabs/Dexter-1-0.8B`（约 1.6GB）
   - `hf download SteelmanLabs/Dexter-1-0.8B`，或让服务首次运行时自动拉取
   - 显存占用 2.5–2.75GB；RTX 4060 8GB 实测可跑
3. **服务端依赖**：按 `dexter/server` 的说明建 venv（本机组合：uv + torch 2.7.1+cu128 / transformers 5.3.0 / lerobot 0.5.1 / Python 3.13）
4. **路径**：默认找 `../dexter/server`；不在默认位置时设 `WINCONTROL_DEXTER_SERVER_DIR`
5. **验证**：`python -m wincontrol_mcp dexter "Click the CLICK ME button." --window "<标题>"`

## 服务地址与协议

- 地址：`ws://127.0.0.1:8765/ws`
- 启动命令（自动拉起时等价）：

```powershell
dexter-server serve --host 127.0.0.1 --port 8765 --device cuda:0
```

driver 的握手顺序：

1. `ConfigMessage` → `ServerConfigMessage`（拿 `request_stride`）
2. `ViewMessage(display, wanted)` → `ViewSetMessage`，服务可能拒绝
3. `WarmupMessage(jpeg)` → `SignalMessage`（最多等 180s）
4. `SessionMessage(BEGIN)` → `InstructionMessage`
5. 按 20fps 发 `ObsMessage`（截图 + 光标归一化状态），收 `ActionsMessage`
6. 首个产生 click/scroll 的动作块执行后结束；发 `SessionMessage(END)`

输出：stdout 一行 `RESULT_JSON {...}`，退出码 0（有点击）/ 2（协议/连接错误）/ 3（没点）/ 4（参数错误）。

## 捕获区规则

Dexter 服务端只对 **1280×800**（served grid）的 capture 原样放行，与位置无关，所以：

- 捕获框固定 1280×800
- 窗口模式：先聚焦，从**窗口左上角**截，再整体滑回虚拟桌面内
- 区域模式：把 1280×800 框居中到 `x/y/width/height` 指定的区域
- 支持任意显示器，包括负坐标

窗口比捕获框大、目标在别处时，用区域模式把框移到目标附近。菜单/标签/工具栏都在窗口左上，窗口模式命中率最高。

## 生命周期

```
dexter_act
  ├─ 参数预检（窗口存在、区域成组、window 与区域互斥）
  ├─ ensure_server()
  │    ├─ 8765 已监听 → adopt（pid 文件校验映像路径）
  │    └─ 未监听 → 后台启动，最多等 90s（冷启动 35–55s）
  ├─ 截 1280×800 → 起 driver 子进程
  └─ 完成后 touch()
        └─ 空闲 10 分钟 → watchdog taskkill /T /F，删 pid 文件，释放显存
```

- 冷启动实测 35–55s（首次加载 CUDA 上下文）
- 空闲停服实测：加载 41s → 61.4s 后停服、端口关闭、显存回 9MiB → 再调用 35.4s 重新就绪
- `WINCONTROL_DEXTER_IDLE_STOP=5` 可把空闲窗口缩到 5s 做验证；`0` 关闭自动停服
- `WINCONTROL_DEXTER_AUTOSTART=0` 关闭自动拉起，要求外部先起服务

## 指令写法（实测）

- **引用屏幕上的字面文字**：`Click the 文件(F) menu item.` 命中
- 位置性描述（"leftmost menu item"）会偏到相邻项
- 句式统一用 `Click …`，不要写 `Left-click …`（上游 issue #6：显式"左键"会输出右键）
- 小字号中文自绘菜单（<30px）不可靠；优先大目标或含义明确的英文标签
- 单次推理 600–980ms（RTX 4060 Laptop，flash-linear-attention 无 Windows 轮子、回退 torch 实现）；一次手势端到端 2–7s

## 排障

| 现象 | 检查 |
|---|---|
| `Dexter-1 venv python not found` | `WINCONTROL_DEXTER_PYTHON` 是否指向 dexter/server 的 python |
| `did not start listening within 90s` | `var/dexter_server.log` 尾部；确认 CUDA/权重可用 |
| `driver exited without RESULT_JSON` | 用 dexter venv 直接跑 driver，看 stderr |
| 端口被占 | `netstat -ano \| findstr 8765`，停掉旧进程或改 `WINCONTROL_DEXTER_PORT` |
| 显存没释放 | 确认 pid 文件指向的进程；watchdog 只在 MCP 进程存活时运行 |
| 点击偏移 | 确认捕获区 1280×800、DPI awareness=2；窗口是否比捕获框大 |

日志与产物：

- `var/dexter_server.log`：服务 stdout/stderr
- `var/dexter_server.pid`：自动拉起服务的 PID
- `var/dexter_runs/run_*/`：每次调用的 before/after 截图

## 已知上游问题（Windows）

- `runner.py` 硬链接回退 bug（`SameFileError` 启动崩溃），本地打补丁绕过
- flash-linear-attention 无 Windows 轮子，回退 torch，推理偏慢（官方 4090 ~133ms/步）
- 显式"左键"句式会输出右键（issue #6）

## 实测记录

| 场景 | 结果 |
|---|---|
| 主屏 2560×1440，Tk 大按钮 | `dexter_act(window=...)` → capture `[0,0,1280,800]` → 点中，`CLICKED` |
| 副屏（x=2560 起）1280×800 弹窗 | capture `[3750,250,1280,800]` → 点 (4079,493)，命中 |
| 区域模式 | capture `[3445,74,1280,800]` → 点 (4079,494)，命中 |
| 负坐标截图 | 左屏 `(-2560,0,1280,800)` 正常 |
| 重构后主屏冒烟 | capture `[1225,640,1280,800]` → 点 (1601,984)，按钮回调触发 |
| Notepad++ 中文小字菜单 | 首测未命中（<30px 自绘菜单不可靠） |
