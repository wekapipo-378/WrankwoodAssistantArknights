# WAA (WrankwoodAssistantArknights) v2 — Engineering & Agent Guide

> 本文档是 WAA v2「存核脱壳」重构架构与工程纪律的单一参考规范，供人类协作者与所有 AI 代理共同遵循。

## 1. 项目目标与技术栈

- **定位**：明日方舟 PC 端帧级轴编辑、实时观测与自动执行器（纯视觉与输入，不读内存、不改游戏文件）。
- **本机环境约束（重要）**：当前开发机**未安装明日方舟客户端，无法进行任何游戏真机实测**。本机所有验证均须基于离线 `pytest` 单测、合成/录屏图像夹具、前端 `vue-tsc` + `vite build` 以及 `waa.cli --selftest` 完成；涉及真机像素/时序/手感的最终验收项须沉淀为清晰的验收清单，交由拥有游戏环境的协作者执行。
- **后端**：Python 3.12+（Windows），**FastAPI + Uvicorn**（REST API + WebSocket 20Hz 状态推送 + Pydantic JSON Schema 校验）。
- **前端**：**Node.js + Vite + Vue 3 + TypeScript + Tailwind CSS**（开发态 `vite dev` 代理至 FastAPI；发布态 `npm run build` 产出静态 `web/dist/` 由 FastAPI 托管并随 PyInstaller 打进 `WAA.exe`，终端用户零 Node.js 依赖）。
- **悬浮窗**：保留纯标准库 `tools/frame_window.py`（独立 `WAA_frame.exe`，轮询 `/api/frame`）。
- **质量门禁**：后端 `pytest` + `ruff`；前端 `vue-tsc --noEmit` + `vite build`。

## 2. 六条架构红线（不可违反）

1. **单一数据真源（JSON First）**：运行时仅操作内存轴对象与 `.json` 文件，每条动作必须拥有稳定 `id`（严禁依赖表格行号）。`.xlsx` 仅保留 ~80 行 `openpyxl` 适配（WAA 老模板导入与运行战报导出）；**严禁 `win32com` / Excel 进程进入运行时**。
2. **唯一抓屏总线 + 两级通道（Single CaptureBus）**：整个进程对目标窗口**只能存在 1 个 `WindowsCapture` 实例**。
   - **通道 A（`RoiTick` 有界顺序队列，maxsize=256）**：在 WGC 回调内（`<0.5ms`，严格 `try/except` 隔离不向 Rust 抛异常）仅切片提取极小 ROI（暂停键、倍速键、费用条、负号，合计 `<40KB`）+ 修正 `timespan_s`，顺序喂给时钟与 HUD。
   - **通道 B（`FramePacket` 原子单槽 `latest()`）**：发布前强制执行 **`bgr.setflags(write=False)`**，严禁全帧入队列，严禁原地修改共享图像缓冲。
3. **唯一几何契约（Multi-Anchor `ViewportGeometry`）**：仅承诺支持 **16:9 与 16:10（UI 100%）**；DPI 感知只在进程入口 `waa/platform/dpi.py` 设置一次；禁止模块级可变全局缩放变量（如旧 `_last_vscale`）；明确区分三类映射：
   - `map_ratio_to_screen(rx, ry)`：**`MapProjector` 固定按 16:9 标定**（严禁按 `1.6` 重算导致 16:10 左格偏 60px）；
   - `ui_bottom_ref_to_content_px`：按 `vscale = (content_w/1920)*(1080/content_h)` 底锚换算（覆盖费用条、`cost_sign`、待部署卡行、右下费用区）；
   - `ui_top_ref_to_content_px`：顶部锚定 UI（暂停/倍速/取消按钮）。
4. **时钟接口化与主备纪律**：所有时钟实现统一 `FrameClock` Protocol；`LogicIconClock` 必须按 **1X 等效逻辑秒** 积分（`acc_game_s += dt * eff_speed`），并带开局第 0 帧 `arm` 门控；混合模式严格遵守**「费用条主表持续校准 + 秒表仅在失明/0回费时补盲」**，禁止双表投票打架。
5. **严禁实时热路径阻塞**：禁止同步调用外部进程；禁止长时纯 Python `while pass` 自旋占用 GIL（统一用 `waa/platform/timing.py` 的 `timeBeginPeriod(1)` + `hybrid_sleep`）；禁止主循环整帧 `cv2.resize`；全仓路径必须使用 `waa.paths.app_root()`，严禁写死相对路径 `"out"`。
6. **严格单向分层依赖**：
   `domain` → `io` / `platform` → `perception` / `clock` → `engine` → `server` / `cli`
   下层模块**绝对禁止** import 上层模块。

## 3. 目录结构与边界

```text
waa/
├── paths.py                    # 唯一路径基准 app_root() / bundle_root()
├── logging_setup.py            # 统一结构化 logging
├── domain/                     # 零 Win32 / OpenCV / IO 依赖，纯数据模型与安全 AST 条件求值
│   ├── axis.py                 # AxisDocument / AxisAction / AxisSettings / RateEvent
│   ├── geometry.py             # ViewportGeometry
│   ├── state.py                # RoiTick / FramePacket / HudSnapshot / ClockSnapshot / BattleState
│   ├── events.py               # RuntimeEvent
│   └── condition.py            # AST 白名单条件求值 + 静态提取 Pre-select / Unit-panel 变量分类
├── io/                         # JSON 原子存储 / 极简 xlsx 模板导入导出 / JSONL&CSV 复盘日志
├── platform/                   # Windows API 隔离：dpi / window / browser(降权) / capture_bus / timing / touch / input_win32 / hotkey
├── perception/                 # hud_detector / card_detector(轴内≤13干员+SHA256缓存) / ocr_service(常驻+hp_cur) / stage_detector / map_projector
├── clock/                      # protocol / lifecycle / cost_model / cost_calib / cost_sign / cost_bar_clock / logic_icon_clock / hybrid_clock / entry_pause
├── engine/                     # state_store / event_bus / primitives / verifier / scheduler
├── resources/                  # manager.py（支持首次 git clone + 缓存清理）
├── server/                     # FastAPI REST + WebSocket Hub + 静态 web/dist 托管
└── cli.py                      # 启动入口（单实例互斥锁 / --selftest / 提权与降权拉起浏览器）
web/                            # Vue 3 + Vite + TypeScript + Tailwind 前端工程
tests/                          # 统一 pytest 测试套件
```

## 4. 不可退化的 10 项实机防呆契约

重构执行内核时必须完整保留以下经实机验证的防御逻辑：
1. **部署两阶段 F6 中断**：拖卡途中 F6 原地抬手；拖朝向途中 F6 禁止抬手，必须沿轨迹反向拖回起点松手再取消子弹，期间 `deploy_active` 阻断热键抢先暂停。
2. **轴完持续 F5/F6 会话续跑**：轴跑完保持会话，支持 F5 补帧 + F6 热改后从当前帧续跑，续跑前不提前 `resume`。
3. **离战自动 `stop` + 零宽告警**：先确认真实 `in_battle`，HUD 丢失 `<3.0s` 保留帧号，`>=3.0s` 才自动结束并重置。
4. **中途起跑状态重建**：按轴历史重建 `deployed_stack`，裁剪过去 `rate_events` 且保留当前生效手动档（`action=None` 不误报成功）。
5. **单实例互斥锁 + `--selftest`**：防双开抢 WGC/热键，二开唤醒已有 WebUI。
6. **头像识别收窄与预热**：默认仅匹配当前轴出现的干员（≤13 人），支持 WebUI 临时截图绑定兜底，缓存校验采用 SHA-256 内容指纹。
7. **进子弹最右卡保护与部署双核验**：先判 `_target_at_rightmost`；部署后退子弹并 `wait_settled`，连续 3 次认不出且总卡数减少才判成功；失败必点 `(0.636, 0.045)` 取消半成品朝向盘；调试截图必须 `.copy()`。
8. **技能/撤退安全核对与无名装置兜底**：按 `char_` vs `token_` 防止误撤；无名装置 `view_front` 失败回退 `view_side`；选人后点离所有已部署干员最远的空地收起面板；Unit-panel 条件（如 `hp_cur < 100`）必须先选人再同步 OCR 求值。
9. **编队真实鼠标点击 + 前台锁绕过 + `_park_cursor()`**：编队点「开始行动」必须用 Win32 鼠标而非触控；非前台 `stop` 不抢焦点；管理员进程必须降权拉起浏览器。
10. **帧回退保护（120 帧）+ 预览计数**：单次运行帧倒退超 120 帧自动停轴；未加载轴时保留预览计数与 `frame`/`offset` 校准。

## 5. 常用开发与验证命令

```powershell
# Python 测试与静态检查
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check waa tests

# 前端类型检查与构建
cd web
npm run typecheck
npm run build
```
