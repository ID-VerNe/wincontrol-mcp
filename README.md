# wincontrol_mcp — Windows 鼠标键盘控制 MCP（Dexter-1 做手）

给 AI agent（如 OpenCode）提供本机鼠标键盘控制：截屏、点击、打字、快捷键、窗口管理。
两种工作模式：

- **模式 A（agent 当大脑）**：`screenshot` → agent 自己看图算坐标 → `click`/`type_text`。
- **模式 B（Dexter-1 当手，推荐用于定位）**：`dexter_act(instruction)` → 本地 0.8B VLA 模型
  看截图自己找目标并点击 → agent 只下指令、不算坐标。键盘仍由 MCP 的
  `type_text`/`press_key` 负责（Dexter 没有键盘能力）。

输入注入用 Win32 原语（`SendInput` / `mouse_event` / `SetCursorPos`），截屏用 PIL
`ImageGrab`（屏幕）/ `PrintWindow`（窗口离屏）。仅依赖 `mcp` 和 `Pillow`，仅 Windows。

## 安装

- Windows 10/11，Python ≥ 3.10（3.13 实测）
- `pip install "mcp>=2.2.0" pillow`
- 直接跑：`python server.py`（stdio MCP）；或注册进 OpenCode（见下节）
- 自检：`python selftest.py`（只调只读工具，不注入任何输入）

## 工具（17 个）

| 工具 | 说明 |
|---|---|
| `screenshot` | 截屏返回图像。区域三选一：`window`（标题子串→该窗口矩形）、显式 x/y/width/height、整个虚拟桌面。`max_side` 降采样、`fmt="jpeg"`+`quality` 压缩载荷 |
| `window_image` | **后台截窗**：PrintWindow 离屏渲染指定窗口，被遮挡也能截、不抢前台。最小化窗口拒绝；个别硬件加速窗口截空时回退屏幕抓取 |
| `bg_click` | **后台点击**：post 鼠标消息进窗口队列，物理光标不动、窗口不聚焦。`menu=True` 走非客户区（实测原生菜单栏无效，见后台操作一节） |
| `bg_menu` | **后台执行菜单命令**：遍历窗口菜单拿项 ID → post `WM_COMMAND`，无弹窗无鼠标。`path` 用逗号分隔菜单文字，如 `"编辑,全选"` |
| `bg_scroll` | **后台滚轮**：post `WM_MOUSEWHEEL` 到窗口队列，默认滚窗口中心 |
| `dexter_act` | 把一句鼠标指令交给本地 Dexter-1 0.8B：截区域→模型定位→执行点击/滚动。见下节 |
| `click` | 点击 (x, y)，`button`: left/right/middle，`double`: 双击 |
| `move` | 移动光标到 (x, y) |
| `scroll` | 滚轮，`amount` 正上负下（格数） |
| `drag` | 左键按住 (x1,y1) 拖到 (x2,y2) 释放 |
| `type_text` | Unicode 输入文本（中文可用），输入到当前焦点控件 |
| `press_key` | 按键/组合键：`enter`、`ctrl+c`、`alt+tab`、`win+r`、`esc`、`f5`… |
| `window_list` | 可见窗口：标题、pid、矩形、是否前台 |
| `focus_window` | 按标题子串切窗口到前台，可选 restore/maximize |
| `set_window_rect` | 把窗口移到 (x,y,width,height) 物理像素；先解除最大化再落位，回读真实矩形 |
| `cursor_pos` | 当前光标位置 |
| `system_info` | 屏幕布局、DPI awareness、是否提权、光标 |

## dexter_act 工作约定（实测得出，重要）

1. **捕获区会被服务端 snap**：Dexter 服务端 `fit_view` 把请求区域吸附到模型 served
   网格。**只有 (0,0,1280x800) 这个框保证原样通过**；其他尺寸/位置会被改尺寸甚至改
   偏移（实测 wanted (0,0,1296,1388) → capture (0,182,1296,1023)，直接错过目标）。
2. 因此 `window=` 的模式是：窗口必须**先停在主屏左上 1280×800 框内**（用
   `set_window_rect` 摆放），`dexter_act` 检查后按该框精确捕获并先聚焦窗口。
   窗口不在框内会报清晰错误而不是瞎点。
3. **指令要引用屏幕上的字面文字**：`Click the 文件(F) menu item.` 命中；位置性描述
   （"leftmost menu item"）会偏到相邻项。句式统一用 `Click …`，不要写 `Left-click …`
   （上游 issue #6：显式"左键"句式会输出右键）。
4. 性能：单次推理 ~600–980ms（RTX 4060 Laptop），一次手势端到端 ~3–5s（含截屏、
   稳定等待、前后截图）。比 agent 自己看图快不了太多，但**不需要 agent 算坐标**。
5. 每次调用在 `actions.log` 留审计行，前后截图存在 `dexter_runs/run_*/`。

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

   没配好时 `dexter_act` 报清晰错误，不影响其他工具。

   Windows 注意：上游 `runner.py` 在 Windows 上有硬链接回退 bug（`SameFileError`
   启动崩溃），本地打补丁绕过；flash-linear-attention 无 Windows 轮子会回退
   torch 实现（推理偏慢，RTX 4060 上 ~700ms/步，官方 4090 ~133ms）。

## 运行时产物

- `actions.log` — 每次变更操作（click/scroll/drag/type_text/press_key/focus_window/
  set_window_rect/dexter_act）的 JSON 审计行
- `server_stderr.log` — 服务器 stderr；main() 把 fd 2 重定向到此文件，防止父进程
  不读 stderr 管道时大 traceback 塞满缓冲、卡死事件循环（mcp 2.2.0 实测坑）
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

## 实测闭环（2026-12-12，Notepad++）

`set_window_rect` 摆窗 → `dexter_act("Click the 文件(F) menu item.", window=…)`
→ capture 精确 [0,0,1280,800] → 模型 hover 数次后点 (42,50) → 「文件」菜单打开
（截图验证）→ `press_key esc` 收菜单 → 窗口恢复最大化。耗时 ~4.5s/手势。