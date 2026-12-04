"""FastAPI application factory for WAA v2 local REST + WebSocket server."""

from __future__ import annotations

import email.policy
import inspect
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from email.parser import BytesParser
from typing import Any

import anyio
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import waa
from waa.domain.axis import AxisDocument, ClockMode
from waa.engine.nav_config import NavConfigError
from waa.io import AxisFormatError, build_ai_conversion_prompt, parse_axis_json
from waa.paths import app_root, bundle_root
from waa.platform.input_win32 import is_admin
from waa.server.ws_hub import WsHub

logger = logging.getLogger("waa.server.app")

_MISSING_FRONTEND_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>WAA v2 — 前端尚未构建</title>
  <style>
    body {
      margin: 0; font-family: "Microsoft YaHei", system-ui, sans-serif;
      background: #0d1117; color: #e6edf3;
      display: flex; align-items: center; justify-content: center; min-height: 100vh;
    }
    .card {
      max-width: 620px; padding: 28px 32px; border-radius: 12px;
      background: #161b22; border: 1px solid #30363d; line-height: 1.7;
    }
    h1 { margin: 0 0 12px; font-size: 20px; color: #58a6ff; }
    code, pre {
      font-family: Consolas, monospace; background: #0d1117;
      border: 1px solid #30363d; border-radius: 6px;
    }
    code { padding: 2px 6px; color: #79c0ff; }
    pre { padding: 12px 14px; overflow-x: auto; color: #a5d6ff; }
    a { color: #58a6ff; text-decoration: none; }
    a:hover { text-decoration: underline; }
    .links { margin-top: 16px; display: flex; gap: 16px; font-size: 14px; }
  </style>
</head>
<body>
  <div class="card">
    <h1>WAA v2 后端已就绪，但前端静态产物尚未构建</h1>
    <p>未检测到 <code>web/dist/index.html</code>。请在项目根目录执行以下命令构建前端：</p>
    <pre>cd web
npm install
npm run build</pre>
    <p>开发模式下也可在 <code>web/</code> 目录运行 <code>npm run dev</code>，通过 Vite 代理访问本后端服务。</p>
    <div class="links">
      <a href="/healthz">健康检查 (/healthz)</a>
      <a href="/api/state">当前状态 (/api/state)</a>
      <a href="/docs">OpenAPI 文档 (/docs)</a>
    </div>
  </div>
</body>
</html>
"""

_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")


class LoadAxisRequest(BaseModel):
    path: str


class NewAxisRequest(BaseModel):
    name: str = ""
    stage_code: str = ""


class SaveAxisRequest(BaseModel):
    path: str | None = None
    axis: dict[str, Any] | None = None


class ImportJsonRequest(BaseModel):
    raw: str


class ExportReportRequest(BaseModel):
    path: str | None = None


class StartRunRequest(BaseModel):
    start_frame: int | None = None
    clock_mode: ClockMode | None = None


class CalibrateClockRequest(BaseModel):
    frame: int | None = None
    offset: int | None = None
    mode: ClockMode | None = None


class BindCardRequest(BaseModel):
    unit: str
    x: int
    y: int
    w: int = Field(gt=0)
    h: int = Field(gt=0)


class UpdateResourcesRequest(BaseModel):
    force: bool = True
    mirror: str | None = None
    async_run: bool = False


def _serialize_axis(doc: AxisDocument) -> dict[str, Any]:
    return doc.model_dump(mode="json", by_alias=True)


def _axis_error_http(exc: AxisFormatError) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"message": str(exc), "issues": list(exc.issues)},
    )


def _bad_request(msg: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"message": msg, "issues": [msg]},
    )


def _not_found(msg: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={"message": msg, "issues": [msg]},
    )


def _conflict(msg: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"message": msg, "issues": [msg]},
    )


def _validate_axis_dict(payload: dict[str, Any]) -> AxisDocument:
    try:
        raw = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise _axis_error_http(AxisFormatError(f"轴数据无法序列化为 JSON：{exc}")) from exc
    try:
        return parse_axis_json(raw)
    except AxisFormatError as exc:
        raise _axis_error_http(exc) from exc


def _extract_uploaded_file(content_type: str, body: bytes) -> tuple[str, bytes]:
    """Parse ``multipart/form-data`` using stdlib ``email.parser`` (zero python-multipart dep)."""
    if not body:
        raise _bad_request("上传内容为空")
    header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
        "latin-1", errors="ignore"
    )
    msg = BytesParser(policy=email.policy.default).parsebytes(header_bytes + body)
    if not msg.is_multipart():
        raise _bad_request("无效的 multipart/form-data 请求")

    fallback_part = None
    selected_part = None
    for part in msg.iter_parts():
        field_name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        if field_name == "file":
            selected_part = part
            break
        if filename and fallback_part is None:
            fallback_part = part

    chosen = selected_part or fallback_part
    if chosen is None:
        raise _bad_request("未找到上传文件字段（file）")

    filename = chosen.get_filename() or "upload.xlsx"
    payload = chosen.get_payload(decode=True)
    if not payload:
        raise _bad_request("上传的 .xlsx 文件为空")
    return filename, payload


def _sanitize_filename(name: str) -> str:
    base = os.path.basename(name or "upload.xlsx").strip()
    cleaned = _FILENAME_SAFE_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = "upload.xlsx"
    if not cleaned.lower().endswith(".xlsx"):
        cleaned = f"{cleaned}.xlsx"
    return cleaned


def _build_ws_state_snapshot(runtime: Any) -> dict[str, Any]:
    """Build lightweight telemetry state payload for 20Hz WebSocket pushes."""
    state = dict(runtime.get_state_dict())
    # Exclude potentially large axis JSON from 20Hz ticks; frontend fetches full axis on events/init.
    state.pop("axis", None)
    return state


def create_app(
    runtime: Any | None = None,
    static_dir: str | None = None,
    *,
    broadcast_interval_s: float = 0.05,
) -> FastAPI:
    """Create and configure the WAA v2 FastAPI application.

    ``runtime`` can be injected for testing (fake/mock runtime) or omitted to instantiate
    the default ``WaaRuntime`` lazily.
    """
    if runtime is None:
        from waa.engine.runtime import WaaRuntime

        runtime = WaaRuntime()

    hub = WsHub(
        state_provider=lambda: _build_ws_state_snapshot(runtime),
        broadcast_interval_s=broadcast_interval_s,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        unsubscribe = None
        if hasattr(runtime, "start_background"):
            runtime.start_background()
        await hub.start()
        event_bus = getattr(runtime, "event_bus", None)
        if event_bus is not None and hasattr(event_bus, "subscribe"):
            unsubscribe = event_bus.subscribe(hub.publish_event_threadsafe)
        try:
            yield
        finally:
            if unsubscribe is not None:
                try:
                    unsubscribe()
                except Exception:
                    logger.debug("Failed to unsubscribe WsHub from EventBus", exc_info=True)
            await hub.stop()
            if hasattr(runtime, "shutdown"):
                try:
                    runtime.shutdown()
                except Exception:
                    logger.exception("Error while shutting down WaaRuntime")

    app = FastAPI(
        title="WAA v2 Local Server",
        version=waa.__version__,
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.state.ws_hub = hub

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:5173",
            "http://localhost:5173",
            "http://127.0.0.1:8765",
            "http://localhost:8765",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ---- Health & Telemetry ----

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "ok": True,
            "version": waa.__version__,
            "admin": is_admin(),
        }

    @app.get("/api/frame")
    def get_frame() -> dict[str, Any]:
        return runtime.get_frame_dict()

    @app.get("/api/state")
    def get_state() -> dict[str, Any]:
        return runtime.get_state_dict()

    # ---- Axis Document CRUD & Import/Export ----

    @app.get("/api/axes")
    def list_axes() -> dict[str, Any]:
        return {"files": runtime.list_axes()}

    @app.post("/api/axes/load")
    def load_axis(req: LoadAxisRequest) -> dict[str, Any]:
        try:
            doc, warnings, map_payload = runtime.load_axis_file(req.path)
        except AxisFormatError as exc:
            raise _axis_error_http(exc) from exc
        except FileNotFoundError as exc:
            raise _not_found(f"轴文件不存在：{req.path}") from exc
        except (OSError, ValueError) as exc:
            raise _bad_request(str(exc)) from exc
        return {
            "axis": _serialize_axis(doc),
            "warnings": list(warnings),
            "map": map_payload,
        }

    @app.post("/api/axes/new")
    def new_axis(req: NewAxisRequest) -> dict[str, Any]:
        try:
            doc, map_payload = runtime.new_axis(req.name, req.stage_code)
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        return {
            "axis": _serialize_axis(doc),
            "warnings": [],
            "map": map_payload,
        }

    @app.put("/api/axes/current")
    def update_current_axis(payload: dict[str, Any]) -> dict[str, Any]:
        doc = _validate_axis_dict(payload)
        try:
            updated, map_payload = runtime.update_current_axis(doc)
        except AxisFormatError as exc:
            raise _axis_error_http(exc) from exc
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        return {
            "axis": _serialize_axis(updated),
            "warnings": [],
            "map": map_payload,
        }

    @app.post("/api/axes/save")
    def save_axis(req: SaveAxisRequest | None = None) -> dict[str, str]:
        req = req or SaveAxisRequest()
        doc: AxisDocument | None = None
        if req.axis is not None:
            doc = _validate_axis_dict(req.axis)
        try:
            saved_path = runtime.save_current_axis(path=req.path, doc=doc)
        except AxisFormatError as exc:
            raise _axis_error_http(exc) from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise _bad_request(str(exc)) from exc
        return {"path": saved_path}

    @app.post("/api/axes/import-json")
    def import_json(req: ImportJsonRequest) -> dict[str, Any]:
        try:
            doc, map_payload = runtime.import_json_text(req.raw)
        except AxisFormatError as exc:
            raise _axis_error_http(exc) from exc
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        return {
            "axis": _serialize_axis(doc),
            "warnings": [],
            "map": map_payload,
        }

    @app.post("/api/axes/import-xlsx")
    async def import_xlsx(request: Request) -> dict[str, Any]:
        content_type = request.headers.get("content-type", "")
        lowered = content_type.lower()

        if "multipart/form-data" in lowered:
            body = await request.body()
            filename, data = _extract_uploaded_file(content_type, body)
            upload_dir = os.path.join(app_root(), "out", "uploads")
            os.makedirs(upload_dir, exist_ok=True)
            tmp_path = os.path.join(
                upload_dir,
                f"{uuid.uuid4().hex}_{_sanitize_filename(filename)}",
            )
            try:
                with open(tmp_path, "wb") as fh:
                    fh.write(data)
                doc, warnings, map_payload = await anyio.to_thread.run_sync(
                    runtime.import_xlsx_file, tmp_path
                )
            except AxisFormatError as exc:
                raise _axis_error_http(exc) from exc
            except (OSError, ValueError) as exc:
                raise _bad_request(str(exc)) from exc
            finally:
                try:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    logger.debug("Failed to remove temp upload %s", tmp_path, exc_info=True)
        else:
            try:
                body_json = await request.json()
            except Exception as exc:
                raise _bad_request("请提供 JSON {'path': ...} 或 multipart/form-data 文件上传") from exc
            path = body_json.get("path") if isinstance(body_json, dict) else None
            if not isinstance(path, str) or not path.strip():
                raise _bad_request("缺少有效的文件路径 path")
            try:
                doc, warnings, map_payload = await anyio.to_thread.run_sync(
                    runtime.import_xlsx_file, path.strip()
                )
            except FileNotFoundError as exc:
                raise _not_found(f"Excel 文件不存在：{path}") from exc
            except AxisFormatError as exc:
                raise _axis_error_http(exc) from exc
            except (OSError, ValueError) as exc:
                raise _bad_request(str(exc)) from exc

        return {
            "axis": _serialize_axis(doc),
            "warnings": list(warnings),
            "map": map_payload,
        }

    @app.post("/api/axes/export-report")
    def export_report(req: ExportReportRequest | None = None) -> dict[str, str]:
        target = req.path if req is not None else None
        try:
            out_path = runtime.export_report(path=target)
        except (OSError, ValueError, RuntimeError) as exc:
            raise _bad_request(str(exc)) from exc
        return {"path": out_path}

    @app.get("/api/axes/ai-prompt")
    def get_ai_prompt() -> dict[str, str]:
        return {"prompt": build_ai_conversion_prompt()}

    # ---- Map & Battle Control ----

    @app.get("/api/map/{stage_code}")
    def get_map(stage_code: str) -> dict[str, Any]:
        payload = runtime.get_map_payload(stage_code)
        if payload is None:
            raise _not_found(f"未找到关卡地图：{stage_code}")
        return payload

    @app.get("/api/nav/config")
    def get_nav_config() -> dict[str, Any]:
        try:
            return runtime.get_nav_config()
        except NavConfigError as exc:
            raise _bad_request(str(exc)) from exc

    @app.put("/api/nav/config")
    def put_nav_config(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime.set_nav_config(payload)
        except NavConfigError as exc:
            raise _bad_request(str(exc)) from exc

    @app.post("/api/run/start")
    def run_start(req: StartRunRequest | None = None) -> dict[str, Any]:
        req = req or StartRunRequest()
        try:
            runtime.start_run(start_frame=req.start_frame, clock_mode=req.clock_mode)
        except (ValueError, RuntimeError) as exc:
            raise _bad_request(str(exc)) from exc
        return {"ok": True}

    @app.post("/api/run/stop")
    def run_stop() -> dict[str, Any]:
        runtime.stop_run()
        return {"ok": True}

    @app.post("/api/run/pause")
    def run_pause() -> dict[str, Any]:
        runtime.pause_run()
        return {"ok": True}

    @app.post("/api/run/resume")
    def run_resume() -> dict[str, Any]:
        runtime.resume_run()
        return {"ok": True}

    @app.post("/api/run/toggle-pause")
    def run_toggle_pause() -> dict[str, Any]:
        paused = runtime.toggle_manual_pause()
        return {"ok": True, "manual_paused": bool(paused)}

    @app.post("/api/run/mark")
    def run_mark() -> dict[str, Any]:
        try:
            action, frame = runtime.mark_current_frame()
        except (ValueError, RuntimeError) as exc:
            raise _bad_request(str(exc)) from exc
        action_dict = (
            action.model_dump(mode="json", by_alias=True)
            if hasattr(action, "model_dump")
            else action
        )
        return {"ok": True, "frame": int(frame), "action": action_dict}

    @app.post("/api/record/start")
    def record_start() -> dict[str, Any]:
        try:
            res = runtime.start_recording()
        except RuntimeError as exc:
            raise _conflict(str(exc)) from exc
        except ValueError as exc:
            raise _bad_request(str(exc)) from exc
        payload: dict[str, Any] = {"ok": True}
        if isinstance(res, dict):
            payload.update(res)
            payload["ok"] = True
        return payload

    @app.post("/api/record/stop")
    def record_stop() -> dict[str, Any]:
        try:
            res = runtime.stop_recording()
        except (ValueError, RuntimeError) as exc:
            raise _bad_request(str(exc)) from exc
        payload: dict[str, Any] = {"ok": True}
        if isinstance(res, dict):
            payload.update(res)
            payload["ok"] = True
        return payload

    @app.post("/api/clock/calibrate")
    def calibrate_clock(req: CalibrateClockRequest) -> dict[str, Any]:
        try:
            runtime.calibrate_clock(frame=req.frame, offset=req.offset, mode=req.mode)
        except (ValueError, RuntimeError) as exc:
            raise _bad_request(str(exc)) from exc
        return {"ok": True, "frame": runtime.get_frame_dict()}

    # ---- Card Preview & Temporary Bindings ----

    @app.get("/api/cards/preview")
    def get_card_preview() -> Response:
        jpeg = runtime.get_preview_jpeg()
        if not jpeg:
            raise _not_found("当前无可用游戏画面")
        return Response(
            content=jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/cards/bind")
    def bind_card(req: BindCardRequest) -> dict[str, Any]:
        unit = req.unit.strip()
        if not unit:
            raise _bad_request("单位名称不能为空")
        try:
            bindings = runtime.bind_card_crop(unit, req.x, req.y, req.w, req.h)
        except (ValueError, RuntimeError) as exc:
            raise _bad_request(str(exc)) from exc
        return {"ok": True, "bindings": list(bindings)}

    @app.delete("/api/cards/bind/{unit}")
    def unbind_card(unit: str) -> dict[str, Any]:
        bindings = runtime.unbind_card(unit)
        return {"ok": True, "bindings": list(bindings)}

    # ---- System Resources & Selftest ----

    @app.post("/api/resources/update")
    def update_resources(req: UpdateResourcesRequest | None = None) -> dict[str, Any]:
        req = req or UpdateResourcesRequest()
        fn = runtime.update_resources
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            kwargs: dict[str, Any] = {"force": req.force}
            if accepts_varkw or "mirror" in params:
                kwargs["mirror"] = req.mirror
            if accepts_varkw or "async_run" in params:
                kwargs["async_run"] = req.async_run
            return fn(**kwargs)
        except (TypeError, ValueError):
            return fn(force=req.force)

    @app.get("/api/selftest")
    def selftest() -> dict[str, Any]:
        return runtime.run_selftest()

    # ---- WebSocket ----

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        await hub.connect(ws)
        try:
            while True:
                # Drain any client keepalive/ping frames cleanly until disconnect.
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.debug("WebSocket session ended", exc_info=True)
        finally:
            await hub.disconnect(ws)

    # ---- Static Vue Frontend Hosting ----

    resolved_static = (
        os.path.abspath(static_dir)
        if static_dir is not None
        else os.path.abspath(os.path.join(bundle_root(), "web", "dist"))
    )
    index_html = os.path.join(resolved_static, "index.html")

    if os.path.isfile(index_html):
        assets_dir = os.path.join(resolved_static, "assets")
        if os.path.isdir(assets_dir):
            app.mount("/assets", StaticFiles(directory=assets_dir), name="web-assets")

        @app.get("/", include_in_schema=False)
        def serve_index() -> FileResponse:
            return FileResponse(index_html)

        @app.get("/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str) -> FileResponse:
            cleaned = full_path.lstrip("/")
            if cleaned == "api" or cleaned.startswith("api/") or cleaned == "ws" or cleaned == "healthz":
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = os.path.abspath(os.path.join(resolved_static, cleaned))
            try:
                in_root = os.path.commonpath([resolved_static, candidate]) == resolved_static
            except ValueError:
                in_root = False
            if in_root and os.path.isfile(candidate):
                return FileResponse(candidate)
            return FileResponse(index_html)
    else:
        @app.get("/", include_in_schema=False)
        def serve_missing_frontend() -> HTMLResponse:
            return HTMLResponse(content=_MISSING_FRONTEND_HTML, status_code=200)

    return app
