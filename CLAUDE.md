# CLAUDE.md — 蓝卡坞方舟助手 WAA v2

明日方舟 PC 端帧级轴编辑 + 实时观测 + 自动执行器（FastAPI + Vue 网页）。
不读内存、不改游戏文件，只靠抓屏 + 识别 + 模拟输入。
以 v2 为准（用户 2026-12-03 定）：`main` 上旧版（Excel 面板、`waa/core/`、`waa_console.bat`）的说明只当历史资料。

## 和用户协作的方式

- 全程中文，包括界面框和按钮；用户是 vibecoding 新手，解释要通俗。
- **改代码前先说方案**，等用户点头再动手。一次只解决一个小问题，改完马上跑测试。
- 不擅自做"顺手优化"，不放宽晚帧判定，不吞失败，不加没要求的重试、兜底、保险动作。
- 用户描述现象时，先自己看最新日志（见"排查"），不要让用户复述终端输出。
- 没要求就不提交；推送到 GitHub 要另外同意。不批量删文件。不覆盖用户手改过的轴设置。

## 你看不到游戏

凡是涉及识别、点击、暂停 / 过帧时序的改动，**离线测试通过 ≠ 实机正确**。
改完告诉用户：重启 `start_waa.bat` 实机跑一次，再去看 `out/logs/`、`out/runs/`。

## 环境和命令

- Windows 10/11，Python 3.12+，只用 `.venv\Scripts\python.exe`。
- 游戏 UI 缩放 100%。打轴支持 16:9、16:10；自动重进先只做无边框全屏 1920×1080。
- 启动必须管理员，否则点了没反应。`start_waa.bat` 会自己提权，网页 `http://127.0.0.1:8765`。

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check waa tests tools
.venv\Scripts\python.exe -m waa.cli --selftest
.venv\Scripts\python.exe -m waa.cli --no-admin --no-frame-window   # 离线编辑
```

- 动了 `web/`：在 `web` 里跑 `npm run typecheck`、`npm run build`。打包：`build_exe.bat --build-web`。
- 工作树里没有 `.venv` 时，借用 `C:\Tools\WAA-refactor-v2\.venv\Scripts\python.exe`：
  设 `PYTHONDONTWRITEBYTECODE=1`、`PYTHONPATH=当前工作树`，pytest 加 `-p no:cacheprovider`，ruff 加 `--no-cache`。
- `C:\Tools\WAA-refactor-v2` 是另一份实机测试用的代码：**只读**，不改文件，不启动 / 停止占着 8765 端口的程序。
- 多个工作树共用一份 git：不用 `git stash`。

## 代码地图

| 位置 | 作用 |
|---|---|
| `waa/cli.py` | 启动入口 |
| `waa/domain/` | 轴的数据结构、`when` 条件求值 |
| `waa/io/` | 轴 JSON 读写、xlsx 导入导出、运行记录 |
| `waa/platform/` | 窗口、抓屏总线 `CaptureBus`、触控和鼠标键盘、热键 |
| `waa/perception/` | 识别：战斗 HUD、卡牌、编队页、地图投影、菜单画面 `nav_detector.py` |
| `waa/clock/` | 帧时钟（费用条 / 暂停键 / 混合）、开局暂停 `entry_pause.py`、回费模型 `cost_model.py` |
| `waa/engine/` | `runtime.py` 总管、`scheduler.py` 按轴执行、`primitives.py` 暂停 / 过帧 / 部署 / 技能 / 撤退、`verifier.py` 判成败 |
| `waa/server/`、`web/` | 后端接口、前端网页 |
| `tools/nav_*.py` | 自动重进的截图、看画面、裁模板、空跑工具；`nav_click.py` 会真点游戏 |
| `tests/` | pytest |

## 排查（按这个顺序）

1. 最新的 `out/logs/run_*.log`：最后的 WARNING / ERROR 和停在哪个阶段。
2. `out/runs/<时间>/`：`pause_log.csv` 看 landing 有没有超过 target，`clock.csv` 看帧号怎么走，`events.jsonl` 看每一步。
3. `out/debug/`：失败截图（部署失败、找不到卡、没有 HUD）。

## 硬性约束

- **严格不晚帧**：`landing > target` 宁可报失败，也不执行。
- **严格按轴**：不加轴里没有的重试、备用锚点、额外动作。
- 子弹步进 = `5 × 69905 / 2^21`，不要减半（`primitives.py`）。
- 回费模型：`required=2^24`、`speed=559240×回费速度`、负费时速度减半、`EPS=167`（`cost_model.py`）。
- 进子弹点固定点 `(15/16, 9/10)`，不要改回"找最右卡"。
- 部署成败只看待部署卡（用户 2026-12-04 定）：看到一次卡不在待部署区 = 成功；还在但进了再部署时间 = 成功；到时间还亮着 = 失败（朝向没选完时卡还在，不能一看到就判失败）。不看卡数（望部署后会多出棋子卡，棋子叠卡用了还在）（`verifier.py`）。退出子弹时间、弹出朝向箭头是正常现象。
- 暂停键图标：两根竖条 = 运行中，单个三角 = 已暂停。
- 开局暂停只用倍速键跳亮（开局帧 S）触发，按 Esc 一次、按住 50ms，不补按。名词见 main 的 `GLOSSARY.md`。
- 从编队进图没看到开局帧就报 `battle_start_missed` 停下，不执行轴。
- `.bat` 里不能写中文。`cv2.imwrite` 遇到中文路径会静默失败，用 `cv2.imencode(...)[1].tofile(path)`。
- 运行时不依赖 `reference/`、`archive/`。`reference/` 里的 MAA 是 AGPL-3.0：只学思路，不复制代码和图片。
- 录像和整张截图带账号信息，只放 `out/`，不进 git。
- 游戏里的购买、源石、理智药、寻访、公开招募、账号相关按钮一律不点。

## 正在做：作战结束后自动重进关卡

- [docs/stage_nav_plan.md](docs/stage_nav_plan.md)：用户的决定、做到哪、步骤、衔接风险。**先读这份。**
- [docs/game_ui_guide.md](docs/game_ui_guide.md)：游戏界面、坐标、禁区、缺的素材。要用到界面时再读。
- 文档只留现行结论，过时的直接删，历史看 git。
