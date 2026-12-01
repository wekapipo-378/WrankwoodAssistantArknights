# WAA 交接说明（2026-11-09）

> 上一版（2026-11-07）里「最右卡」「退出子弹优先用缓存坐标」「lead=7 帧」等
> 描述**已经过期**，本文替换旧内容。以本文件和实际代码为准。

> **状态：早期预览版（v0.1.0）**——功能尚未完善，仅在开发者本机（16:9、UI 100%、
> 管理员权限）验证过，没有窗口界面，也没有在其它机器/分辨率上做过批量测试。
> 轴格式、控制台命令仍可能随时改动；`1.0.0` 留到接口冻结后再打。

## 1. 项目与运行方式

- 项目：`C:\Tools\WrankwoodAssistantArknights`
- 名称：**蓝卡坞方舟助手**（英文 `WrankwoodAssistantArknights`，简称 **WAA**）。
  对外展示用中文名，代码/目录/日志用 WAA。
- 用途：明日方舟 PC 端全局帧轴执行器（按帧执行部署/技能/撤退）+ Excel 实时面板。
- Python：`.venv\Scripts\python.exe`（3.13.7）。依赖见根目录 `requirements.txt`
  （opencv-python 5.0、numpy 2.5、openpyxl 3.1、pywin32 312、pillow、windows-capture、
  winrt-*）。首次在新机器上跑：`py -3.13 -m venv .venv` 再
  `.venv\Scripts\python.exe -m pip install -r requirements.txt`。
- 主入口：`waa_console.bat`（自提权，必须管理员运行，否则触摸注入被 UIPI 静默丢弃）。
- 单实例：`tools/axis_console.py` 启动时抢命名 Mutex `Local\WAA_AXIS_CONSOLE_V1`；
  第二个实例直接提示并退出，不抓屏、不注册 F5/F6、不碰 Excel 和 `out/`。
- 游戏：PC 客户端 16:9，UI 缩放 100%。
- 当前测试轴：`axes\1-7test.xlsx`。

## 2. 控制台命令与启动参数

```text
load [文件]        读取轴并打开 Excel 面板（无参数弹文件框）
run [文件]         读轴/复用已加载轴 → 自动进图 → 开跑（每次 run 写独立日志）
write [文件]       选择 F5 写入目标；write new / write clear
bind [文件夹]      设置/查看默认文件夹
update             从 GitHub 更新本地地图/头像/角色表
showframe [10-100] 打开三行帧窗口并设透明度
hideframe          关闭帧窗口
cards / units      识别待部署区每张卡是谁、分数、头像中心
stop               安全停止本次 run（不切回游戏窗口）
pause / resume     手动暂停 / 恢复
status             输出运行信息全部字段
offset [值]        offset 绝对值
frame [值|+n|-n]   当前帧
help / quit
```

启动参数（`tools/axis_console.py`）：

```text
--axis <xlsx> --start-action N --start-frame N --start-offset N
--pause-mode {tap,hold,esc,center,key_first,settle,direct}   默认 hold
--speed {auto,1,2} --no-step --pause-method {touch,esc}
--cost-rate F --negative {auto,on,off}
--no-excel --no-update --copy
```

隔离 Excel 问题用 `waa_console.bat --no-excel`。

## 3. 调 log / 报错：看哪儿、怎么查

### 3.1 文件

```text
out\logs\run_YYYYMMDD_HHMMSS_<轴名或"未加载">.log   每次 run 一个（stdout/stderr 全量 tee）
out\waa_run.csv      逐帧计数采样（会话级，会覆盖）
out\pause_log.csv    最近一次 run 的暂停落点（会覆盖）
out\run_status.json  最新状态（会覆盖）
```

`run_*.log` 头部固定有 `version=0.1.0（预览版）`——排查前先确认版本对不对。

`run_*.log` 尾部固定有：

```text
status: finished|failed|stopped
phase: 轴完成 / 部署：拖动中 / 步进中 1110→1111 ...
axis: <xlsx 路径>
artifacts: out/waa_run.csv, out/pause_log.csv, out/run_status.json
```

`phase` 停在哪个环节，就是卡在哪一步。

### 3.2 日志里的关键行（按出现顺序）

| 行 | 含义 |
|---|---|
| `pause trigger=1010 landing=1015 latency=5帧/96ms lead=9帧/150ms` | 暂停落点。**landing 必须 ≤ target** |
| `pause record: [n] 部署 target=1110 trigger=... landing=...` | 写进 pause_log.csv 的同一条 |
| `bullet entry: 固定卡片点 (1800,972)` | 进子弹统一点固定点（见 §4.5） |
| `deploy drop=(1497,243) from side=(0.780,0.206)` | 部署落点 |
| `落点后已退出子弹时间（弹出朝向箭头属正常）` | **正常**，不是失败 |
| `部署验证：芬 的待部署卡已消失` | 部署成功的唯一判据 |
| `WARNING: 部署后 芬 的待部署卡仍在` | 真失败（费用不够 / 格子被占 / 不在可部署格） |
| `已保存落点截图：out\deploy_fail_<帧>_<干员>.png` | 失败截图（落点画红十字） |
| `已点击“取消”退出未完成的部署界面` | 失败后清场 |
| `select 斑点 at frame=240` → `tap3 hold: start=240 ...` | 三连点选人，`start` 与 `verify frame=` 相同才算没跨帧 |
| `verify 技能 E #1: bullet=True frame=... ok=False` | 按了 E 但子弹没消失＝技能没放出来 |
| `screen step 1018->1019 period=166.7ms` | 过帧一步 |
| `[waa_counter] HUD 短暂丢失 0.4s，保留帧号 1110` | 部署视角/UI 过渡遮住 HUD，帧号保留（正常） |
| `帧号从 X 回退到 Y，可能已离开战斗/重开` | 真的回零，停轴 |
| `RPC_E_WRONG_THREAD` | Excel 面板 COM 串线程，见 §5.4 |

### 3.3 用 csv 复盘时间线（常用片段）

```powershell
# 每帧停留多久（找“卡了多久”）
.venv\Scripts\python.exe -c "import csv;rows=list(csv.DictReader(open('out/waa_run.csv',encoding='utf-8-sig')));s={}
for r in rows:
    f=int(float(r['frame']));t=float(r['t']);s.setdefault(f,[t,t])[1]=t
for f in sorted(s):
    a,b=s[f]
    if b-a>0.8: print(f'{f}: {b-a:.2f}s')"
```

`waa_run.csv` 列：`idx,t,frame,unc,delta,phase,width,cap_diff,kind,running,m,bullet,neg,pause_drawn,speed_drawn,warn`
（`running=0` 暂停、`bullet=1` 子弹时间、`width` 费用条宽度＝物理帧参考）。

### 3.4 报错定位顺序

1. 最新 `run_*.log` 的 `phase:` 和最后一个 `WARNING:`；
2. `out\pause_log.csv` 看 landing 有没有晚帧；
3. `out\waa_run.csv` 看那一帧停了多久、bullet 有没有掉；
4. 部署相关再看 `out\deploy_fail_*.png`（红十字是落点）。

## 4. 2026-11-08~09 已定稿的关键事实（**不要回退**）

### 4.1 选人：暂停中单击选不中，必须三连点

- 「继续 → 点干员 → 暂停」三下，`tap()` 瞬时、中间不 sleep，三下能压在同一帧
  （实测 tap3 `left@0.3ms target@0.4ms`）。
- **`direct` 前置轻点必须保留**：它选不中，但少了它三连点的「继续」会被客户端吞掉
  （实测 5/5 全失败）。位置在模式链首位。
- 第三下也是瞬时 `tap`，不再 `click(hold_ms=30)`（照 AFA 2.2.0 `hotkey_actions.ahk`）。

### 4.2 过帧：等满一整拍，不要再减

`BULLET_STEP_PERIOD = 5 × 69905 / 2^21`（≈166.6665ms，代码里是精确值，日志显示 166.7）。
`PAUSE_LATENCY_MARGIN = 0.0`。实测（瞬时 tap、每档 8 步）：

| margin | 等待 | 一步一帧 | 过冲 | 0帧重试 | 均耗时 |
|---|---|---|---|---|---|
| 0.000 | 166.7ms | 8/8 | 0 | 0/8 | 397ms |
| 0.010 | 156.7ms | 8/8 | 0 | 0/8 | 409ms |
| 0.020 | 146.7ms | 7/8 | 1 | 2/8 | 499ms |

左右都是瞬时 tap 时延迟对称抵消，**等满一整拍最干净**。以前要减 55ms 是因为
右半还按住 30ms 造成不对称。

### 4.3 暂停提前量：内部单位是秒，且完全由轴设置决定

- 2026-11-09 按用户要求**去掉全部钳制**：`_strict_pause_lead_s()` 直接返回
  轴里填的秒（下限「最近实测延迟 + 50ms」和 0.4s 上限都已去掉，负数按 0），
  严格路径换算帧数也不再 `max(1, ...)`，填 `0ms` 就真的是 0 帧提前量。
  填超大值会提前很多帧暂停、白走同样多的子弹步，由轴作者自己负责。
- 代价：提前量小于实测暂停延迟（2X 约 5 帧、1X 4~6 帧）时 landing 会超过
  target，`_run_actions` 的严格不晚帧检查照常 WARNING 并放弃该动作，
  **不吞失败、不放宽判据**。想让落点贴目标，就把提前量填得比延迟大。
- 轴里 M8/M9「1x/2x操作提前量」**只认带时间单位的**：`120ms` / `0.12s`。
  `7`、`7帧`、`7%` 一律认不出，会打印警告并回落到默认 5 帧(2X)/4 帧(1X)。
- `pause_at` 的条件是 `cur + lead >= target`，**不要再传 `target - lead`**
  （那会把 lead 减两次，落点跑到 target-5，白走 4~5 步）。
- 中途在 Excel 里改提前量不生效：`reload_pending_actions()` 只同步
  「打轴时暂停」，改完必须重新 `load` / `run`。

### 4.4 暂停本身：瞬时 tap + 轮询，不等固定时长

- `_click_pause()` = `touch.tap(PAUSE_RATIO)`。管理员权限实测按钮中心双向 7/7 成功，
  按下那一刻游戏就响应，按住只是自己白等 70~100ms。
- `pause()` / `resume()` 用 `_wait_pause_state()` 轮询图标翻面（8ms 一次，上限 150ms），
  不再 `sleep(0.15)`。实测 155ms → 73~107ms（剩下的 ~80ms 是游戏真实响应）。
- 开局暂停：`pause_by_key()` 用 **ESC**（用户确认可用），进关瞬间按，不等 Excel 不等费用条。
- `_advancing()` 用「帧号在涨/不变」判断，不再只看布尔。
- F6 手动暂停只有一个控制点：热键线程 `toggle_manual_pause()` 只置
  `manual_pause` 事件，由主线程 `_manual_hold()` 点一次暂停并校验
  `is_running_icon()`；没停住就打印 WARNING，不再无条件报「已暂停」。
- **F5 打轴时暂停也只有一个控制点（2026-11-09 对齐 F6）**：`_pause_after_mark()`
  只置 `manual_pause` 事件（部署中则只登记），不再在热键线程直接 `pause()` +
  单独前置 Excel。暂停/开 Excel 全交给主线程 `_manual_hold()`（它已经实现
  「先暂停（is_running_icon 判断，已暂停就不再按）→ 打开/前置 Excel → 等 F6」）。
  旧代码热键线程直接触摸注入，游戏窗口不在前台时被 UIPI 丢弃，F5 打轴 pause
  失败、游戏仍在运行（2026-11-09 15:05 轮）。`_manual_hold()` 里 `pause()` 前
  也先 `_focus_game()` 拉回前台，保证注入命中。

### 4.5 进子弹：点固定点，不用旗标找「最右卡」

```python
DEPLOY_CARD_RATIO = (15 / 16, 9 / 10)   # (0.9375, 0.900)
```

待部署卡行右对齐，最右那张一直落在这里。实机校验（8 张卡）：
最右卡头像框 `[1192.8, 630.2, 60.3, 60.3]`（1280 空间），固定点 `(1200, 648)` 在框内。

**为什么不再找「最右卡」**：卡片被选中时旗标消失，旗标检测会退到「右数第二张」，
点下去把选中切走——1020 帧的装置技能就是这么废的。只有固定点点不出子弹时，
才退回 `_click_rightmost_deploy_card()` 的旗标检测。

### 4.6 部署：落点用 side，朝向从落点拖一次，成败只看卡消耗

- 落点：`action.view_side`（prts-plus 约定，实机 30/150/241/1020/1111 帧一直用它）。
  `action.view_front` 是干员**真正站的位置**，用于点击已部署干员，不当落点。
- **松手后游戏会退出子弹时间并弹出「选择朝向」四个金色箭头**，所以
  `bullet != True` 是**放置成功的正常表现**，绝不能当失败判据
  （旧代码就是这条导致 1110 帧芬被判失败 → 卡在朝向界面 → 后面克洛丝进不了子弹）。
- 朝向：`_drag_direction_checked(tile, action)` **只拖一次，锚点就是轴给的落点，
  不重试、不换 anchor**（用户明确要求「严格按轴」）。
- 成败唯一判据：`_wait_target_card_consumed()`，要求连续 3 次 `locate_avatar`
  都认不出才算消失（单次认不出是常事，30 帧那次就是单次误判成成功）。
- 卡还在 → `_save_deploy_fail()` 存截图 + `_cancel_pending_deploy()` 点掉
  「点击取消」红叉（`(0.636, 0.045)`），否则界面会污染后面所有点击。

### 4.7 帧号归零守卫

`RESET_AFTER_OUT_OF_BATTLE_S = 3.0`。HUD 连续消失 30 帧置 `_out_of_battle`，
之后 HUD 回来时：间隔 ≥ 3s 才 `arm(0)` 归零，否则 `resync()` 保留帧号并打印
`HUD 短暂丢失 x.xs，保留帧号 N`。**部署视角会遮住 HUD 一秒左右，不能归零。**

**退出关卡自动 stop（2026-11-09）**：run 会话期间控制台有个 `battle-watcher`
守护线程（`axis_console._battle_watcher_loop`，0.5s 一查）：先见到
`counter.in_battle`（实时 HUD，**不能用 `armed`**——编队界面是上一局残留的
True），之后 `counter.out_of_battle_s() >= 3.0` 就打印
`检测到已退出关卡…自动结束本次 run` 并走 `stop()` 路径（轴在跑→`request_stop`
由 run 线程收尾；F6 待命→直接 `_end_run_session`）。footer 状态写
`out_of_battle`（`_auto_stop_reason` 覆盖 `stopped`）。没进过战斗（还没进图/
加载中）不会误触发；加载超 3 秒也不会——判“退出”前必须先见过实时 HUD。

### 4.8 其它

- `showframe` 子进程带父进程 PID，父进程一死窗口 0.2s 内自关。
- `cv2.imwrite` 在 Windows 上遇中文路径**静默返回 False**，一律用
  `cv2.imencode(...)[1].tofile(path)`。
- `update` 找不到 git 时依次查 PATH → `C:\Program Files\Git` →
  `C:\Program Files\WorkBuddy\resources\vendor\PortableGit` → `~/.workbuddy/binaries/PortableGit/versions/*`。
- `_save_deploy_fail` 文件名做了 ASCII 化（中文会被换成 `_`）。

### 4.9 开局暂停：倍速按钮「纯白像素」出现就发一次 Space，不确认（2026-11-09 定稿）

`pause_by_key(wait_armed=10.0)`：**AFA 自动开局暂停的精确复刻**。AFA 的
`game_monitor.ahk::_PauseWaitTick` 用 `SafePixelSearch(倍速按钮区域, 0xffffff,
容差10)` 检测倍速按钮区域（`SpeedButtonPositionColor` = 0.845~0.8807,
0.0713~0.087，即 1920×1080 下 x1622~1691, y77~94）的**纯白像素**，一命中就
`SendDown(pauseBattle=Space)` + `USleep(50)` + `SendUp`，**只发一次、不确认**。

WAA 对应：`buttons.speed_white_pixel(gray)` 在 `SPEED_WHITE_ROI`(1622,77,1691,94)
找亮度 ≥ 245（0xffffff 容差10）的像素 → 命中就 `_tap_space()` 发一次 Space →
置 `paused=True` 直接返回。

**关键：必须用「纯白像素」这个精确信号，不能用 speed_drawn**。speed_drawn 用
相对亮度阈值，在加载/intro 阶段（画面偏暗、只有相对亮块）就误判成 True，
导致 Space 发早被吞（2026-11-09 14:47 轮实测：speed_drawn t=12.96 就=1、但游戏
t=13.76 才开始回费，Space 白按、游戏跑到 30 帧由 pause_at 兜底）。纯白像素是
倍速按钮白色文字/数字**真正画出来**的时刻，比费用条 armed 早、又不在加载阶段
误判——这才是 AFA 快的根源。

风险与兜底：Space 万一仍被吞，第一个 pause_at 兜底真正暂停（等同旧版开局暂停
失败）。用户明确接受“追平 AFA、接受小概率漏帧”。

历史翻车回顾（避免再踩）：06:39/070907 硬按 Esc 被吞跑 39 帧；06:16 Esc 停住后
被 pause_immediate 点开；14:29 “持续发 Esc”读数跑/停反复死循环；14:47 用
speed_drawn（相对亮度）发 Space 太早被吞。桩测试 test_pause_action.FakePauseByKey：
白像素出现 → 按 1 次 Space 返回 True；白像素不来 → 按 0 次。

**“开始前暂停”开启时开局保持暂停、不 resume（2026-11-09 定稿）**：`pause_at`
在 `self.resume()` 之前**先消费 `manual_pause`**（调 `_manual_hold`）。旧代码先
resume 把游戏点开、下一拍才在 while 里发现 manual_pause 又去 `_manual_hold`
暂停一次，造成“恢复暂停之后又再次暂停”的抖动。开局暂停后应当一直停着，
等用户 F6 恢复后才 resume 跑向目标帧。

**F6 重载只在轴运行中做“原地更新”（2026-11-09 定稿）**：`_manual_hold` 里的
`reload_pending_actions()`（禁止增删行）只在 `axis_running=True`（轴运行中暂停
改行）时调用。轴跑完后（`axis_running=False`）按 F6 走 `_f6_service_loop` →
`_manual_hold`（不 reload）→ `_resume_and_rerun`（`read_axis` 重读整个轴），此时
F5 打轴增行是合法的。旧代码无条件 reload，轴跑完后 F5 加行再 F6 会撞上
“操作行数变了”的 FatalReloadError，游戏卡在暂停只能 stop（2026-11-09 07:47 轮）。

**`_resume_and_rerun` 不提前 resume（2026-11-09 定稿）**：旧代码在重读轴、起 run
线程**之前**就 `executor.resume()`，游戏立刻从「结束后暂停」的冻结帧（如 1111）
空跑，帧号涨过 F5 刚记的帧号，导致新写的行全被“已过帧”跳过（2026-11-09 08:00
轮：新加 1111/1112 两行全没执行）。现在**不在 _resume_and_rerun 里 resume**，
交给 run 线程自己——它的第一个动作经 `pause_at` 判断：已暂停且就在目标帧则
直接执行（不 resume），离目标还远才 resume 跑过去。

**F6 重读轴后同步 `reporter.axis`（2026-11-09 定稿）**：`_resume_and_rerun` 里
`read_axis` 换新 axis 对象后，除了 `self.axis` / `self.executor.axis`，还要同步
`self.reporter.axis = axis`。否则 reporter 内部还是旧长度的 `axis.actions`，新加
行的 index 越界（`IndexError index=14`），序号/运行结果都写不上（08:23 轮）。

**Excel 前置返回真实结果 + 前台锁兜底（2026-11-09 定稿）**：`bring_to_front` 旧
代码 finally 里无条件 set `_front_done`，即使 `SetForegroundWindow` 失败也返回 True，
调用方打印「Excel 已前置」的假成功。现在用 `_front_ok` 记录真实结果，并在
SetForegroundWindow 被前台锁挡住时用 AttachThreadInput 附到当前前台线程再抢一次
（对齐 axis_console._focus_window）。

### 4.10 逻辑帧时钟：按暂停键状态积分（2026-11-25）

新增 `waa/core/pause_icon.py`（暂停键识别）+ `waa/core/logic_clock.py`
（积分与抓屏线程），控制台命令 `logic start|stop|status|reset [帧号]|dump [n]`；
独立探针 `tools/logic_probe.py` 不跑轴也能直接看暂停键帧号。
不读费用条、不读内存、不注入、不按键，只做画面识别（暂停键 + 倍速键）+ 时长积分。

- 每帧只裁暂停键 ROI（1920×1080 下 `(1770,40)-(1860,120)`，归一化 90×80 灰度），
  全屏帧不复制、不落盘；环形缓存只留最近 240 帧的元数据。
- **时间基准是抓屏帧自带的 `timespan`（100ns 单位，实测 166980 tick ≈ 60fps）**，
  不是识别完成时的系统时间。识别只决定这一帧算不算。
- 只有当前帧是运行态才把 `delta_t` 加进 `accumulated_game_time`；暂停/未知不加，
  但帧间隔照常推进（否则恢复时会重复计一段）。每跨过 1/30s 加 1 帧，余数保留。
  周期用精确 `1.0/30`，不要写成 33.333ms（会每帧多 0.000333ms，30 秒漂 0.3ms）。
- **图标映射按实机，别按字面翻**：两根竖条 = 运行中（按钮提示“点我暂停”），
  单个三角 = 已暂停。游戏画的是“点下去会发生什么”；`archive/bar_shots/_startup_check.png`
  是 PAUSE 画面、右上角就是三角，`executor.is_running_icon()` 也一直是这个映射。
  把三角当运行会让整个计时反过来。
- 识别是模板匹配（`TM_CCOEFF_NORMED`，阈值 0.82）+ 连通块几何兜底。模板从实机
  画面自动学习（几何判出结果时把紧致字形存下来），不预置手画素材。几何带绝对
  亮度下限 140 和三角填充率 0.40~0.70：实测“行动结束”界面右上角一段灰色渐变
  会被相对阈值切成 60×45 的块，以前会误判成三角。
- **抓屏更新间隔要显式设 1ms**：WGC 默认设置下约 5% 的 60fps 呈现会被合并成
  33.4ms（实测 4.35s/240 帧：226×16.7 + 13×33.4 = 54.9fps）；`minimum_update_interval=1`
  后同一画面 4.04s/240 帧：237×16.7 + 1×33.4 + 1×50.1 = 59.1fps。默认已设 1ms，
  等效不限频。别设 16ms（会退回合并状态）或 33ms（直接 26fps）。
- 完全相同的 ROI 跳过识别（省 CPU），但时间照常积分；逐帧写
  `out/logic_frames_YYYYMMDD_HHMMSS.csv`（idx/t_s/delta_ms/state/speed/bullet/
  period_ms/score/dup/acc_ms/logic_frame/game_ms/note），控制台只打印状态切换、
  倍速切换、丢帧和未知状态，`logic dump n` 看最近 n 帧（每行带 1X/2X/子弹）。
- **倍速/子弹时间已算**：同一帧顺手裁倍速键 ROI（`SPEED_ROI`），用
  `buttons.read_speed_roi` 判 1X/2X/`>>>`；周期 = **1/30 × (1 | 0.5 | 5)**，
  即 33.3333 / 16.6667 / 166.6667ms。依据 NGA tid=23640215 的结论：游戏用
  Unity FixedUpdate，`fixedDeltaTime = 1/30`；费用累加器里的 `69905/2^21`
  只是 WAA 为整数运算取的 Q21 近似（2^21/30 = 69905.07 → 69905），
  **不是游戏帧长**，不要拿它当周期（每帧只差 31.8ns，但概念要对）。
  实测 2X：3.072s 记 184 帧（59.9 帧/秒），与 WAA 费用条帧号一致；1X 与子弹
  分别有离线用例（1s -> 30 / 60 / 6 帧）。
- **暂停/恢复切换默认半帧分摊**（2026-11-29，用户要求默认开）：切换发生在两帧
  之间时，把这段 dt 对半（一半给旧状态、一半给新状态），最坏归属误差从一整帧
  降到半帧（60fps 下 16.7→8.3ms；2X 下 1→0.5 逻辑帧）。UNKNOWN 边界不猜；
  间隔 >100ms 视为抓屏卡顿也不猜。`logic split on|off` 或探针 `--no-split`
  可切回严格规则（当前帧状态决定整段）。
- 实机运行态的双竖条是**斜的平行四边形**，填充率只有 0.64；几何门槛已从
  0.70 放到 0.55，并用 `_pause_running_roi.png` 锁进回归。
- 已知边界：暂停/恢复切换的误差上限——半帧分摊下约半个“交付帧”（60fps 下
  约 8ms，2X 约 0.5 逻辑帧）；UNKNOWN 边界和 >100ms 的卡顿不分摊，仍是整帧
  上限。交付间隔 60fps 下约 99% 是 16.7ms，偶发 33~50ms。识别耗时（约 50µs）
  不计入，时间戳用的是帧的 Present time。游戏处理暂停本身还要等下一个逻辑帧，
  图标只能在那之后翻面，这是游戏响应、不是采样误差。帧间隔 >150ms 照整段积分
  并打印丢帧（抓屏卡顿无法判断中间是否暂停过）；状态未知（加载/切界面/部署视角
  遮住 HUD）期间不计时，`status` 里的“未识别”秒数就是这段。
- 对外接口：`worker.clock.logic_frame_count`、`worker.clock.accumulated_game_time`
  （ms 余数）、`worker.clock.snapshot()`（含 running/paused/unknown 时长、帧数、
  丢帧数、渲染 fps），可直接接技力仿真。

### 4.11 进图尽早暂停：必须管理员 + 按住 8ms（2026-11-29）

`tools/quick_pause.py` + `quick_pause.bat`。不跑轴，只在进图时按一次键
（默认 Esc，按住 50ms；`--key space` 可换）并报告落在第几帧。

**两条硬结论（踩过很久，别再重试）**

1. **必须管理员运行**。游戏一般以管理员身份启动，Windows 的 UIPI 会把非
   管理员进程发出的 `SendInput` 直接丢掉：表现为条一直涨、一直报"没停住"，
   跟按住时长、焦点、识别都无关。诊断方式：`OpenProcess(PROCESS_QUERY_
   INFORMATION)` 对游戏 pid 返回"拒绝访问"就说明它的完整性级别更高。
   `quick_pause.py` 会在启动时检查 `IsUserAnAdmin()` 并尝试 `runas` 重启；
   UAC 被策略关掉时只能手动开管理员终端。
2. **按住时长不是瓶颈**。2026-11-29 14:28 实测（游戏中运行态）：4/6/8/10/
   12/20/30/40/50ms 全部 6/6 成功；翻面时间稳定在 37~43ms（约 1.2 逻辑帧），
   与按住时长无关——游戏响应的是 `key_down`。代码默认按住 **50ms**
   （`--press-ms`）：进图期游戏只有 20~25fps，太短的按键可能整个落在两帧
   之间被漏掉。`tools/test_hold_time.py` 可复测。

**触发方式（2026-11-30 起，见 4.18）**

- 默认 `--trigger speed`：认出暂停键（A）后盯倍速键，单帧从暗跳成纯白
  （开局帧 S）就按。
- `--trigger predict --delay 1.65`：A 之后固定 1.65s 按，不看倍速键。
  不做补偿是用户明确选择的取舍。
- cap / bar 触发、`--fallback`、`--hold` 已于 2026-11-30 删除。

**落点的物理下限**

费用显示 `0/30` 的时间里有两段：开局帧 S 之前是**未开局**（游戏没在跑，
按键会被丢弃）；S 那一帧本身也是 `0/30`，但游戏已经在跑。看到 S 再按，
落点取决于抓帧 + 识别 + 按键生效（37~43ms）的总延迟。实测 0~4。

### 4.12 暂停键模板已预置（2026-11-29）

`waa/templates/pause_icon/{running,paused}.png`，由
`tools/build_pause_templates.py` 从 `archive/bar_shots/` 的实机截图生成
（自检 `tpl 1.000`）。暂停键是固定 UI，所有账号一样，不需要每次现学。
加载后第一段进关就能走 `tpl/tpl+`，不必等冷启动几何（几何保留作兜底：
换 UI 缩放/图标样式时用）。

### 4.13 A→S 是固定的（2026-11-30 重写结论；原标题“A→B 不是固定的”作废）

**结论（2026-11-30）**：A（画面跳亮，暂停键同时出现）到开局帧 S（倍速键
跳亮）的间隔**基本固定**：5 段录像 24 次进关，23 次在 1650~1700ms，1 次
1733ms，最大差约 1.5~2.5 个逻辑帧。

下面 11-29 的“不固定”结论**是错的**，原因是 B 量错了：B 定义为“条宽第一次
出现 5px”，但 HUD 淡入期费用条会被读出假的 5px。#2（266ms）和 #6（316ms）
那两段的 B 落在淡入期，倍速键还没变白、条帽也还是暗的；按真 S 算，这两段是
1667ms 和 1683ms。`tools/measure_ab.py` 的 B 仍是这个会被骗的口径，没有改，
用它的结果要注意。以下证据保留作历史记录。

**原结论（2026-11-29，已作废）**：A（暂停键出现）和 B（费用条开始动）都是可靠的硬信号，但两者之间
的间隔**不固定**，同一关卡不同局也不同（0.27s ~ 1.80s）。固定 `--delay` 只在
A→B 恰好等于该值的局能命中。

**证据 1：量法（`tools/measure_ab.py`）**

逐帧从录像里独立量 A（暂停键第一次判 RUNNING）和 B（费用条第一次出现 5px）：

    16-11-14  5 段   B-A = 106,106,104,103,104 帧   跨度 3 帧
    17-21-15  7 段   B-A = 105,108,106,105,108,106,107 帧   跨度 3 帧

这两段录像里 A→B 很稳（3 帧 = 各自 ±1 帧采样误差）。**但不能据此说它固定**。

**证据 2：同一关卡就不固定（10-44-03，全是 1-7）**

    段   A时整屏mean  B时整屏mean   A→B
    #1      45.6         78.5       1700ms
    #2      46.8         65.5        266ms
    #3      44.8         82.5       1800ms
    #4      45.0         82.2       1800ms
    #5      44.8         80.9       1750ms
    #6      44.2         66.6        316ms

- A 那一帧：整屏 mean 32.2 → 46.8，暂停键分数 0.24 → 0.94，单帧跳变。
- B 那一帧：条宽第一次出现 5px。两者都核对过画面（`out/_ab_e1.png`、
  `out/_ab_e2.png`），没有误判。
- 差别在中间这一段：**从黑场淡入到游戏真正开始跑，耗时每局不同**。慢的 1.8s，
  快的 0.27s。第 1 段逐帧看过：11.95 只有 OPERATION 卡，12.10 地图和暂停键
  同时出现，卡盖到 13.2，13.68 条才动。

**推论（解释所有历史现象）**

- A→B = 1.75~1.80 的局：`delay 1.65` 按在游戏开始之前 → 键被吞 → 报“没停住”。
- A→B = 0.27 的局：`delay 1.65` 晚了 1.35s → 落点 40+ 帧。
- 只有 A→B ≈ 1.65 的局才落 0~2 帧。之前“换个关卡就不稳”“有时被吞有时晚很多”
  都是这一个原因，不是键被游戏吞、也不是识别错。

**输入延迟：我们这侧的 8ms 已消除（2026-11-29 20:05）**

按键延迟分三段：我们这侧的唤醒精度、系统输入队列、游戏自己的帧轮询 + 逻辑帧
边界。第三节改不了，第一节有实测的浪费：

    默认 threading.Timer        误差 均值 +8.3ms  最大 +10.4  极差 4.1
    timeBeginPeriod(1) + 忙等   误差 均值 +0.3ms  最大  +1.0  极差 0.8

已改：`_boost_timing()` 在启动时调 `timeBeginPeriod(1)` 并把进程提到
HIGH_PRIORITY_CLASS；`_wait_until()` 先 sleep 到目标前 1.5ms 再忙等；定时器
从 `threading.Timer` 换成普通线程（Timer 本身也按 15.6ms 粒度）。

**注意**：按键因此比改动前早约 8ms，之前标定好的 `--delay` 会偏早，
需要把 delay 加回 ~0.008（或重新跑一次看"下一局建议"）。

**`--hold` 实测结论：PC 版无效（2026-11-29 18:53）**

实机验证：在 B（费用条开始动）之前按 Esc 或按住不放，游戏都不响应——PC 版把
这期间的按键直接丢弃，不会像 Android 版那样在场景切换时把"持续按下的键"当成
新的 keyDown。所以模拟器宏那套"按住跨越边界"在 PC 上不成立。

推论（也是落点的物理下限）：

1. 游戏只在 B 之后才接受暂停输入；
2. 想按必须**先看到 B**，而看到 B 至少要晚 1 帧（抓帧 + 识别）；
3. 按键从发出到游戏处理还要 1~2 个逻辑帧（实测 37~43ms）。

所以落点下限是 **2 帧**（1X，33.3ms/帧），想拿 0~1 只能靠每关标定的 delay 赌
A→B 稳定；`--hold` 保留在代码里但不要用。

**`--hold`：按住等翻面（模仿模拟器宏，2026-11-29 18:50）**

模拟器版的做法是死循环“按 Back 1 秒 / 松 1 秒”，不看画面；靠**键一直按着**跨越
加载→运行的边界，游戏开始接收输入时把这个持续按下的键当成新的 keyDown，于是
立刻暂停；人看到 PAUSE 后松手停止宏。

`--hold` 把它搬到 PC：

- A（暂停键出现）确认时发 `key_down` 不松 → 状态 `HOLD`
- 每帧只做一件事：图标翻成 PAUSED 就立刻 `key_up` 并进 REPORT 读落点
- 按 3 秒还没翻 → `key_up`，报“没停住”（说明 PC 版把 keyDown 在不可响应期
  就消费掉了，此路不通）
- 任何退出路径（Ctrl+C / 异常 / 超时）都强制 `key_up`，不留按住的键

优点：完全不预测 B，A→B 在 0.27~1.80 之间怎么变都不影响；落点理论上就是
“游戏能响应的第一帧”（0~1）。是否生效**只能实机验证**。

**cap 判据也修了（2026-11-29 18:25）**

原来 cap 用 `phase 0→1` 判起点，HUD 淡入期 measure_bar 会把半透明卡片读成
136~143 的假宽度（phase 23~25），假宽度掉到 5 时被当成起点，实测把落点打到
23 帧。现在改成**条帽亮度相对 20 帧前基线的涨幅 >= 12 且条宽 <= 40**：

- 必须用相对值：各关卡空槽 cap_diff 差很多（实测 -20.7 / -7.6 / +9），
  绝对阈值必漏；真起点涨幅 +20~+32。
- 四段录像 19 次进关：`10-44-03 [0,0,0,0,2,2]`、`16-11-14 [1,1,1,1,2]`、
  `17-21-15 [1,1,1,1,1,1,1]`、`13-53-17 [2]`，全部命中，最大 2 帧。
  录像里不含按键延迟，实机再加 1~2 帧。

**所以别再用固定 delay 当主方案**

- 要稳：`--trigger cap`（看条帽 0→1 就按），落点 2，与 A→B 无关。
- 要 0~1 帧：只能在 A 之后加“一旦看到条帽亮就立刻按”的兜底（2026-11-29 曾被
  要求移除）。有兜底时,A→B 短的局不会晚 1.3 秒,A→B 长的局仍按 delay。

**A 的时间戳也别再用 `perf_counter`**

`quick_pause` 原先用 `time.perf_counter()`（处理到这一帧的时刻）当 A，比画面真实
呈现晚一个回调延迟（进图期 10~100ms 且抖动），会 1:1 带到按键。已改：
`CaptureStream.latest_ts()` 暴露帧自带 `timespan`，目标按键墙钟 = `t0 + A + delay`；
按键用 `threading.Timer` 定到目标时刻，不再等下一帧到达；`note_press()` 同步把
状态推进到 REPORT，否则读不到落点。

**A 的量化误差（改不掉）**

A 只能落在“图标第一次被采到”那一帧，误差 = 抓帧间隔。用录像 stride 抽样模拟：
30fps→0.5 逻辑帧、20fps→1.0 逻辑帧、15fps→1.5 逻辑帧。

### 4.14 倍速键识别（1X / 2X / 子弹）2026-11-29

`waa/core/speed_icon.py`，用法与暂停键一致：每帧只裁右上角 `SPEED_ROI`
（1920 下 100×105），模板匹配为主。

- 预置模板 `waa/templates/speed_icon/{speed_1x,speed_2x}.png`，由
  `tools/build_speed_templates.py` 从 `archive/bar_shots/_speed_{1,2}x_roi.png`
  生成（取"数字+叉"整块，含 1 与 2 的字宽差异）。
- 区分度：1X 素材对 1X 模板 1.000、对 2X 模板 0.657；反向 0.666/1.000。
  阈值 0.85，两边余量 >0.15。
- `classify_boosted()` 先做 p5~p95 归一化，HUD 淡入期也能认：实测 17-21-15
  的 A 那一帧（7.500s）就识别为 1X，分数 0.85→0.98。
- **几何兜底默认关闭**。`buttons.read_speed_roi` 在暗的淡入画面里会把噪点
  凑成数字，实测在 16-11-14 的淡入段报出不存在的 2X（分数 0.00）。需要时
  显式传 `allow_geom=True`，它带 `p95 >= 120` 的亮度门控。
- `logic_clock` 已改为模板优先：模板认不出时只采纳"确实画出了 >>> 的子弹
  时间"，其余情况沿用上一次值，避免淡入期把周期从 1/30 误切到 1/60。

工具：`tools/speed_probe.py`（实机看 1X/2X，`--save` 存 ROI 图）、
`tools/test_speed_icon.py`（13 项，含纯色/噪声/黑屏负样本、淡入期、录像、
模板存盘往返）。

### 4.16 固定窗口搜索 + 掩码形状判据（2026-11-29）

用户指出两点，都改进了算法：

**1. 按钮位置固定，不该每帧全 ROI 扫描**

实测每帧最佳匹配位置都落在同一处（90×80 ROI 里 (12,18)）。现在把锚点
（字形中心）和模板一起存进 `anchors.json`，运行时只搜锚点 ±2px；没有
anchors.json 的旧模板才用 10px 兜底窗口。换 UI 缩放要重新生成模板，
不做运行时全图回退。

   暂停键 205µs → 116µs/帧
   倍速键 421µs → 241µs/帧

**2. 白色字形不透明、黑底半透明**

所以背景（地图网格）会透过黑底把灰度相关拉低到 0.75 左右，但字形形状不变。
低分兜底从"列投影数竖柱"改成**二值掩码的 IoU**：

- ROI 与模板都按 `中位数 + 0.5×(最大−中位数)` 二值化
- 只在锚点 ±2px 内比，取 IoU
- 实测：图标出现前 0.00，运行态 0.85+，暗淡入期 0.55，三角对竖条模板 0.40
- 门槛 0.45，且**只用于 RUNNING**：双竖条中间有完整凹槽，形状很硬；而
  三角和椭圆亮斑几何上极像（椭圆对三角模板 IoU 0.64 > 门槛），所以
  PAUSED 仍然只认模板 0.82，宁可不认

改完 A 一帧没变（7.500 / 11.117 / 7.483 / 11.983），负样本（纯色/渐变/
椭圆/高斯亮斑/噪声）全部 UNKNOWN，PAUSED 误判从 7 降到 3。

### 4.17 录像回放落点判读：已回退（2026-11-29）

这里曾尝试把 0/30 与 1/30 从 `classify_frame()` 的**绝对条帽阈值**
（`CAP_DARK=5`）改成"相对开局前基线是否爬升"，并顺带改了回放读帧时机、
汇总排序。用户明确要求：**不要改已定好的 1/30 判断逻辑**（0/30=条帽暗，
1/30=条帽亮）。以上改动已全部撤销，`tools/quick_pause.py` 恢复为
deepseek 定好的版本：

- `read_landing()` 仍直接返回 `classify_frame(gray).phase`；
- 回放仍等下一帧才读落点（不做按键瞬间同帧读）；
- 汇总仍按 `sorted()` 打印；
- 没有 `LANDING_CAP_RISE` / `_capdiffs` / `_cap_baseline` / `_press_and_report`。

默认 delay 仍是 1.65，未改。后续如需讨论回放全 1 的问题，先问用户，
不要再直接改判据。

### 4.18 开局帧 S = 倍速键跳亮；quick_pause 默认改用它（2026-11-30）

名词（A、S、未开局、条帽亮、落点）以根目录 `GLOSSARY.md` 为准。

**信号顺序**（3 段录像逐帧量，以倍速键变白那一帧为 0，单位是 60fps 录像帧）：

    暂停键变亮   0~1
    条帽亮       0~3
    条宽 5px     3~7

倍速键是最早的。S 那一帧它的最亮像素单帧从 128~185 跳到 255。用户的判断是：
S 时游戏已经在跑（第 0 帧，费用 0/30）。

**11-29 笔记里“AFA 的倍速白像素比费用开跑晚 1~3 帧”作废**：当时是拿它跟
5px 比，其实它比 5px 早，就是开局第 0 帧。

**判据用跳变，不照搬 AFA**：AFA 只看“区域里有没有 ≥245 的像素”，录像里有
6 次误触发（前一帧已是 214~242，费用条之后不动）。现在要求前一帧 < 200、
这一帧 ≥ 245（`SPEED_DARK_MAX` / `SPEED_WHITE_MIN`），录像真开局全部满足，
误触发全部排除。`executor.pause_by_key()`（跑轴进图用）仍是 AFA 的绝对阈值，
**这次没改**，以后单独决定。

**A 只当闸门**：认出暂停键（连续 2 帧 RUNNING）之后才开始盯倍速键，防止在
菜单里看到倍速键变亮就按 Esc（菜单里 Esc 是返回）。A 之后 3s（`GIVE_UP_S`）
没等到 S 就报“超时：没等到开局帧”，不补按、不兜底。A 认晚了（倍速键已经是
白的）也走超时。

**日志**：`out/quick_pause_log.csv` 末尾新增 `a_to_s` 列（只有 speed 模式有值），
攒实机数据，用来判断 predict 的 delay 该定多少。旧行这一列为空。

**录像回放（`--video`，speed 触发）**：10-44-03 6 段、16-11-14 5 段、
17-21-15 7 段、13-53-17 1 段，全部在 S 那一帧触发，A->S 1.650~1.700s，
无误触发。“预计落点”仍按 4.17 的绝对阈值口径读，17-21-15 全 1 的原因是这关
开局前条帽本身就偏亮（cap_diff 8~12 > 5），判据未动。

10-11-53 是 1280×800（16:10）录像：暂停键识别分只有 0.04~0.24，A 永远认
不出，所以 0 段。这是已知的 16:10 暂停键 ROI 问题，不是 speed 触发引入的。

**删除**：cap / bar 触发、`--fallback`、`--hold`（4.13 里 `--hold` 已证实
PC 无效）。测试：`tools/test_quick_pause_speed.py`（27 项）。

### 4.19 实机 speed / predict 结果 + 精确定时修复（2026-11-30）

**实机（同一关卡）**：

    speed（A 后 1.753~1.770 看到 S 才按）  4 局全部 2/30
    predict 按下 1.720                     1/30
    predict 按下 1.686~1.687               1 局 1/30，2 局被吞
    predict 按下 1.653~1.670               9 局全部被吞

- 实机 A->S 是 1.753~1.770s，比录像（1.65~1.70）长约 70ms，但 4 局之间只差
  17ms。原因未查清（关卡不同，或实机与录像的时间基准不同）。
- 2/30 是“看到 S 再按”的延迟下限（抓屏 + 识别 + 按键生效 37~43ms）。
- **这一关 0/30 一次都没出现**：早了被吞，刚赶上就是 1/30。11-29 记到的 0
  可能是条帽在 1/30 时仍偏暗、被绝对阈值读成 0（未核实）。
- 1/30 窗口约 A 后 1.69~1.74s（下沿 ~1.687 已测出，上沿没测）。默认 1.65
  在这一关不可用。

**精确定时修复**：上面 predict 的按下时刻全是画面帧时刻（如 A=9.317 + 1.71
应为 11.027，实际 11.037），说明一直是主循环收到下一帧时抢先按的，11-29 加的
精确定时器从没起作用。原因：帧时间用“第一帧对齐”换算，把第一帧的抓屏延迟
（几十毫秒、每次不同）当成固定偏移加到所有帧上，定时器目标因此偏晚。

实测 WGC 帧时间戳（`frame.timespan`）和 `time.perf_counter()` 是同一个时钟
（QPC，perf - ts 在 -4~30ms）。已改：

- `frame_clock()`：直接用 `ts - t0`；时间戳缺失或与 perf 差超过 1s 时退回
  “拿到这一帧的时刻”。日志里 A、S 的绝对时间会前移几十毫秒，差值不变。
- 实机 predict 只由定时器按，`feed()` 的 WAIT 在非录像模式下不按；
  `--dry-run` 也走定时器（只是不真按）。录像回放不变。
- 测试补到 37 项。**待实机确认**：日志 gap 列应正好等于 delay。

**修完后实机（delay 1.72，5 局）**：gap 全部正好 1.720（定时器已接管），
但落点 2,1,2,2,2，比修之前那 1 局（1/30）还晚。原因未查清，于是加了两项
**只记录、不影响按键**的诊断：

- predict 也记录开局帧 S：A 确认后，WAIT 和 REPORT 期间继续盯倍速键，
  跳亮就记下（`_watch_start`）。`a_to_s` 列 predict 也有值了。实机 REPORT
  要等 0.45s，按键后出现的 S 也能记到；录像回放按 4.17 下一帧就读落点，
  S 晚于按键 1 帧以上时记不到（显示 `-`），不影响实机。
- 记录真正发出 key_down 的时刻：`press_once()` 返回按下前的
  `perf_counter`，换到本局时间轴记进新列 `t_keydown`。控制台会打印“比记账的
  按下时刻晚多少 ms”和“按键比开局帧 S 早/晚多少 ms”。

csv 只在新建时写表头，旧表头里没有 `a_to_s`、`t_keydown`，按列序对应。
测试补到 42 项。

**按键相对开局帧的窗口（实机 19 局 predict，delay 1.72/1.70/1.68，同一关）**：
定时器只晚 1.7~3.3ms。按“真正按键 - S”分：

    -88 ~ -68 ms   7 局全部被吞（-68.3 被吞）
    -67 ~ -34 ms   6 局全部 1/30（-66.7 已停住）
    -31 ms         4 局：1,2,2,1
    -15 ~ +2 ms    4 局全部 2/30

- 1/30 窗口约是 S 前 67~32ms，宽约 35ms（≈ 一个逻辑帧）；0/30 一次都没有。
- 同一会话 A->S 在 1.720~1.787s 之间（20 局：1.720×2、1.737×5、1.753×7、
  1.770×5、1.787×1），跨度约 67ms，比窗口宽。所以固定 delay 不可能每局都
  落在 1/30，delay 往前挪就开始被吞。
- 1.72 这 8 局没有被吞（按键在 S 前 31ms 到 S 后 2ms），2 局 1/30、6 局 2/30；
  按上面的分布，A->S 要到 ~1.79s 才会被吞，本会话只见过 1.787 一次。

**A 认晚会让 predict 停晚（21:06 之后 4 局）**：暂停键模板分掉到 0.5 左右
（疑似换了关卡、背景透过半透明黑底），改由掩码兜底认，其中两局图标出现那帧
分数 0.20→0.70 却判 UNKNOWN，晚 1 帧才确认。A 记晚 → A->S 看起来变短
（1.686~1.720）→ A+1.72 按在 S 之后 → 落点 2/3。

为评估“用画面跳亮定 A”，轨迹每帧多记 `m`（整屏平均亮度）和 `d`（与上一帧的
平均绝对差，每 8 像素取样），只记录、不参与判定。录像 24 次跳升帧：
亮度 +7.6~+21.9；帧间差跳升帧 8.8~22.9，前 1s 最大 1.9~4.5。最弱的是
17-21-15（8.8~10.5 对 3.7~4.5，余量约 2 倍）。帧间差在“地图与标题卡一样亮”
时才比亮度更有用，录像里没出现过这种关。

**实机（21:25~21:30，predict 1.72，13 局，看起来是两个关卡）**：
- 12 局有效：亮度跳升、帧间差跳升、暂停键分数抬升、认出 RUNNING **全在同一帧**，
  A 都是模板认的（0.82~0.90）。21:06 那种 0.5 分的情况没有复现。
- 实机标题卡是静止画面：跳升前帧间差 0.0~0.3，跳升帧 7.1~10.0，很干净；
  整屏亮度只涨 +6.2~+9.5（34.6→40.8），离门槛 6 很近，不如帧间差可靠。
- A 就在跳升帧上，A->S 仍是 1.720~1.770 → A->S 的抖动是真的（游戏侧或 S 的
  抓帧量化），不是 A 认错，换 A 判据救不了 predict。
- 落点：按键比 S 早 47.5ms 1 局 1/30；早约 30ms 4 局（1,2,1,2）；早约 15ms 和
  晚约 3.5ms 都是 2/30。与上面的窗口一致。
- 21:26:19 那局无效：画面已是战斗画面（m65）时才开始，没有跳升，读不到图标。

**还没修**：`_tune_next()` 先判“没有落点就返回”，被吞那局正好没有落点，所以
“被吞就退一档”永远走不到；落在 1/30 时它还会再提前 1 帧，把 delay 带进被吞区。
实机 --tune 就是这样从 1.71 一路调到 1.643 后一直被吞。

## 5. 当前已知问题（按优先级）

### 5.1 轴第 8 行 D4 是地图空洞（数据问题，不是代码）

`1-7` 地形（`.`=不可部署，`地`=地面，`台`=高台）：

```text
      2   3   4   5   6   7   8   9  10
F    .   台  台  台  地  地  地  地  地
E    .   台  地  地  地  台  台  台  台
D    .   地  地  .   地  地  地  地  地   ← D4 是洞
C    .   台  地  地  地  台  台  台  台
B    .   台  台  台  地  地  地  地  地
```

`技能 @1020 坐标 D4 备注 开启装置` 指向 `tile_forbidden`，那里什么都没有，
6 次三连点必然 bullet=False，E 也不可能生效。**要开装置得换格子。**

### 5.2 失败动作耗时约 2.8s（正常，别再压）

单次失败 = 点卡 0.4 + 拖卡 0.73 + DROP_WAIT 0.2 + 拖朝向 0.35 + 验卡 0.6 + 清场 0.18。
`CARD_CLICK_WAIT` / `DRAG_MIDDLE_WAIT` 各 0.4s 是拖拽稳定性余量，压了会出偶发失败。

### 5.3 技能 E 不生效时无法区分两种原因

`bullet=True` 且按 E 三次都不消失，可能是「没选中人」也可能是「技能没充好」，
程序读不到技能是否就绪。目前只能靠 `_target_tile_check` + 部署栈核对减少误判。

### 5.4 Excel COM

`excel_report.py` 14:35 之后的多轮日志里**没有再出现 `RPC_E_WRONG_THREAD`**，
轴结束时 Excel 正常前置。若复现，下一步是拆独立进程，不要在同一 apartment 里补。

### 5.5 没有发行流程

见 §9。

## 6. 用户明确约束（不要违反）

- 必须 `.venv\Scripts\python.exe`；必须管理员运行（注入需要）。
- 回费模型：`required=2^24`；`speed=559240 × 回费速度`；负费＝当前速度÷2；`EPS=167`。
- 子弹步进 `5 × 69905 / 2^21`，不要把 settle 减半。
- **严格不晚帧**：`landing > target` 宁可失败。
- **严格按轴**：不要自己加轴里没有的重试、备用锚点、额外保险动作。
- 进子弹点固定点 `(15/16, 9/10)`，不要回到「找最右卡」。
- `stop` 不前置游戏窗口；每次 `run` 要有独立日志。
- E1 表头「单位」；Excel 三页：作战记录 / 运行信息 / 地图示意。
- F5 加行不立即保存；「打轴时暂停」默认 TRUE。
- 运行时只用 `out/ArknightsGameResource`、`out/gamedata`，不依赖外面的 prts-plus/MAA 目录
  （这些参考项目已移入 `reference/`，运行时不读）。
- 不覆盖用户手改过的轴设置/字体/排序。
- 中文沟通、通俗解释；改代码前先说方案，小步改、边改边测。

## 7. 关键文件

```text
tools/axis_console.py       控制台、命令、自动进图、run 日志、stop、showframe
waa/core/executor.py        执行器：暂停/过帧/部署/技能/撤退/lead/F6/StopRequested
waa/core/run_log.py         每次 run 的 stdout/stderr tee 日志
waa/core/vision.py          头像/卡牌识别、磁盘缓存、rightmost、locate_avatar
waa/core/waa_counter.py     计数线程、按钮、回费事件、离开战斗判定
waa/core/pause_icon.py      暂停键图标识别（模板匹配 + 几何兜底/自动学习）
waa/core/logic_clock.py     逻辑帧积分器 + 只裁 ROI 的抓屏线程（logic 命令）
tools/logic_probe.py        独立测试：只看暂停键/倍速，打印逻辑帧/周期/余量/分数
waa/core/frame_counter.py   费用条状态机、开始界面检测
waa/core/buttons.py         running / bullet(>>>) / 1X2X 判定
waa/core/touch_input.py     CreateSyntheticPointerDevice 注入、tap/click/drag
waa/core/axis.py            读轴、地图投影、回费解析
waa/core/excel_report.py    Excel 面板、COM 线程
tools/frame_window.py       三行帧窗口（独立进程，随父进程退出）
axes/1-7test.xlsx           当前测试轴
TEST_CHECKLIST.md           全量测试清单（含快速验收集）
```

### 7.1 目录结构（2026-11-09 整理后）

```text
waa_console.bat        唯一入口（自提权）
waa/  tools/           运行时代码；tools 下只留入口 + 24 个 test_*.py
axes/                  轴文件（含测试用例）
out/                   运行数据与输出
  ArknightsGameResource/  gamedata/     地图/头像/角色表（update 命令下载）
  card_templates_v1.npz                 卡牌模板缓存（vision 读）
  bar_shots/ button_samples/ session_images/   回归夹具，test_* 直接读，不能删
  deploy_0_before.png                   test_avatar_flags 的夹具
  logs/                                 只留最近 10 份 run log
  archive/                              历史输出（bar_probe_* / 散装 png/txt / 旧日志）
reference/             开发期参考项目（MAA、prts-plus、AFC 源码、CBRP 源码等），运行时不读
archive/               归档：root_bats/（10 个调试 bat）、tools_archive/（115 个一次性脚本
                       + 41 个 *_admin.bat）、Arknightsframecomputer-1.1.2、resource_backup_20261101、
                       CostBarRulerPlus、docs/HANDOFF_PROMPT.md
```

⚠️ `waa/core/afc_counter.py` 依赖的 `Arknightsframecomputer-1.1.2` 已归档，该模块现在是
**死代码**（主入口不 import 它）。要再用 AFC 计数器，得把源码从 `archive/` 拿回来并改
`AFC_ROOT`。

## 8. 测试命令

```powershell
.venv\Scripts\python.exe -m py_compile tools\axis_console.py waa\core\executor.py waa\core\waa_counter.py waa\core\vision.py waa\core\run_log.py waa\core\excel_report.py
```

离线回归（2026-11-09 全部通过，共 15 项；2026-11-10 新增 3 项计帧回归）：

```powershell
foreach ($t in "test_console","test_inplace_report","test_deploy_f6","test_skill_flow",
               "test_action_retry","test_avatar_flags","test_frame_counter_state",
               "test_resolution","test_rate_action","test_rate_auto","test_blind_step",
               "synth_neg_test","test_map_live","test_status_composite","test_pause_action",
               "test_bar_adaptive","test_count_sequence","test_count_stall",
               "test_logic_clock") {
  .venv\Scripts\python.exe "tools\$t.py" | Select-String -Pattern "RESULT|结果|OK" | Select-Object -Last 1
}
```

计帧三项的口径（别只看 `RESULT`）：
- `test_bar_adaptive`：每个相位量出来的宽度必须等于 `FILL_WIDTHS`，亮背景 +120、低对比度都不能变；
- `test_count_sequence`：按顺序喂 3 圈截图，帧号必须每张 +1；
- `test_count_stall`：跳过 20 帧（抓屏卡顿）要原样补回；跳 72 帧（漏采超过一圈）必须报不可用而不是猜；游戏暂停 1.2s 不能误报。
- `test_logic_clock`（54 项）：数学部分看边界——短窗口暂停/恢复要累加、余数不能丢、
  重复帧照样推进时间、时间戳回退按 0、1X/2X/子弹周期 1/30 / 1/60 / 5/30、
  跨周期余数要带过去；识别部分必须识别实机 PAUSE 截图（三角），
  合成双竖条要判运行，灰色渐变/椭圆亮斑必须判未知；实机运行态双斜竖条（`archive/bar_shots/_pause_running_roi.png`，填充率 0.64）必须判运行。

实机验收按 `TEST_CHECKLIST.md` 的「0. 当前版本快速验收」。

## 9. 发行

现状（2026-11-09）：**已能打包**。`build_exe.bat` 一键产出 `release\WAA-v<版本>\` 和同名 zip，
双击 `WAA.exe` 即用（程序自己请求 UAC 提权），不要求目标机器装 Python。

已完成：
1. ✅ `requirements.txt`（根目录，12 条 pin）。实际依赖比最初预估多：
   `windows-capture`、`winrt-runtime` + 5 个 `winrt-Windows.*`，缺了抓屏/OCR 直接报错。
2. ✅ 版本号：`waa/__init__.py` 的 `__version__`（0.1.0）+ `VERSION_CHANNEL`（"预览版"），
   控制台横幅 + 每次 run 的日志头部都打印。
3. ✅ 路径分层：新增 `waa/paths.py`
   - `app_root()` 可写工作目录（打包后 = exe 同级目录；`out/`、`axes/` 都在这）
   - `bundle_root()` 只读随包资源（打包后 = `_internal`；`waa/resources`、`waa/templates`）
   改动点：`axis_console.py` / `run_axis.py` / `resources.py` / `vision.py` / `frame_counter.py`。
4. ✅ 打包：PyInstaller
   - `WAA.exe`（onedir + console）：主控制台
   - `WAA_frame.exe`（onefile + windowed）：悬浮帧窗，`axis_console` 在 frozen 模式下直接起它
   - `--add-data` 带上 `waa/resources`、`waa/templates`
   - exe **不设** requireAdministrator：`main()` 里 `_ensure_admin()` 检测非管理员后
     用 `ShellExecuteW("runas")` 重启自己，原进程退出。所以不需要 .bat 提权外壳

### 9.1 重新打包

```bat
build_exe.bat                    :: 普通包，用户首次 update 拉资源（需要 Git）
build_exe.bat --with-resources   :: 连地图/头像/角色表一起打（+330MB，用户不用装 Git）
```

`build_exe.bat` 只是纯 ASCII 的壳，真正逻辑在 `tools/build_release.py`。
**bat 里绝对不能写中文**：cmd 按 OEM 代码页解析 .bat，UTF-8 中文会让它拆错行，
报出 `'xxx' 不是内部或外部命令` 这种错（2026-11-09 踩过）。中文提示一律由 Python 打印。

构建流程：PyInstaller 输出到 `build/dist_<时间戳>/` → 逐文件覆盖到 `release/WAA-v<版本>/`
（版本号读 `waa/__init__.py`）→ 压同名 zip。
**不做「先删/挪走旧目录」**：那属于批量删除（1000+ 文件），会被安全策略拦下。
代价是同一版本重复构建时残留文件不会被清掉；要干净重建就手动删掉那个版本目录再跑。

产物结构：

```text
release\WAA-v0.1.0\
  WAA.exe           主程序
  WAA_frame.exe     悬浮帧窗
  _internal\        依赖 + 随包资源
  axes\             标准模板
  out\              运行输出（首次创建）
  使用说明.txt
```

### 9.2 验收方式

```bat
release\WAA-v0.1.0\WAA.exe --selftest
```

逐项检查：运行环境 / 14 个第三方依赖 / 4 个随包资源 / out 可写 / 帧窗程序 / OCR 语言包。
2026-11-09 实测 6/6 PASS（frozen=True，app_root=exe 目录，bundle=_internal）。

### 9.3 仍未解决（发行前要知道）

- **`update` 依赖 git.exe**：`resource_update.py` 会找 PATH、常见安装目录、WorkBuddy 便携版 Git。
  干净机器没有 Git 就拉不到资源 → 要么用 `--with-resources` 打包，要么在说明里写「需要 Git」。
- **Excel 面板依赖本机装 Excel**（COM），没有 Excel 只能用 `--no-excel`。
- **exe 没有图标和版本资源**（文件属性里看不到 0.1.0）；要补得加 `--icon` + version file。
- 未做安装器（Inno Setup / MSI）；目前是绿色包，解压即用。

### 9.4 发行前必过的自检（实机）

- 全新目录解压 → `update` 能拉到地图/头像 → `load axes\1-7test.xlsx` → `run` 跑完一局；
- `cards` 命令能识别全部卡；
- Excel 面板能打开、能回存轴；
- 关控制台窗口时 `showframe` 窗口跟着关掉；
- 非管理员启动时给出明确提示（现在是被系统静默丢弃，表现为“点了没反应”）。

## 10. 新 agent 的工作方式

1. 先读本文件；细节只看相关函数，**不要全文读 `WAA_PROGRESS.md`**（历史流水账）。
2. 用户描述现象 → 先看最新 `out\logs\run_*.log` + `pause_log.csv` + `waa_run.csv`，别让用户复述终端。
3. 改前说方案，一次一个小问题，改完跑 §8 的回归。
4. 实机验证一律让用户重启 `waa_console.bat` 再跑，然后要最新日志。
5. 不要为了让动作“跑完”去放宽晚帧、吞失败、加用户没要求的重试。
