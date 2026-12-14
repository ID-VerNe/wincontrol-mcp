# wincontrol_mcp

Windows 鼠标键盘控制 MCP（Model Context Protocol）服务，内置本地 **Dexter-1 0.8B VLA** 模型做视觉点击：agent 只下"点哪里"的自然语言指令，不需要自己从截图里估坐标。

- **默认点击路径**：`dexter_act(instruction)` → 本地 Dexter 看截图、定位、执行左/右键点击或滚轮；**视觉目标不要让 agent 自己算坐标**
- **13 个精简工具**：变化检测、UIA、窗口、鼠标、键盘、剪贴板、等待、断言、后台输入都按动作合并，避免几十个碎片工具占上下文
- **后台操作**：`background(action="click|menu|scroll|key")` 不抢前台、不动物理光标；`key` 把 Enter/Tab/文本投递到该线程持焦点的控件，补上"改完名字怎么提交"这一步（覆盖有限，见文档）
- **后台 UIA 模式**：`ui(action="invoke|expand|collapse|select|set_value")` 走 Invoke / ExpandCollapse / SelectionItem / Value 模式，不聚焦、不动光标，用户正在用机时也能驱动后台窗口；`ui(action="click")` 前台被锁时自动降级到这些模式
- **Chromium tab**：`window(action="tabs")` 列出 Chrome/Edge 标签页，`window(action="activate_tab")` 按 index 或标题切换
- **两种入口**：stdio MCP server，或同能力的 CLI（适合不能注册本地 MCP 的宿主）

仅支持 Windows 10/11 + Python ≥ 3.10。运行时依赖 `mcp`、`Pillow` 和 `uiautomation`。

## 快速开始

```powershell
pip install "mcp>=2.2.0" pillow
# 或使用 uv（按 uv.lock 复现依赖）
uv sync

# 命令行（无需注册 MCP）
python -m wincontrol_mcp info
python -m wincontrol_mcp windows
python -m wincontrol_mcp shot --window "Notepad" --out shot.png
python -m wincontrol_mcp dexter "Click the File menu." --window "Notepad++"

# stdio MCP
python -m wincontrol_mcp.server

# 自检（注入到临时探针窗口，不碰用户窗口）
python -m wincontrol_mcp.selftest
```

未安装包时，用仓库根的两个兼容入口（会自动把 `src/` 加入 `sys.path`）：

```powershell
python wincontrol_cli.py info
python server.py
```

注册到 OpenCode：

```sh
opencode mcp add wincontrol --global -- <python> -m wincontrol_mcp.server
```

`server.py` / `wincontrol_cli.py` / `dexter_driver.py` 三个根文件保留为兼容 shim，旧配置不改也能用。

## 仓库结构

```
wincontrol_mcp/
├── src/wincontrol_mcp/
│   ├── server.py            # 13 个 MCP 工具：参数校验、审计、dexter_act 编排
│   ├── cli.py               # 同能力的命令行前端
│   ├── selftest.py          # stdio 冒烟 + 真实注入自检
│   ├── probe.py             # 自检用临时 Win32 窗口（记录文本/按键/点击）
│   ├── config.py            # 路径与运行时数据目录
│   ├── audit.py             # actions.log JSON-lines 审计
│   ├── wait.py              # 通用轮询（窗口出现/关闭/标题变化）
│   ├── vision.py            # 截图指纹、逐像素 diff
│   ├── win32/
│   │   ├── structures.py    # ctypes 结构体、常量、函数原型
│   │   ├── dpi.py           # DPI awareness、虚拟桌面
│   │   ├── window.py        # 窗口枚举、查找、前台、z-order
│   │   ├── clipboard.py     # CF_UNICODETEXT 剪贴板读写、占用重试
│   │   ├── input.py         # SendInput / mouse_event / Unicode 输入
│   │   ├── capture.py       # PrintWindow 离屏渲染、PNG/JPEG 编码
│   │   ├── background.py    # post 消息：background 的 click/menu/scroll/key
│   │   ├── chrome.py        # Chromium tab 枚举/切换（UIA + 顶层窗口回退）
│   │   └── process.py       # 提权/完整性查询、进程映像路径
│   └── dexter/
│       ├── service.py       # 按需启动、pid 接管、空闲停服
│       └── driver.py        # 闭环驱动（在 dexter venv 里独立运行）
├── docs/
│   ├── architecture.md      # 分层、数据流、线程与错误模型
│   ├── tools.md             # 13 个工具的参数与边界
│   └── dexter.md            # Dexter-1 接入、协议、调参、排障
├── pyproject.toml
├── server.py                # 兼容 shim
├── wincontrol_cli.py        # 兼容 shim
└── dexter_driver.py         # 兼容 shim
```

运行时产物统一在 `var/`（可用 `WINCONTROL_DATA_DIR` 覆盖）：`actions.log`、`server_stderr.log`、`dexter_server.log`、`dexter_server.pid`、`dexter_runs/`、`evidence/`、`selftest.png`。

## 工具一览

| 工具 | 用途 |
|---|---|
| `dexter_act` | **默认点击入口**：本地 0.8B 模型看图定位并点击/滚动 |
| `screenshot` | 截桌面/区域/窗口；`source="window"` 用 PrintWindow 后台截窗，支持降采样、JPEG、`fingerprint` |
| `image_diff` | 两张图逐像素比较，返回 changed_ratio、变化并集 bbox |
| `window` | `action="list|focus|rect|state|close|to_monitor|tabs|activate_tab"`：枚举、前台、摆放、最小化/最大化、关闭、跨屏移动；`tabs`/`activate_tab` 仅 Chromium |
| `wait` | `action="open|closed|title"`：等窗口出现、关闭或标题变化，替代固定 sleep |
| `expect` | `kind="window|element|region|process"`：只读断言；`timeout` 轮询完整谓词（`element` 每轮重新解析窗口，对话框未弹出也会等）；探针失败给 `decidable=false` 而非猜"不存在"；失败返回 `ok=false` + `var/evidence/` 同时间戳截图/UIA 快照 |
| `ui` | `action="tree|find|click|invoke|expand|collapse|select|set_value"`：UIA 查树、按可访问名定位；`click` 能前台就物理点击、前台被锁则降级模式操作；其余 action 纯 UIA 模式，后台窗口可用 |
| `mouse` | `action="click|move|down|up|scroll|drag"`：鼠标全操作；click 支持 modifiers/count/interval |
| `keys` | `action="press|send|hold|release|repeat"`：组合键、键序列、按住/释放、重复 |
| `type_text` | Unicode 文本输入（CJK/emoji 安全），`enter=True` 可回车 |
| `clipboard` | `action="get|set"`：读写剪贴板 Unicode 文本 |
| `background` | `action="click|menu|scroll|key"`：向窗口消息队列注入，不抢前台、不动物理光标；`key` 投递到持焦点的控件（`text:...`、单字符、键名） |
| `system_info` | 虚拟桌面、monitors/DPI、提权/完整性级别、光标；`action="relaunch_elevated"` 走 UAC 重启 |

参数、返回值和实测边界见 [docs/tools.md](docs/tools.md)。

### 坐标系与窗口句柄

- 所有坐标、`rect`、`capture` 都是**物理像素**（进程是 per-monitor v2 aware）。`window(action="list")` 的 `rect_logical` 是同一矩形在 96-DPI 逻辑空间的值，供 DPI-unaware 工具对照，不要拿它去点。
- `window(action="list")` 按 z 序返回 `hwnd / state / rect / siblings`。Chrome 每个 tab 一个顶层窗口，同 `(pid, rect, class)` 只保留最前一条，其余放进 `siblings`。
- `window(action="tabs", hwnd=...)` 仅接受 Chrome/Edge 等 Chromium 窗口，返回 `index/title/active/hwnd`；`window(action="activate_tab", hwnd=..., index=N)` 或 `tab_title="页面标题"` 切换。`title` 选浏览器窗口，`tab_title` 选标签页，别混用。
- `window` / `ui` / `keys` / `type_text` / `wait` / `background` 都接受 `hwnd=` 或 `title=`（二选一）；`hwnd` 不随标签页标题变化，长链路优先用它，用 `hwnd` 时 `title` 传空串。
- `dexter_act` 的 1280×800 捕获框默认 `anchor="auto"`：窗口大于捕获框时居中，否则贴左上角。窗口在 1440p 上最大化时，贴左上角的框只到 y=800，目标在更下方就会全程 `impossible`。
- `dexter_act` 连续 N 步（默认 8）`impossible`/`none` 会立即中止并返回 `aborted="target_outside_capture"`、`capture`、`window_rect`、`window_scale`，不再烧满 `max_seconds`，也不会在失败阶段扫动物理光标；失败/超时默认把光标放回调用起点（`restore_cursor=True`）。
- `keys` / `type_text` 也接受 `window=` 或 `hwnd=`，返回 `target_hwnd` 与注入前后的 `foreground_hwnd/title`；`focus=True`（默认）切前台失败会直接报错，不盲发。Chrome 地址栏用 **F6**，`ctrl+l` 可能被页面脚本截走。
- `ui(action="tree|find|click")` 走 Windows UIA，`bbox`/`center` 都是物理像素。Chromium 页面内容需 Chrome 以 `--force-renderer-accessibility` 启动；否则只暴露浏览器框架和 Document 名称。
- 只有**可访问名 + UIA 模式**的目标适合后台操作：`ui(action="find")` 会列出每个控件的 `patterns`，`invoke/expand/collapse/select/set_value` 按模式驱动，不抢前台。纯视觉目标（截图里找到的东西）只能用 `dexter_act`，它必须有前台窗口。
- `clipboard(action="get|set")` 只处理 CF_UNICODETEXT（中文/emoji 安全），审计只记字符数。`wait(action="open|closed|title")` 用轮询替代固定 `sleep`；`wait(action="title", foreground=True)` 适合捕获 Chrome tab 切换。
- `screenshot(source="window")` 用 PrintWindow，被遮挡也能截、不抢前台；`screenshot(fingerprint=True)` 返回的 sha256 是**返回图**（降采样后）的 RGB 哈希。`image_diff` 接受绝对路径、`data:` URL 或原始 base64，要求两图尺寸一致。
- `keys(action="send")` 把 `ctrl+a`、`enter`、`f6` 当按键，把 `hello`、URL 当文本；要输入带 `+` 的字面文本用 `text:a+b`。`keys(action="hold|release")` 可跨调用按住修饰键，服务端不会自动释放。

## Dexter-1 接入

`dexter_act` 需要本机跑一个 Dexter-1 服务：

1. `git clone https://github.com/Steelman-Labs/dexter`，按 `dexter/server` 的说明建 venv
2. 权重 `SteelmanLabs/Dexter-1-0.8B`（约 1.6GB，显存 2.5–2.75GB；RTX 4060 8GB 可跑）
3. 默认按 `../dexter/server` 查找服务目录；可用 `WINCONTROL_DEXTER_SERVER_DIR` 覆盖
4. 首次调用自动拉起服务（35–55s），**连续 10 分钟没有调用自动停服、释放显存**

配置项、协议流程、性能数据和排障见 [docs/dexter.md](docs/dexter.md)。

## 环境变量

| 变量 | 含义 | 默认 |
|---|---|---|
| `WINCONTROL_DATA_DIR` | 运行时产物目录 | 仓库 `var/` |
| `WINCONTROL_DEXTER_SERVER_DIR` | dexter/server 目录 | `../dexter/server` |
| `WINCONTROL_DEXTER_DRIVER` | 驱动脚本 | 包内 `dexter/driver.py` |
| `WINCONTROL_DEXTER_PYTHON` | dexter venv 解释器 | `<server>/.venv/Scripts/python.exe` |
| `WINCONTROL_DEXTER_HOST` / `_PORT` | 服务地址 | `127.0.0.1` / `8765` |
| `WINCONTROL_AUDIT_TEXT` | `full` 时审计日志记录 `type_text` 原文 | 脱敏（len + 首尾字符） |
| `WINCONTROL_AUDIT_MAX_MB` | `actions.log` 轮转阈值，保留 3 份备份 | `5` |
| `WINCONTROL_DRY_RUN` | `1/true/yes/on` 时所有变更动作只审计、不执行 | 关闭 |
| `WINCONTROL_DEXTER_DEVICE` | 推理设备 | `cuda:0` |
| `WINCONTROL_DEXTER_AUTOSTART` | 未监听时自动拉起（`0` 关闭） | `1` |
| `WINCONTROL_DEXTER_IDLE_STOP` | 空闲多少秒停服（`0` 不停） | `600` |

`WINCONTROL_DRY_RUN=1` 是全局演练开关：`mouse`、`keys`、`type_text`、`clipboard set`、`background`、`ui click`、`window focus/rect/state/close/to_monitor/activate_tab`、`dexter_act` 都只做参数与目标校验，返回 `{"dry_run": true, ...}`，并在 `actions.log` 写入带 `dry_run: true` 的记录；不会移动鼠标、注入按键、改剪贴板或切换窗口。`screenshot`、`ui tree/find`、`window list/tabs` 等只读动作照常执行。`system_info().dry_run` 可确认当前状态。

## 测试

```powershell
python -m pytest -q tests                 # 单元/路由测试
python -m wincontrol_mcp.selftest        # stdio + 真实注入/焦点落点 + 错误路径
python -m wincontrol_mcp info            # 屏幕/DPI/提权/完整性
python -m wincontrol_mcp info --relaunch # 走 UAC 重启为管理员（独立进程）
python wincontrol_cli.py dexter "Click the CLICK ME button." --window "<title>"
```

## 边界

1. **UIPI / 完整性级别**：普通权限进程（默认 `medium`）无法向管理员/高完整性窗口注入输入。`system_info()` 返回 `elevated` 与 `integrity`；目标进程级别更高时，`type_text`、`keys`、`ui click`、`background`、`dexter_act` 会在聚焦/注入前直接报错，不再静默失败。需要控制管理员窗口时，用 `system_info(action="relaunch_elevated")`（或 `python -m wincontrol_mcp info --relaunch`）走 UAC；新进程是独立控制台，**不会接管当前 MCP stdio**，要让 MCP 宿主以管理员身份重启。`WINCONTROL_DRY_RUN=1` 下只返回命令、不弹 UAC。
2. **完全控制权**：等于把鼠标键盘交给 agent。所有变更动作写 `actions.log`，便于复查。
3. **Dexter-1 只会鼠标**：不会键盘、不会规划、不会判断任务完成；规划与校验仍归 agent。
4. **后台消息覆盖有限**：原生菜单用 `background(action="menu")`（WM_COMMAND）可靠，键盘提交用 `background(action="key")` 对常规 Win32 控件有效；但字符依赖目标的 `TranslateMessage`、焦点控件只在同一顶层窗口内才采用，取不到会退回窗口本身（结果带 `warning`），自绘控件、Chromium/Electron 基本无效，且 `key` 不支持修饰键组合。

## License

MIT
