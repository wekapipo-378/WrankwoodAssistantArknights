# 蓝卡坞方舟助手 WAA v2

明日方舟 PC 端帧级轴编辑、实时观测与自动执行器（纯视觉与输入，不读内存、不改游戏文件）。

v2 完成「存核脱壳」重构：**彻底剥离 Excel COM 运行时**，改为 **JSON 唯一数据源 + 两级抓屏总线 + 可切换双时钟内核 + 本地 WebUI（Vue 3 + FastAPI）**。

## 核心特性

- **JSON 单一数据源 + 本地 WebUI**：浏览器内直接编辑轴表、点击 Canvas 2D 交互地图填坐标、实时查看血量/费用/帧号与事件日志流。
- **零 Office 依赖 + 兼容老模板 & AI 转轴**：运行时无需安装 Microsoft Excel；支持导入 WAA 老 `.xlsx` 模板与导出战报，并提供「一键复制 AI 转轴 Prompt + 粘贴 JSON 字段级校验导入」。
- **两级通道唯一抓屏总线（`CaptureBus`）**：进程内唯一 WGC 实例，通道 A 仅切 `<40KB` 极小 ROI 队列喂时钟，通道 B 发布强制只读 `latest()` 全帧。
- **可切换帧时钟**：支持「费用条表（`cost_bar`）」「暂停键秒表（`logic_icon`，1X 等效逻辑秒积分）」「主备混合表（`hybrid`，费用条为主持续校准、失明/0 回费时秒表补盲）」。
- **内置安全条件求值（`when`）**：微秒级 AST 白名单求值，支持 Pre-select（如 `cost >= 15 and prev_ok`）与 Unit-panel（如 `hp_cur < 100`，选人后同步左侧面板 OCR 求值）。
- **收窄找卡与临时截图绑卡**：默认仅比对当前轴内干员（≤13 人），支持 WebUI 框选画面临时绑定新皮肤/召唤物，缓存改用 SHA-256 内容指纹。
- **保留极轻游戏内悬浮帧窗**：`tools/frame_window.py`（纯标准库，轻量轮询 `/api/frame`）。

## 环境与快速启动

- Windows 10 / 11，Python 3.12+，Node.js 20+（仅前端构建需要；打包成 `WAA.exe` 后终端用户零 Node.js 依赖）
- 游戏窗口：16:9 或 16:10（UI 缩放 100%）

### 1. 安装后端依赖

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
```

### 2. 构建前端静态资源

```powershell
cd web
npm install
npm run build
cd ..
```

### 3. 启动 WAA

```powershell
# 启动（自动提权、降权拉起浏览器访问 http://127.0.0.1:8765）
.\start_waa.bat

# 开发/离线编辑模式（不提权、不开悬浮窗）
.venv\Scripts\python.exe -m waa.cli --no-admin --no-frame-window

# 环境自检
.venv\Scripts\python.exe -m waa.cli --selftest
```

前端开发热更新：

```powershell
cd web
npm run dev
```

## 质量门禁与打包

```powershell
# 后端单元测试与静态检查
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check waa tests tools/frame_window.py tools/build_release.py

# 前端类型检查与构建
cd web
npm run typecheck
npm run build

# 打包发布（产物在 release/WAA-v<version>/）
.\build_exe.bat --build-web
```

## 目录结构

```text
waa/
├── domain/       纯数据模型、ViewportGeometry、AST 安全条件求值（零 Win32/CV 依赖）
├── io/           JSON 原子存储、极简 openpyxl 适配、JSONL/CSV 复盘日志
├── platform/     唯一 DPI、窗口/单实例锁、降权拉浏览器、两级 CaptureBus、触控/Win32输入、热键
├── perception/   统一 HUD 识别、轴内收窄找卡、常驻零PNG WinRT OCR、编队检测、16:9 地图投影
├── clock/        FrameClock 协议、生命周期哨兵、费用条/暂停键/主备混合时钟、开局抢暂停
├── engine/       BattleStateStore、EventBus、ActionPrimitives、ActionVerifier、AxisScheduler、WaaRuntime
├── resources/    ArknightsGameResource 首次 git clone / 更新与 SHA-256 指纹
├── server/       FastAPI REST + 20Hz WebSocket 广播 + 静态前端托管
└── cli.py        统一启动入口
web/              Vue 3 + Vite + TypeScript + Tailwind 前端工程
tools/            纯标准库悬浮帧窗（frame_window.py）与 PyInstaller 发布脚本
tests/            统一 pytest 单元测试与端到端集成测试
```

## 声明与许可证

仅供学习交流与时序复盘研究，请勿用于商业用途。本工具不读内存、不改游戏文件，使用自动化操作可能存在账号风险，后果自负。

基于 [MIT](LICENSE) 开源。
