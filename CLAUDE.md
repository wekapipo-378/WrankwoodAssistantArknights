# CLAUDE.md — 蓝卡坞方舟助手 WAA

明日方舟 PC 端的轴执行器：按 Excel 轴逐帧执行部署/技能/撤退，同时提供 Excel 实时面板和悬浮帧窗。
不读内存、不改游戏文件，只靠抓屏 + 识别 + 模拟触控。当前版本：预览版 0.1.0（`waa/__init__.py`）。

## 和用户协作的方式

- 用中文沟通，解释要通俗：用户是 vibecoding 新手。
- **改代码前先说方案**，等用户点头再动手。一次只解决一个小问题，改完马上跑测试。
- 不要擅自做"顺手优化"。尤其不要为了让动作"跑完"而放宽晚帧判定、吞掉失败，或加用户没要求的重试。
- 用户描述现象时，先自己去看最新日志（见下文"排查"），不要让用户复述终端输出。

## 你看不到游戏

Claude 无法看到游戏画面，也不能以管理员身份去点游戏。所以：

- 凡是涉及识别、触控、暂停/过帧时序的改动，**离线测试通过 ≠ 实机正确**。
- 改完后告诉用户：重启 `waa_console.bat` 实机跑一次，再把最新的 `out/logs/run_*.log` 给你看。

## 环境

- Windows 10/11，Python 3.13，**一律用 `.venv/Scripts/python.exe`**，不要用系统 Python。
- 游戏要求：16:9、UI 缩放 100%、窗口模式。
- 主程序必须管理员运行，否则触摸注入会被 UIPI 静默丢弃（表现为"点了没反应"）。
- 入口：`waa_console.bat`（会自己提权）→ `tools/axis_console.py`。

## 常用命令

```bash
# 语法检查
.venv/Scripts/python.exe -m py_compile tools/axis_console.py waa/core/executor.py waa/core/waa_counter.py waa/core/vision.py waa/core/run_log.py waa/core/excel_report.py

# 环境自检
.venv/Scripts/python.exe tools/axis_console.py --selftest

# 跑单个离线测试
.venv/Scripts/python.exe tools/test_logic_clock.py
```

离线回归（改完代码后跑，全部要过）：

```
test_console test_inplace_report test_deploy_f6 test_skill_flow test_action_retry
test_avatar_flags test_frame_counter_state test_resolution test_rate_action test_rate_auto
test_blind_step synth_neg_test test_map_live test_status_composite test_pause_action
test_bar_adaptive test_count_sequence test_count_stall test_logic_clock test_speed_icon
test_quick_pause_speed
```

每个都是 `.venv/Scripts/python.exe tools/<名字>.py`。实机验收清单见 `TEST_CHECKLIST.md` 的「0. 当前版本快速验收」。

打包：`build_exe.bat`（加 `--with-resources` 会带上约 330MB 资源），产物在 `release/WAA-v<版本>/`。

## 代码地图

| 文件 | 作用 |
|---|---|
| `tools/axis_console.py` | 控制台、命令、自动进图、run 日志 |
| `waa/core/executor.py` | 执行器：暂停/过帧/部署/技能/撤退（很大，只读相关函数） |
| `waa/core/frame_counter.py` | 费用条状态机，反推帧号 |
| `waa/core/logic_clock.py` + `pause_icon.py` + `speed_icon.py` | 按暂停键/倍速键积分的逻辑帧时钟 |
| `waa/core/vision.py` | 头像/卡牌识别 |
| `waa/core/touch_input.py` | 触摸注入 |
| `waa/core/axis.py` | 读轴、地图投影 |
| `waa/core/excel_report.py` | Excel 面板（COM） |
| `tools/quick_pause.py` | 进图尽早暂停工具 |
| `waa/paths.py` | `app_root()` 可写目录 / `bundle_root()` 随包资源 |

`waa/core/afc_counter.py` 是死代码，不要改也不要依赖它。

## 排查

按这个顺序看：

1. 最新的 `out/logs/run_*.log`：看尾部的 `phase:`（卡在哪一步）和最后一个 `WARNING:`
2. `out/pause_log.csv`：landing 有没有超过 target
3. `out/waa_run.csv`：那一帧停了多久、bullet 有没有掉
4. 部署失败时看 `out/deploy_fail_*.png`（红十字是落点）

## 硬性约束（不要违反）

- **严格不晚帧**：`landing > target` 时宁可报失败，也不执行。
- **严格按轴**：不加轴里没有的重试、备用锚点、额外保险动作。
- 子弹步进 = `5 × 69905 / 2^21`，不要减半。回费模型：`required=2^24`、`speed=559240×回费速度`、负费时速度减半、`EPS=167`。
- 进子弹点固定点 `(15/16, 9/10)`，不要改回"找最右卡"。
- 部署成败只看待部署卡是否消失（连续 3 次认不出）。退出子弹时间、弹出朝向箭头是**正常**现象。
- 暂停键图标：两根竖条 = 运行中，单个三角 = 已暂停（别按字面理解反了）。
- `quick_pause.py` 的 0/30、1/30 判据（条帽暗/亮的绝对阈值）已由用户定死，**不要改**；predict 模式的 delay 1.65 不要改。默认触发是 speed（倍速键跳亮 = 开局帧），名词见 `GLOSSARY.md`。
- `.bat` 文件里**不能写中文**（cmd 按 OEM 代码页解析会拆错行）。中文提示一律交给 Python 打印。
- Windows 下 `cv2.imwrite` 遇到中文路径会静默失败，一律用 `cv2.imencode(...)[1].tofile(path)`。
- 运行时只读 `out/ArknightsGameResource`、`out/gamedata`；不要依赖 `reference/` 和 `archive/`。
- `out/bar_shots/`、`out/button_samples/`、`out/session_images/` 是测试夹具，不能删。
- 不要批量删除文件，不要覆盖用户手改过的轴设置、字体、排序。

## 更多背景（需要时再读，不要整份读）

- `HANDOFF.md`：详细交接说明，包括各项机制为什么这样定、历史上踩过的坑。只读和当前任务相关的章节。
- `TEST_CHECKLIST.md`：全量测试清单。
- `WAA_PROGRESS.md`：历史流水账，**不要全文读**。
- `.workbuddy/memory/`：之前另一个 AI 工具的按日工作记录，最新进度看最近一天的文件。
