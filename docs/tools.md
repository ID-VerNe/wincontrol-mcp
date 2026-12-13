# 工具参考

## 坐标系

所有坐标参数都是**虚拟桌面物理像素**，与 `GetCursorPos` 同一空间：

- 进程是 per-monitor v2 DPI aware，缩放不会影响坐标
- 虚拟桌面可跨越负坐标（副屏在左侧时 `x` 从 -2560 开始）
- 布局用 `system_info` 查

## 截图与查看

### screenshot

```text
screenshot(x?, y?, width?, height?, window?, max_side=0, fmt="png", quality=90, fingerprint=False)
```

区域优先级：`window`（标题子串 → 窗口矩形）> 显式 `x/y/width/height` > 整个虚拟桌面。

- `max_side`：最长边超过该值时等比缩小
- `fmt="jpeg"` + `quality`：压缩载荷，适合大屏
- `fingerprint=True`：文本里附加返回图的 `sha256`（降采样后的 RGB 像素 + 尺寸），适合前后对比
- 返回 `[TextContent, ImageContent]`，文本里有捕获区域、实际尺寸、光标位置
- 区域四值必须成组；窗口不可见/最小化时报错

**不要**从截图里估点击坐标——用 `dexter_act`。

### window_image

```text
window_image(title, max_side=0, fmt="png", quality=90)
```

PrintWindow(`PW_RENDERFULLCONTENT`) 离屏渲染，窗口被遮挡也能截，不抢前台。

- 最小化窗口直接拒绝（无渲染内容）
- 部分硬件加速窗口离屏绘制为空，回退到屏幕抓取（要求窗口可见），返回文本标注来源
- 只负责"看"，操作走 `bg_*`

### image_diff

```text
image_diff(a, b, threshold=16)
```

- `a` / `b`：绝对路径、`data:image/...;base64,...` 或原始 base64（例如 screenshot 的 ImageContent）
- 两图尺寸必须一致；否则报 `image sizes differ: AxB vs CxD`
- `threshold` 0–254：最大 RGB 通道差超过该值才算变化
- 返回 `{changed_ratio, changed_pixels, total_pixels, bbox, size, threshold, mean_abs_diff}`；`bbox` 是变化并集，图片像素坐标
- 用于判断"点了有没有反应"，不替代人/模型对画面的判断

## 点击与输入

### dexter_act（默认点击入口）

```text
dexter_act(instruction, window?, x?, y?, width?, height?, hwnd?,
           cursor_x?, cursor_y?, type_after?, press_enter=False, max_seconds=30,
           anchor="auto", dry_run=False, move_cursor=True,
           restore_cursor=True, fail_fast_steps=8)
```

- `instruction`：一句鼠标指令，引用屏幕上的字面文字，如 `Click the 文件(F) menu item.`
- `window`：标题子串；先聚焦，再截 1280×800。`hwnd` 等价且不随标签页标题变化
- `anchor`：`auto`（默认，窗口大于捕获框时居中，否则左上角）/ `topleft` / `center`
- `x/y/width/height`：把 1280×800 捕获框居中到该区域；四值必须成组
- `window`/`hwnd` 与区域参数互斥
- `max_seconds`：5–120，默认 30
- `dry_run=True`：只返回模型计划的 `planned` 目标，不点击、不移动光标
- `move_cursor=False`：点击后立刻把物理光标放回原处（`executed` 照常记录）
- `restore_cursor=True`：失败/超时/中止时把光标放回调用起点
- `fail_fast_steps=N`：连续 N 步 `impossible`/`none` 就中止，不烧满 `max_seconds`；此时 `aborted="target_outside_capture"`，`error` 提示改用区域参数或 `anchor="center"`
- `type_after` / `press_enter`：点击成功后输入文本 / 回车
- 返回 driver 的 `RESULT_JSON`：`capture`、`window_rect`、`window_scale`、`anchor`、`planned`、`executed`、`finished`、`aborted`、`error`、前后截图路径

### ui_tree / find_element / click_element（UIA）

```text
ui_tree(hwnd?, title?, depth=3, text_only=True, max_nodes=400)
find_element(hwnd?, title?, name, role?, timeout=0, max_depth=8, max_nodes=2000)
click_element(hwnd?, title?, name, role?, button="left", double=False, timeout=0, focus=True)
```

- 走 Windows UI Automation，`bbox`/`center` 为物理像素；`role` 接受 `Button` 或 `ButtonControl`
- `find_element` 精确 > 前缀 > 包含 > 模糊；找不到也返回 top-3 `candidates`（带 `score`），不静默
- `click_element` 物理点击 bbox 中心；`focus=True` 先切前台，切不过去直接报错、不点击
- Chromium 页面内容需 Chrome 以 `--force-renderer-accessibility` 启动；`ui_tree` 会自动附加 `Chrome_RenderWidgetHostHWND` 子树
- `timeout=0` 也会搜约 0.6s；`truncated=true` 表示节点/时间预算用完，结果可能不完整

### click / mouse_down / mouse_up

```text
click(x, y, button="left", double=False, modifiers=None, count=1, interval=0.1)
mouse_down(button="left", x?, y?)
mouse_up(button="left", x?, y?)
```

`click` 仅用于**已知精确坐标**（例如上一次 `dexter_act` 返回的点）。越界直接报错，不注入。

- `double=True` 等价 `count=2`；`count` 夹到 1–10
- `modifiers=["ctrl"]` 在点击期间按住 ctrl，松开后释放；支持 ctrl/alt/shift/win，例如 ctrl+click 打开新标签页
- `interval` 是多次点击之间的间隔（0.01–1.0s）；`interval=0.2` 可稳定触发双击
- `mouse_down` 只发按下、不释放；调用方必须在同一点或拖拽终点调用 `mouse_up`，否则鼠标会保持按住
- 手动选择文本：`mouse_down(x1,y1)` → `move()`（可多次）→ `mouse_up()`；按下和释放各有 30/50ms 的稳定等待，给目标处理移动事件

### move / scroll / drag

```text
move(x, y)
scroll(x, y, amount)            # amount 正上负下，单位格
drag(x1, y1, x2, y2, steps=12)  # 左键按住拖动
```

### type_text / press_key

```text
type_text(text, window?, hwnd?, focus=True, enter=False)   # Unicode，含中文/emoji
press_key(keys, window?, hwnd?, focus=True)   # "enter" "ctrl+c" "alt+tab" "f5" ...
```

- `window`/`hwnd`：声明注入目标；`focus=True`（默认）先切前台，`SetForegroundWindow` 失败直接报错，不盲发
- 返回 JSON：`target_hwnd`、`foreground_hwnd/title`、`foreground_after_hwnd/title`；前后不一致会带 `warning`
- Chrome 地址栏用 `F6`（`ctrl+l` 可能被页面/输入法截走）
- `press_key` 的修饰键（ctrl/alt/shift/win）会按住，最后按主键后逆序释放
- `type_text(enter=True)` 在文本后按一次回车

### send_keys / hold / release / repeat

```text
send_keys(keys, interval=0.05, window?, hwnd?, focus=True)
hold(key, window?, hwnd?, focus=True)
release(key, window?, hwnd?, focus=True)
repeat(key, n=5, interval=0.05, window?, hwnd?, focus=True)
```

- `send_keys` 每步是组合键（`ctrl+a`、`f6`、`enter`）、单键，或文本（`hello`、`https://...`）；`text:` 前缀强制按文本输入，可含 `+`
- 失败立即停止并返回 `{ok:false, step, key, error, executed}`，不抛异常；成功返回 `{ok:true, steps, interval, ...}`
- `hold` 按住键不释放，`release` 发送 key-up；服务端记录已按住键，重复 hold 会报错，崩溃的客户端需手动 release
- `repeat` 连续按同一键/组合最多 200 次；失败同样返回 `{ok:false, step, key, error, executed}`
- 四个工具都返回注入目标 hwnd/标题及注入前后前台窗口

### clipboard_get / clipboard_set

```text
clipboard_get() -> str
clipboard_set(text) -> "copied N characters"
```

- 只读写 CF_UNICODETEXT；CJK、emoji 与换行原样往返（1MB 文本实测一致）
- 剪贴板被其他进程占用时，`OpenClipboard` 重试 3 次（0.05/0.1/0.15s），仍失败抛 `clipboard is held by another process`
- 返回内容不进审计日志，只记 `chars`
- 这是全局副作用：测试脚本应先 `clipboard_get()` 保存原内容，结束时写回

### wait_window / wait_window_closed / wait_title_change

```text
wait_window(title?, hwnd?, state="visible", timeout=10, interval=0.1)
wait_window_closed(title?, hwnd?, timeout=10, interval=0.1)
wait_title_change(hwnd?, title?, timeout=5, interval=0.1, foreground=False)
```

- `wait_window.state`：`visible`（默认，排除 minimized）/ `exists` / `normal` / `maximized` / `minimized`
- 成功返回 `{found, waited_s, window}`；超时报已等待秒数、最后状态和 top-3 相近标题，便于发现标题拼写错误
- `wait_window_closed` 以 `IsWindow` 销毁为准；隐藏/最小化不算关闭；目标已不存在时立即返回 `waited_s=0`
- `wait_title_change` 默认监视解析出的 hwnd 标题，窗口销毁也算变化；`foreground=True` 监视前台 hwnd+title，用于 Chrome tab 切换
- `foreground=True` 会忽略瞬时空标题和其他进程抢前台，只认同进程窗口的切换，避免把弹到 Explorer 当成成功
- `interval` 会夹到 0.02–1.0s；`timeout` 夹到 0.1–120s

## 后台操作

### bg_click

```text
bg_click(title, x, y, button="left", double=False, menu=False)
```

向窗口消息队列 post 鼠标消息，物理光标不动、窗口不聚焦。

- `menu=False`：客户区点击，坐标转客户区后 post `WM_LBUTTONDOWN/UP`
- `menu=True`：非客户区（原生菜单栏），post `WM_NCLBUTTONDOWN/UP` + `HTMENU`

### bg_menu

```text
bg_menu(title, path)     # path 用逗号分隔，如 "编辑,全选"
```

遍历 `GetMenu`/`GetSubMenu`/`GetMenuItemID`，向叶子项 post `WM_COMMAND`。无弹窗、无鼠标、不抢焦点。

### bg_scroll

```text
bg_scroll(title, amount, x?, y?)
```

post `WM_MOUSEMOVE` + `WM_MOUSEWHEEL`；不传坐标时用窗口中心。

## 窗口与系统

坐标一律是物理像素；`window_list` 额外给出 `rect_logical`（96-DPI 逻辑空间）供 DPI-unaware 工具对照。

| 工具 | 参数 | 说明 |
|---|---|---|
| `window_list` | `pid=None, visible_only=True, min_width=0, min_height=0, title_substr=""` | z 序返回 hwnd/state/rect/rect_logical/siblings；同 (pid, rect, class) 去重，Chrome tab 只留最前一条 |
| `focus_window` | `title, restore=False, maximize=False, hwnd=None` | 切前台，可恢复/最大化；`hwnd` 与 `title` 二选一 |
| `set_window_rect` | `title, x, y, width, height, hwnd=None` | 先解除最大化再落位，回读真实矩形 |
| `minimize_window` | `title="", hwnd=None` | 最小化但保留进程/内容，可用 `set_window_state(..., "normal")` 恢复 |
| `set_window_state` | `title="", state="normal", hwnd=None` | `normal` / `minimized` / `maximized`；normal 用 `SW_SHOWNORMAL`，不会回到之前的最大化 |
| `move_to_monitor` | `title="", index=0, hwnd=None` | 移到 `monitors()` 的 0-based index 工作区，保留尺寸并夹到工作区，居中；最大化/最小化先恢复为 normal |
| `close_window` | `title="", hwnd=None, force=False, timeout=3.0` | 先 `WM_CLOSE`；`force=True` 超时后终止进程。拒绝 system/explorer/winlogon 等关键进程和无法验证 owner 的窗口 |
| `cursor_pos` | — | 当前光标 |
| `system_info` | — | 虚拟桌面、monitors(rect/work_area/dpi/scale/primary)、DPI awareness、提权、光标 |

## 后台能力矩阵

| 目标 | post 鼠标消息 | `bg_menu`（WM_COMMAND） | 前台注入 |
|---|---|---|---|
| 原生菜单栏项 | 无效 | ✓ | ✓ |
| Win32 标准控件/编辑区 | 不稳定 | — | ✓ |
| 自绘控件（标签栏等） | 无效 | — | ✓ |
| Chromium/Electron | 基本无效 | 视菜单暴露情况 | ✓（或 UIA） |

实测结论：

1. 最大化窗口的客户区起点比 `rect.top` 低约 54px；`bg_click` 收物理坐标、内部 `ScreenToClient`，调用方按屏幕像素给即可。
2. 原生菜单栏在非客户区，post 鼠标消息拉不出弹窗；可靠路径只有 `WM_COMMAND`。
3. Scintilla 可能忽略非激活窗口的 post 鼠标消息，编辑区点击只能算"疑似生效"。

## 错误语义

- 参数错误抛 `ValueError`，MCP 层显示为 `ToolError`，消息保留
- 坐标越界、窗口不存在、Dexter 未配置都在副作用发生前失败
- 审计写入失败不会影响工具结果
