# 工具参考

## 设计原则

服务只暴露 **13 个工具**。窗口、UIA、鼠标、键盘、等待等原先的碎片工具已按 `action` 合并；参数和返回值仍保持 JSON/文本可读。需要具体动作时先看对应工具的 `action`。

窗口类参数统一为 `title`（标题子串）或 `hwnd`（二选一）；长链路优先传 `hwnd`，避免标题随页面变化。所有坐标、`bbox`、`rect` 都是**虚拟桌面物理像素**。

### 全局演练：`WINCONTROL_DRY_RUN`

设置 `WINCONTROL_DRY_RUN=1`（也接受 `true/yes/on`）后，所有会产生输入或改变窗口状态的动作都只校验参数和目标，返回 `{"dry_run": true, "action": "...", ...}`，并在 `actions.log` 记录 `dry_run: true`，不会真的点击、输入、改剪贴板、聚焦/移动/关闭窗口或启动 Dexter。

覆盖：`mouse` 全部动作、`keys` 全部动作、`type_text`、`clipboard action="set"`、`background`、`ui` 的 `click` 与 `invoke/expand/collapse/select/set_value`、`window` 的 `focus/rect/state/close/to_monitor/activate_tab`、`dexter_act`。只读动作（`screenshot`、`image_diff`、`ui tree/find`、`window list/tabs`、`wait`）不受影响。`system_info().dry_run` 显示当前是否为演练模式；`dexter_act(dry_run=True)` 只模拟模型计划，与此环境变量独立。

## 截图与视觉

### screenshot

```text
screenshot(x?, y?, width?, height?, window?, hwnd?, max_side=0,
           fmt="png", quality=90, source="screen", fingerprint=False)
```

- `source="screen"`：截整个虚拟桌面、显式区域，或 `window`/`hwnd` 的屏幕矩形
- `source="window"`：PrintWindow 离屏截窗，被遮挡也能截，不抢前台；不能同时传 `x/y/width/height`
- `max_side`：最长边超过该值时等比缩小；`fmt="jpeg"` + `quality` 压缩
- `fingerprint=True`：在文本里附加返回图 RGB 的 `sha256`（仅 screen）
- 返回 `[TextContent, ImageContent]`；文本含区域、尺寸、光标位置

不要从截图里估点击坐标；视觉点击用 `dexter_act`，已知坐标才用 `mouse`。

### image_diff

```text
image_diff(a, b, threshold=16)
```

- `a`/`b`：绝对路径、`data:image/...;base64,...` 或原始 base64
- 两图尺寸必须一致，否则报 `image sizes differ: AxB vs CxD`
- 返回 `{changed_ratio, changed_pixels, total_pixels, bbox, size, threshold, mean_abs_diff}`；`bbox` 是图片像素坐标

### dexter_act

```text
dexter_act(instruction, window?, hwnd?, x?, y?, width?, height?,
           anchor="auto", dry_run=False, move_cursor=True, restore_cursor=True,
           fail_fast_steps=8, max_seconds=30, cursor_x?, cursor_y?,
           type_after?, press_enter=False)
```

- 默认视觉点击入口：本地 Dexter-1 0.8B 看 1280x800 捕获框并执行点击/滚轮
- `anchor`：`auto` / `topleft` / `center`
- `dry_run=True` 只返回计划目标，不点击
- 连续 N 步 `impossible`/`none` 会提前中止，返回 `aborted="target_outside_capture"` 与捕获信息
- 失败/超时默认把光标放回调用起点
- 返回新增 `title_before` / `title_after`、`foreground_after`、`cursor_after`、`element_after` 与 `element_after_status`（用于回答「到底点中了什么」）：
  - `element_after`：最后一个点击/滚轮落点下的 UIA 元素（`role/name/automation_id/bbox/patterns/point`，外加 `bbox_hit` / `point_offset`；元素没有可用 `bbox`——缺失或退化（`right≤left` / `bottom≤top`）——时 `bbox` 仍可能原样返回，但这两个字段不出现）。
  - `element_after_status`：`found`（元素在，且它的 `bbox` 包含落点）/ `found_unverified`（元素在，但没有可用 `bbox`，核对不了落点）/ `bbox_mismatch`（元素在，但 `bbox` 不含落点——坐标空间不一致，混合 DPI 的典型症状，元素名不能当作"点中了它"的证据）/ `no_element_at_point`（落点无控件，如自绘画布、游戏）/ `no_gesture`（本轮没有点击或滚轮）/ `uia_unavailable`（UIA 查询失败，`element_after_error` 给原因）。
  - `bbox_hit` / `point_offset`：`point_offset` 是**分轴**像素距离 `[dx, dy]`——框内（含 2px 容差）为 `[0, 0]`，框外为各轴到最近边的距离。`bbox_mismatch` 除混合 DPI 外还可能是：点击后布局/滚动让元素移位（探测发生在驱动退出之后）、provider 报的是逻辑像素、以及**点在控件 padding/分组间隙上被就近归属**（见下）。先怀疑坐标空间，再怀疑点错。
  - 混合 DPI **不需要换算**（2026-12-14 实测：主屏 125%×2 + 另一屏临时切 150%，窗口在 150% 屏上 5×5 采样，落点解析出的元素全部 `bbox_hit=true` / `point_offset=[0,0]`；`关闭`、`后退` 从 `bbox` 中心反查回同一控件）。唯一一次 `bbox_hit=false` 是资源管理器导航树的**分组间隙**：点在条目上方 32 DIP 的空白带里，UIA 把它归属给下面的 `TreeItem`，于是 `point_offset` 是个固定值（150% 下 48px、125% 下 40px，都是 32 DIP，与缩放无关）。判据：**偏移固定且换算成 DIP 后不随缩放变化 → 是控件 padding，不是坐标错位**；坐标错位的偏移会随缩放线性放大。
  - `cursor_after` 是**手势结束时**的物理光标位置；失败/中止触发的 `restore_cursor` 回滚发生在返回之后，不会体现在该字段里。

## 窗口与等待

### window

```text
window(action, title?, hwnd?, pid?, visible_only=True, min_width=0,
       min_height=0, title_substr="", x?, y?, width?, height?,
       restore=False, maximize=False, state="normal", index=0,
       force=False, timeout=3.0, tab_title="")
```

| action | 说明 |
|---|---|
| `list` | z 序枚举；支持 `pid` / `visible_only` / 尺寸过滤 / 标题子串；Chrome tab 同 `(pid,rect,class)` 去重，额外 hwnd 放 `siblings` |
| `focus` | 切前台；`restore` / `maximize` 可先调整状态 |
| `rect` | 移动/缩放；需 `x/y/width/height`；最大化窗口先解除最大化 |
| `state` | `normal` / `minimized` / `maximized`；`normal` 用 `SW_SHOWNORMAL`，不会回到之前的最大化 |
| `close` | 先 `WM_CLOSE`；`force=True` 超时后终止进程；拒绝关键系统进程和无法验证 owner 的窗口 |
| `to_monitor` | 移到 `system_info().monitors` 的 0-based `index` 工作区，保留尺寸并夹到工作区，居中 |
| `tabs` / `tab_list` | 仅 Chromium：返回 `index/title/active/hwnd`；先尝试 UIA tab strip，失败回退顶层窗口标题 |
| `activate_tab` / `tab_activate` | 按 `index` 或 `tab_title` 切换到目标 tab；`title` 是浏览器窗口选择器，`tab_title` 是标签页标题 |

### wait

```text
wait(action, title?, hwnd?, state="visible", timeout=10,
     interval=0.1, foreground=False)
```

- `action="open"`：等窗口出现；`state` 支持 `visible` / `exists` / `normal` / `maximized` / `minimized`
- `action="closed"`：等 `IsWindow` 销毁
- `action="title"`：等指定窗口标题变化；`title` 是窗口选择器，不是期望标题；按 `hwnd` 监视时不要同时传 `title`，`foreground=True` 监视前台窗口
- 轮询间隔夹到 0.02–1.0s；超时报最后状态和相近标题

## 断言

### expect

```text
expect(kind, hwnd?, title?, exists=True, state="visible", title_contains="",
       name?, role?, value?, value_contains?, x?, y?, width?, height?,
       baseline?, fingerprint?, changed?, threshold=16, pid?, process?,
       running=True, timeout=0, interval=0.1, max_depth=12,
       evidence=True, raise_on_fail=False)
```

只读断言：不聚焦、不点击、不输入。返回一个 JSON：

```json
{"ok": false, "kind": "element", "decidable": true, "expected": {"name": "New folder", "exists": true},
 "actual": {"found": false, "candidates": [{"name": "Old folder", "role": "ListItem"}]},
 "elapsed_s": 0.12, "probe_s": 0.11, "sleep_s": 0.0, "polls": 1,
 "evidence": {"screenshot": "var/evidence/20261214_103000_123_element.png",
              "uia": "var/evidence/20261214_103000_123_element_uia.json",
              "foreground": {"hwnd": 1234, "title": "Downloads", "pid": 4242}}}
```

| kind | 必填 | 说明 |
|---|---|---|
| `window` | `hwnd` 或 `title` | `exists` / `state` / `title_contains`；`state="visible"` 排除 minimized/hidden |
| `element` | `hwnd`/`title` + `name` | `exists`；带 `value`/`value_contains` 时读 `ValuePattern.Value`，没有 ValuePattern 时 `value_error` 说明原因 |
| `region` | `x/y/width/height` | `fingerprint` 精确比对；`baseline` + `changed=True/False` 做像素变化断言；`threshold` 是逐通道差阈值 |
| `process` | `pid` 或 `process` | 按 `tasklist` 的 image name 判断 `running`；`process="explorer"` 自动补 `.exe` |

- `timeout>0` 时 `window` / `element` / `process` 轮询到**完整谓词**成立或超时，而不是"窗口一出现就返回"：`state`/`title_contains`/`value`/`running` 每轮重新判定。`region` 不轮询。`window` 的 `exists=False` 会等窗口消失，`element` 的 `exists=False` 会等控件消失。
- `timeout` 只约束**轮询窗口**，不是整次调用的硬预算。`elapsed_s` 是判定总耗时，`probe_s` 是探针累计（窗口枚举、UIA 扫描、`tasklist`），`sleep_s` 是轮询间隔的累计等待，`polls` 是轮询轮数（`element` 每轮至少解析一次窗口、窗口在时再扫一次 UIA；放弃时那次带解释的收尾探针不计入），不等于探针调用次数，`elapsed_s ≈ probe_s + sleep_s`（失败时的证据采集不计入）。`timeout=0.1` 时 `sleep_s` 不会超过 0.1，但巨型 UI 树上单次 `read_element` 自身可能更贵，`probe_s` 会如实反映；缩短 `timeout` 只能收紧等待部分，单次探针的固有耗时尚无参数可切（见 issue #29）。
- `element` **每轮重新解析目标窗口**，所以对话框还没弹出时会一直等到它出现（`timeout` 生效），不会一上来就判失败；窗口确实不存在时按"控件不存在"处理（`exists=False` 立刻成立）。放弃时最后再打一次带候选解释的探针，这次的结果**参与判定**：窗口恰在这一刻出现就按真实结果判一次（`actual.note` 写明"window appeared on the give-up probe"），探针自己失败则 `decidable=false` + `actual.error`，只有确实没有窗口才报最近似候选（`closest: ...`）；轮询途中不反复打分。
- 探针本身失败（窗口枚举/UIA 抛错、`tasklist` 不可读）时结果顶层 `decidable=false`，`actual.error` / `actual.enumeration_error` 给原因，`ok=false`：**"看不到"不等于"不存在"**，`exists=False` / `running=False` 一律不成立，不要按"已关闭/已退出"处理。三类 kind 用同一策略：重试 3 次（`interval` 间隔）后仍不可判定就返回，不会把整个 `timeout` 耗在反复探测上。
- `baseline` 读不了（路径写错、文件损坏、尺寸不一致）属于输入问题，直接 `ToolError`，不会伪装成 `ok=false`——否则 agent 会把"比对不了"读成"画面变了"。
- 失败默认写 `var/evidence/<时间戳>_<kind>.png` 与同时间戳的 `_uia.json`（窗口/元素场景），一次失败共用同一个 stamp；结果里带绝对路径。目录默认保留最近 200 **组**证据（`WINCONTROL_EVIDENCE_KEEP` 可调，坏值回落默认），超出按 mtime + 文件名淘汰最旧的整组，PNG 与它的 `_uia.json` 不会被拆散。升级前留下的旧证据可能按不同 stamp 分组，只影响淘汰顺序，不影响正确性。
- `WINCONTROL_DRY_RUN=1` 下不写证据（整条路径只读）。
- `raise_on_fail=True` 把失败变成 `ToolError`，内容仍是上面的 JSON；默认返回 `ok=false`，让 agent 自己分支或重试。
- **参数错误与断言失败严格分开**：`ok=false` 只表示"UI 不在期望状态"或"探针无法判定"。`width/height ≤ 0`、bbox 超出虚拟桌面、`region` 既无 `fingerprint` 也无 `baseline`、`fingerprint` 与 `baseline` 同时给（精确比对与变化比对不可能同时成立）、`baseline` 不可读/尺寸不一致、`window`/`element` 不传 `hwnd`/`title`、`hwnd` 与 `title` 同时传 → 直接 `ToolError`，不会被伪装成一个断言失败。

## UI Automation

### ui

```text
ui(action, hwnd?, title?, name?, role?, depth=3, text_only=True,
   max_nodes=0, max_depth=12, timeout=0, button="left",
   double=False, focus=True, mode="auto", value=None)
```

| action | 说明 |
|---|---|
| `tree` | 输出 UIA 树；`depth` / `text_only`；`max_nodes=0` 默认 400 |
| `find` | 按 `name` / `role` 查找；返回 top-3 candidates，每个候选带 `patterns`（该控件真正支持的 UIA 模式）；`max_nodes=0` 默认 2000；结果回显请求的 `max_depth` 和实际 `scanned` / `depth_reached` |
| `click` | 找到元素后激活它：能切前台时按 bbox 中心物理点击，前台被锁时降级为模式操作（见 `mode`）；失败不点击 |
| `invoke` | `InvokePattern.Invoke()`，缺失时回退 `LegacyIAccessiblePattern.DoDefaultAction()`；不抢前台、不动鼠标 |
| `expand` / `collapse` | `ExpandCollapsePattern`；已是目标状态时返回 `noop: true` |
| `select` | `SelectionItemPattern.Select()`，用于下拉项 / 列表项 |
| `set_value` | `ValuePattern.SetValue(value)`，写入后回读 `Value` |

`click` 的 `mode`：

| mode | 行为 |
|---|---|
| `auto`（默认） | 窗口能到前台 → 物理点击（自定义控件也支持）；`SetForegroundWindow` 被前台锁拒绝 → 降级 Invoke → LegacyIAccessible → SelectionItem，返回 `via` + `fallback: "pattern"` |
| `mouse` | 只用物理鼠标；`focus=True` 且切不到前台时报错，`focus=False` 保留"按像素点下去"的旧语义 |
| `pattern` | 只用 UIA 模式，永不聚焦、不动光标；只支持主键单击（右键/双击用 `mouse`） |

`invoke` / `expand` / `collapse` / `select` / `set_value` 是**后台操作路径**：用户正在用机、窗口被判前台锁挡住时也能操作。返回值带 `via`（实际用到的 pattern）。控件不支持对应模式时直接报错，并列出它支持的 `patterns`。

- `max_depth` 默认 **12**：WinUI 3 会把真正的控件（ComboBox 项、列表行）埋到 ListView → ScrollViewer → ItemContainer 之下，8 层很容易扫不到——实测「设置 → 系统 → 屏幕 → 缩放」的下拉项在 11～12 层，`depth=14` 整棵树才 231 个节点、约 0.22s。`find` / `click` / `invoke` / `select` 等所有搜索路径都走这个默认值，`ui(click)` 也会把 `max_depth` 透传给底层查找。
- 找不到时的提示分两种，别混：
  - `searched to depth N (M nodes) - raise max_depth if the target sits deeper`：整棵树扫到了请求深度，**加 `max_depth` 有用**。
  - `stopped early after M nodes (reached depth D) - raise timeout or max_nodes first`：扫描被时间预算（`max(0.6s, timeout)`）或 `max_nodes` 截断，实际只到 D 层，**这时加 `max_depth` 没有用**。
- `expect` 的 `max_depth` 上限为 24（原先 12，会把显式传的更深的请求静默截断）。
- 最小化窗口会先用 `SW_SHOWNOACTIVATE` 还原（不抢前台），因为最小化时没有屏幕 `bbox` 可搜。
- `set_value` 的 `value` 可以是空串（清空输入框），不传才报错。
- `set_value` 写完后**读回校验**：返回 `value` 是读回值，`applied` 表示是否与写入一致（`true`/`false`，控件不暴露 `Value` 时为 `null`）。`applied=false` 时结果带 `warning`——控件接受了 `SetValue()` 却没变，说明它只把 ValuePattern 当摆设（Explorer 地址栏就是这样），别把它当成写成功了。
- `click` 的 `mode="auto"` 在前台被锁时只能模拟主键单击；`button="right"` / `double=True` 在后台会直接报错，要右键/双击请先聚焦窗口再用 `mode="mouse"`。
- `click` 的 `focus=False`：窗口已在前台 → 物理点击；不在前台 → 走模式操作（旧版本会按像素点下去，可能点到压在上面的别的窗口）。

Chromium 页面内容需要 Chrome 以 `--force-renderer-accessibility` 启动。

## 鼠标

### mouse

```text
mouse(action, x?, y?, end_x?, end_y?, button="left",
      modifiers=None, count=1, interval=0.1, amount=0, steps=12)
```

| action | 说明 |
|---|---|
| `click` | `x/y` 必填；`modifiers=["ctrl"]` 可 ctrl+click；`count=2` 双击；`interval` 控制间隔 |
| `move` | 移动到 `x/y` |
| `down` / `up` | 按住/释放；可带 `x/y`，用于手动选择或拖拽，必须成对调用 |
| `scroll` | 在 `x/y` 滚动 `amount` 格，正上负下 |
| `drag` | 从 `x/y` 拖到 `end_x/end_y`，`steps` 控制分段 |

## 键盘

### keys

```text
keys(action, keys, interval=0.05, n=5, window?, hwnd?, focus=True)
```

| action | 说明 |
|---|---|
| `press` | 一个组合键，例如 `"ctrl+c"` |
| `send` | 键序列/文本混排；`text:` 前缀强制按文本输入，可含 `+` |
| `hold` / `release` | 按住/释放一个键；服务端不会自动释放 |
| `repeat` | 重复一个键 `n` 次 |

`keys` 支持 `list[str]` 或单个字符串；`send` 失败返回 `{ok:false, step, key, error, executed}`。

### type_text

```text
type_text(text, window?, hwnd?, focus=True, enter=False)
```

Unicode 文本输入（中文/emoji 安全）；`enter=True` 在文本后按一次回车。注入目标未聚焦且 `focus=True` 时直接报错，不盲发。

## 剪贴板

### clipboard

```text
clipboard(action="get", text="")
```

- `get`：读 CF_UNICODETEXT，无文本返回 `""`
- `set`：替换剪贴板，返回字符数；占用时重试 3 次
- 内容不写审计日志，只记字符数

## 后台输入

### background

```text
background(action, title?, hwnd?, x?, y?, button="left",
           double=False, path="", amount=0, keys="")
```

| action | 说明 |
|---|---|
| `click` | 向窗口消息队列 post 点击；需 `x/y`；可 `double` |
| `menu` | 按路径执行原生菜单，例如 `"文件,保存"`（WM_COMMAND） |
| `scroll` | post 滚轮；`amount` 正上负下，默认窗口中心 |
| `key` | post 键盘到**该线程持焦点的控件**：`keys` 取 `"text:..."`、单个可打印字符或键名（`enter`/`tab`/`esc`/`up`/`f1`…）。文本走 `WM_CHAR`（每个 UTF-16 单元一条），键名走 `WM_KEYDOWN` + `WM_KEYUP`，字符由目标自己的 `TranslateMessage` 生成——**不要再补一条 `WM_CHAR`**，否则会重复（真机实测一个 `enter` 打出两个换行）。不支持修饰键组合（posted 消息不带键盘状态，`ctrl+a` 会变成裸 `a`）。 |

物理光标不动、窗口不聚焦。传统 Win32 可靠；Chromium/Electron、自绘控件通常忽略。

`key` 的定位是补上 UIA 模式操作缺的那一步"提交"：`ui(action="set_value")` 写进**内联重命名框**后，`background(action="key", keys="enter")` 提交。目标控件按 `GetGUIThreadInfo` 取，**只接受与目标同属一个顶层窗口的焦点控件**（同一 UI 线程常挂多个顶层窗口，否则文本会打进调用方没指定的那个窗口）；取不到焦点控件时退回窗口本身，返回里带 `warning`——这时很多控件会忽略 posted 消息，不要假定成功。

限制：

- 键名只发 `WM_KEYDOWN`/`WM_KEYUP`，字符依赖目标消息循环的 `TranslateMessage`；没有翻译循环的窗口（部分 Electron、自绘控件）会**静默无效**。
- 所有 `PostMessageW` 返回值都检查：`chars`/`keydowns`/`keyups` 只统计**目标接受**的消息，被拒绝的条数在结果文本里报 `refused`（审计字段名 `failed`）；全被拒绝时结果以 `posted nothing` 开头，不要当成功。
- 窗口在后台且该 UI 线程没有焦点控件时（从未被激活过的资源管理器窗口就是这样），`key` 会带 `no focused control in this window's thread` 的 `warning` 并把消息 post 给 frame——基本会被忽略。
- 不支持修饰键组合（posted 消息不带键盘状态）与 IME。
- Explorer 内联重命名的端到端提交**尚未真机验证**（要先真实新建/改名一个文件夹）。
- **Explorer 地址栏无法用 `set_value` 导航**：`ValuePattern.SetValue()` 不报错、值不变（读回的是当前位置文本），`applied=false` 并带 `warning`。地址栏只有在进入编辑态时才接受输入，后台没有这条路径。

```text
# 后台提交内联重命名（示例；先在临时目录验证过再用在真实文件上）
ui(action="set_value", hwnd=..., name="新建文件夹", value="2026-12-14 20:30")
background(action="key", hwnd=..., keys="enter")
```

### Explorer 后台操作的真机结论（2026-12-14）

不抢前台、不动光标的前提下，实测：

| 目标 | 可用手段 | 结果 |
|---|---|---|
| 打开文件夹 | `ui(action="invoke", role="ListItem")` | ✅ 生效（本地 `C:\Users`→`VerNe`、UNC `\\Vernededesktop\h`→`漫画` 各一例，标题随之变化）。文件夹项带 `Invoke` 模式时是"打开"而不是"只选中" |
| 上一级 | `ui(action="invoke", automation_id="upButton")` | ✅ 生效，落点 = 按钮无障碍名里写的目标 |
| 切到导航窗格里的位置 | `ui(action="select", role="TreeItem")` | ✅ 生效（`此电脑`→`下载`），但 shell 会把窗口带到前台 |
| 按任意路径直达 | 地址栏 `set_value` + `key("enter")` | ❌ 不可用（见上），只能前台输入 |

`上一级` 跟随的是 **shell 命名空间**，不是本地目录层级：无障碍名写成 `上移到“h (\\Vernededesktop)”` 时，窗口当前视图是 UNC 路径 `\\Vernededesktop\h\...`，上移会跳到共享根 `h`，而不是 `C:\Users\VerNe`。判断方法很简单——读按钮名里的目标，或看面包屑根是不是"网络"。

## 系统

### system_info

```text
system_info(action="info")
system_info(action="relaunch_elevated")
```

`info` 返回虚拟桌面、monitors（rect/work_area/dpi/scale/primary/index）、DPI awareness、`elevated`、`integrity`（`{rid, name}`）和当前光标。`relaunch_elevated` 用 `ShellExecuteW(..., "runas", ...)` 按原解释器参数重启一个管理员进程，返回 UAC 的 `return_code`、`launched` 和完整命令；已提权时直接返回 `already_elevated`。UAC 子进程不会继承当前 MCP stdio，需让宿主以管理员身份重启。`WINCONTROL_DRY_RUN=1` 时只返回 `command`，不弹 UAC。

UIPI 检查覆盖会向目标窗口注入的动作：`type_text`、`keys`、`ui click`、`background`、`dexter_act`，以及没有指定目标时当前前台窗口。目标完整性高于服务进程时，在聚焦、恢复最小化或注入之前抛错，错误里带目标 `hwnd/pid/rid` 与提权建议。

## 错误语义

- 参数错误抛 `ValueError`，MCP 层显示为 `ToolError`，消息保留
- 坐标越界、窗口不存在、Dexter 未配置都在副作用发生前失败
- 审计写入失败不影响工具结果
