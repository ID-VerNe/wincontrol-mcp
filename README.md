# wincontrol_mcp — Windows 鼠标键盘控制 MCP（Dexter-1 做手）

给 AI agent（如 OpenCode）提供本机鼠标键盘控制：截屏、点击、打字、快捷键、窗口管理。
两种工作模式：

- **模式 A（应急，坐标已知时）**：`screenshot` 只负责看和验证；`click` 仅用于
  已经由工具返回过的精确坐标。不要从截图里自己估坐标。
- **模式 B（默认点击路径）**：`dexter_act(instruction)` → 本地 0.8B VLA 模型
  看截图自己找目标并点击 → agent 只下指令、不算坐标。支持任意显示器（含负
  坐标）；键盘仍由 MCP 的 `type_text`/`press_key` 负责（Dexter 没有键盘能力）。

输入注入用 Win32 原语（`SendInput` / `mouse_event` / `SetCursorPos`），截屏用 PIL
`ImageGrab`（屏幕）/ `PrintWindow`（窗口离屏）。仅依赖 `mcp` 和 `Pillow`，仅 Windows。

## 安装

- Windows 10/11，Python ≥ 3.10（3.13 实测）
- `pip install "mcp>=2.2.0" pillow`
- 直接跑：`python server.py`（stdio MCP）；或注册进 OpenCode（见下节）
- 自检：`python selftest.py`（只调只读工具，不注入任何输入）

## 模块结构

- `server.py` — MCP 工具定义与 Win32 窗口/消息辅助
- `win32_common.py` — 两个入口共享的结构体、常量、DPI、窗口查找与输入注入
- `dexter_service.py` — Dexter 服务的按需启动、pid 接管、10 分钟空闲停服
- `dexter_driver.py` — Dexter 闭环驱动（在 dexter/server 的 venv 里运行）
- `capture.py` — PrintWindow 离屏渲染与 PNG/JPEG 编码
- `audit.py` — `actions.log` JSON-lines 审计
- `wincontrol_cli.py` — 无 MCP 宿主的命令行入口
- `selftest.py` — stdio 自检（只读工具）

## 命令行用法（给不能注册 MCP 的 agent）

MCP 只是 stdio 传输层，所有能力都能用 `wincontrol_cli.py` 直接调（同一个
`server.py`，同一套审计与 Dexter 生命周期）：

```bash
python wincontrol_cli.py info
python wincontrol_cli.py windows
python wincontrol_cli.py shot --window "Notepad" --out shot.png
python wincontrol_cli.py dexter "Click the File menu." --window "Notepad++"
python wincontrol_cli.py click 120 340 --double
python wincontrol_cli.py type "hello"
python wincontrol_cli.py key "ctrl+c"
python wincontrol_cli.py focus "Notepad" --maximize
```

`dexter` 子命令同样按需加载服务、10 分钟空闲自动停服；所有变更动作照常写
`actions.log`。适合豆包工作这类没有“添加本地 MCP server”入口的宿主。

## 工具（17 个）

| 工具 | 说明 |
|---|---|
| `screenshot` | 截屏返回图像。区域三选一：`window`（标题子串→该窗口矩形）、显式 x/y/width/height、整个虚拟桌面。`max_side` 降采样、`fmt="jpeg"`+`quality` 压缩载荷 |
| `window_image` | **后台截窗**：PrintWindow 离屏渲染指定窗口，被遮挡也能截、不抢前台。最小化窗口拒绝；个别硬件加速窗口截空时回退屏幕抓取 |
| `bg_click` | **后台点击**：post 鼠标消息进窗口队列，物理光标不动、窗口不聚焦。`menu=True` 走非客户区（实测原生菜单栏无效，见后台操作一节） |
| `bg_menu` | **后台执行菜单命令**：遍历窗口菜单拿项 ID → post `WM_COMMAND`，无弹窗无鼠标。`path` 用逗号分隔菜单文字，如 `"编辑,全选"` |
| `bg_scroll` | **后台滚轮**：post `WM_MOUSEWHEEL` 到窗口队列，默认滚窗口中心 |
| `dexter_act` | 把一句鼠标指令交给本地 Dexter-1 0.8B：截区域→模型定位→执行点击/滚动。见下节 |
| `click` | 点击已知的精确坐标（应急入口；视觉定位请用 `dexter_act`）。`button`: left/right/middle，`double`: 双击 |
| `move` | 移动光标到 (x, y) |
| `scroll` | 滚轮，`amount` 正上负下（格数） |
| `drag` | 左键按住 (x1,y1) 拖到 (x2,y2) 释放 |
| `type_text` | Unicode 输入文本（中文、emoji、生僻字；按 UTF-16 代理对发送），输入到当前焦点控件 |
| `press_key` | 按键/组合键：`enter`、`ctrl+c`、`alt+tab`、`win+r`、`esc`、`f5`… |
| `window_list` | 可见窗口：标题、pid、矩形、是否前台 |
| `focus_window` | 按标题子串切窗口到前台，可选 restore/maximize |
| `set_window_rect` | 把窗口移到 (x,y,width,height) 物理像素；先解除最大化再落位，回读真实矩形 |
| `cursor_pos` | 当前光标位置 |
| `system_info` | 屏幕布局、DPI awareness、是否提权、光标 |

## dexter_act 工作约定（实测得出，重要）

1. **捕获区固定 1280×800（served grid）**：Dexter 服务端 `fit_view` 只对
   served 尺寸原样放行，与位置无关。1280×800 和 1024×768 都能整除网格；
   本工具统一用 1280×800，所以捕获框可以落在**任意显示器**（含负坐标），
   不会再被服务端改尺寸/改偏移。
2. **窗口模式锚在左上角**：`window=` 会先聚焦窗口，再从窗口左上角截
   1280×800，并整体滑回虚拟桌面内。菜单/标签/工具栏都在左上，命中率高。
   窗口比捕获框大且目标在别处时，改用 `x/y/width/height` 指定目标附近区域
   （工具会把 1280×800 框居中到该区域再裁剪）。
3. **服务按需加载 / 空闲释放**：首次调用若 8765 没有监听，会用 dexter venv 的
   `dexter-server.exe serve` 后台启动（日志 `dexter_server.log`，PID 记在
   `dexter_server.pid`），最多等 90s。冷启动实测 ~55s（首次加载 CUDA 上下文）。
   **连续 10 分钟没有 `dexter_act` 调用会自动停止服务、释放约 2.7GB 显存**，
   下次调用再自动加载。环境变量 `WINCONTROL_DEXTER_IDLE_STOP=秒数` 调整
   （0 关闭），`WINCONTROL_DEXTER_AUTOSTART=0` 关闭自动启动。
4. **指令要引用屏幕上的字面文字**：`Click the 文件(F) menu item.` 命中；位置性描述
   （"leftmost menu item"）会偏到相邻项。句式统一用 `Click …`，不要写 `Left-click …`
   （上游 issue #6：显式"左键"句式会输出右键）。小字号中文菜单项仍可能定位失败，
   这时换更大的目标或改用语义词。
5. 性能：单次推理 ~600–980ms（RTX 4060 Laptop），一次手势端到端 ~2–7s（含截屏、
   稳定等待、前后截图）。比 agent 自己看图快不了太多，但**不需要 agent 算坐标**。
6. 每次调用在 `actions.log` 留审计行，前后截图存在 `dexter_runs/run_*/`。
7. **参数约束**：`window` 与 `x/y/width/height` 二选一；区域四个值必须成组
   出现，只给一部分会直接报错。`max_seconds` 限制在 5–120 秒；`type_after`
   为空时 `press_enter` 仍可单独按回车。

## 坐标系

所有坐标是**虚拟桌面物理像素**（per-monitor DPI aware，`GetCursorPos` 同一空间）。
你的显示器布局用 `system_info` 查（示例机器：3 显示器，x∈[-2560, 5120)，
y∈[0, 1600)，主屏 2560×1440）。

## 注册到 OpenCode

```sh
opencode mcp add wincontrol --global -- <python 路径> <server.py 路径>
```

改完 `server.py` 后要热重载：`opencode mcp` 没有 restart 子命令，做法是从
`opencode.json` 摘掉 wincontrol 再 `opencode mcp add` 加回（配置保存即热重载）。

## Dexter-1 接入（可选，仅 dexter_act 需要）

其余 16 个工具不需要 Dexter。要启用 `dexter_act`（agent 只下指令、模型看图定位点击）：

1. **代码**：克隆上游仓库 `git clone https://github.com/Steelman-Labs/dexter`
2. **模型权重**：`https://huggingface.co/SteelmanLabs/Dexter-1-0.8B`
   - `hf download SteelmanLabs/Dexter-1-0.8B`（或让服务端首次运行时自动拉取）
   - 权重约 1.6GB，显存占用 2.5–2.75GB（RTX 4060 8GB 实测可跑）
3. **服务端依赖**：按上游 `dexter/server` 的说明建 venv（本机组合：uv +
   torch 2.7.1+cu128 / transformers 5.3.0 / lerobot 0.5.1，Python 3.13）
4. **启动服务**：`dexter-server serve --host 127.0.0.1 --port 8765 --device cuda:0`
   （加载 ~8s；离线环境可设 `HF_HUB_OFFLINE=1`）
5. **驱动脚本**：`dexter_act` 通过子进程调用仓库自带的 `dexter_driver.py`
   （websocket 协议：截屏→喂状态→执行模型手势→打印 `RESULT_JSON`），用
   dexter/server 的 venv 解释器运行（websockets / vla_protocol / Pillow 均由
   该 venv 提供）。位置可通过环境变量覆盖：

   | 环境变量 | 含义 | 默认 |
   |---|---|---|
   | `WINCONTROL_DEXTER_SERVER_DIR` | dexter/server 目录（作为驱动 cwd） | `../dexter/server` |
   | `WINCONTROL_DEXTER_DRIVER` | 驱动脚本路径 | 仓库自带 `dexter_driver.py` |
   | `WINCONTROL_DEXTER_PYTHON` | dexter venv 的 python | `<server_dir>/.venv/Scripts/python.exe` |
   | `WINCONTROL_DEXTER_AUTOSTART` | 8765 未监听时自动后台拉起服务（`0` 关闭） | `1` |
   | `WINCONTROL_DEXTER_IDLE_STOP` | 空闲多少秒后停掉自动拉起的服务、释放显存（`0` 不停） | `600` |
   | `WINCONTROL_DEXTER_HOST` / `_PORT` | 服务地址 | `127.0.0.1` / `8765` |
   | `WINCONTROL_DEXTER_DEVICE` | 推理设备 | `cuda:0` |

   没配好时 `dexter_act` 报清晰错误，不影响其他工具。

   Windows 注意：上游 `runner.py` 在 Windows 上有硬链接回退 bug（`SameFileError`
   启动崩溃），本地打补丁绕过；flash-linear-attention 无 Windows 轮子会回退
   torch 实现（推理偏慢，RTX 4060 上 ~700ms/步，官方 4090 ~133ms）。

## 运行时产物

- `actions.log` — 每次变更操作（click/scroll/drag/type_text/press_key/focus_window/
  set_window_rect/dexter_act）的 JSON 审计行
- `server_stderr.log` — 服务器 stderr；main() 把 fd 2 重定向到此文件，防止父进程
  不读 stderr 管道时大 traceback 塞满缓冲、卡死事件循环（mcp 2.2.0 实测坑）
- `dexter_server.log` — `dexter_act` 自动拉起的 Dexter 服务日志（冷启动约 55s，
  端口 8765 就绪后才返回）
- `dexter_server.pid` — 自动拉起的服务 PID；空闲 10 分钟后 watchdog 用它
  `taskkill /T /F` 掉整棵进程树并删除该文件
- `dexter_runs/run_*/` — 每次 dexter_act 的 before/after 截图
- `selftest.png` — 自检截图

## 边界（重要）

1. **提权边界（UIPI）**：普通权限进程无法向管理员/高完整性窗口注入输入
   （任务管理器、UAC、以管理员运行的应用如 WorkBuddy）。`system_info` 的
   `elevated=false` 即当前状态；要操控那些需以管理员运行 OpenCode。不建议绕过。
2. **完全控制权**：这套工具等于把鼠标键盘交给 agent。只在你明确要求时用；
   `actions.log` 留痕便于复查。可用 OpenCode `permissions` 按工具名屏蔽。
3. 截全虚拟桌面会被大幅缩小、小字不可读；精确定位前先截目标区域或用 `window=`。
4. Dexter-1 只会鼠标（move/click/right/double/scroll），不会键盘、不会规划、
   不会判断任务完成——规划与校验仍归 agent。

## 后台截窗（window_image）

`window_image(title)` 用 `PrintWindow(PW_RENDERFULLCONTENT)` 离屏渲染窗口位图：
窗口被别的窗口盖住、甚至不在前台都能截到，**全程不抢前台**，用户可以继续干活。
实测（2026-12-12）：Notepad++ 被全屏 OpenCode TUI 完全遮挡时截出其真实内容；
同一时刻屏幕抓取同一区域拿到的是 TUI 的像素——两条路径行为对照确认。

实现坑（已修）：
- 兼容位图（DDB）上 `GetDIBits` 返回 0 取不到像素 → 改用 `CreateDIBSection`，
  直接读 bits 指针（32bpp、负 biHeight 顶下行序）。
- 全黑缓冲判定为"截空"（部分硬件加速窗口离屏不绘制）→ 回退屏幕抓取并在
  返回文本里标明来源。
- 最小化窗口无渲染内容 → 明确报错要求先 restore。

注意：`window_image` 只覆盖"看"。后台"操作"见下一节（bg_* 三件套）。

## 后台操作（bg_*）与能力矩阵

不占本机鼠标/前台的三条路径（均已实测，2026-12-12）：

- `window_image(title)`：PrintWindow 离屏截窗，被遮挡也截得到（已验证）。
- `bg_menu(title, path)`：遍历 `GetMenu/GetSubMenu/GetMenuItemID` 拿菜单项 ID，
  post `WM_COMMAND`。**决定性验证**：后台执行「搜索,查找」→ `window_list` 出现
  新的「查找」对话框窗口（pid 属于 Notepad++、非前台）——全程无鼠标、无焦点变化。
  菜单文字按显示匹配（可带 `&` 加速符与 `Ctrl+A` 之类的后缀），如 `"编辑,全选"`。
- `bg_click` / `bg_scroll`：post `WM_MOUSEMOVE/DOWN/UP/WHEEL` 到窗口消息队列。
  坐标是物理桌面坐标，内部换算成客户区坐标。

实测踩的坑与边界：

1. 最大化窗口 rect 顶边在边框外：客户区 y 起点比 rect.top 低 ~54px，直接拿
   rect.top+45 当屏幕坐标会算出负的客户区 y、点击被忽略。`bg_click` 收物理
   坐标、内部 `ScreenToClient` 换算，调用方按"屏幕上看到的像素位置"给坐标即可。
2. 原生菜单栏在**非客户区**（HTMENU）：客户区 `WM_LBUTTONDOWN` 够不着；
   补 `menu=True` 路径（`WM_NCLBUTTONDOWN/UP` + HTMENU + 屏幕坐标）实测**也拉不出
   弹窗**——原生菜单不吃 post 消息。可靠后台路径只有 `WM_COMMAND`（`bg_menu`）。
3. 标签页点击（自绘控件）post 无效；编辑区点击有疑似生效证据（状态栏 Ln 变化）
   但无法排除混淆——Scintilla 可能忽略非激活窗口收到的 post 鼠标消息。

能力矩阵：

| 目标 | post 鼠标消息 | WM_COMMAND | 前台注入 |
|---|---|---|---|
| 原生菜单栏项 | 无效 | ✓（bg_menu） | ✓ |
| Win32 标准控件/编辑区 | 不稳定 | — | ✓ |
| 自绘控件（标签栏等） | 无效 | — | ✓ |
| Chromium/Electron 应用 | 基本无效 | 视菜单暴露情况 | ✓（或 UIA） |

结论：**后台操作可行但覆盖有限**。最稳的是 WM_COMMAND（有原生菜单的应用）；
控件级后台操作的正解是 UIA Invoke/ValuePattern（未实现，需要可加）；其余情况
回退前台注入（`click`/`dexter_act`）。`SendInput` 是系统级注入、永远前台语义，
没有"指定窗口"参数。

## 实测闭环（2026-12-12）

- 主屏：`set_window_rect` 摆窗 → `dexter_act("Click the 文件(F) menu item.", window=…)`
  → capture 精确 [0,0,1280,800] → 模型 hover 数次后点 (42,50) → 「文件」菜单打开
  （截图验证）→ `press_key esc` 收菜单 → 窗口恢复最大化。耗时 ~4.5s/手势。
- 副屏（第三屏，x=2560 起）：1280×800 大按钮弹窗 → `dexter_act(..., window="Dexter Probe")`
  → capture [3750,250,1280,800] → 一次推理点 (4079,493) → 按钮回调触发（CLICKED）。
  区域模式 `dexter_act(..., x/y/width/height=窗口矩形)` → capture [3445,74,1280,800]
  → 点 (4079,494) → 同样命中。**不再需要先把窗口摆到主屏。**
- 小目标边界：Notepad++ 的中文小字菜单在副屏首测未命中（模型在工具栏附近探索
  后点到工具栏）；换成 1280×800 大按钮即稳定命中。Dexter-1 对 <30px 的中文
  自绘菜单仍不可靠，优先用大目标或含义明确的英文标签。
- 生命周期（`WINCONTROL_DEXTER_IDLE_STOP=5` 实测）：自动加载 41s → pid 文件写入
  → 61s 后 watchdog `taskkill /T /F` 停服、pid 文件删除、端口关闭、显存回到 9MiB
  → 再次调用 35s 重新就绪。默认 600s，即 10 分钟不用自动释放显存。