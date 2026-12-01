"""Unit tests for WAA v2 FastAPI server, WsHub, static frontend hosting, and frame_window."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

import tools.frame_window as frame_window
import waa
from waa.domain.axis import AxisAction, AxisDocument, AxisMeta, ClockMode
from waa.engine.event_bus import EventBus
from waa.io import load_axis_json, parse_axis_json, save_axis_json
from waa.paths import app_root
from waa.server import create_app


class FakeRuntime:
    """In-memory test double implementing the WaaRuntime interface for server tests."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.event_bus = EventBus()
        self.started = False
        self.shutdown_called = False

        self.axis: AxisDocument = AxisDocument(
            meta=AxisMeta(name="初始测试轴", stage_code="1-7", author="tester"),
            actions=[
                AxisAction(
                    id="act_0001",
                    frame=120,
                    kind="deploy",
                    unit="桃金娘",
                    pos="D4",
                    dir="right",
                )
            ],
        )
        self.axis_path: str | None = None
        self.phase: str = "idle"
        self.running: bool = False
        self.manual_paused: bool = False
        self.recording: bool = False
        self.recorded_count: int = 0
        self.frame: int = 120
        self.clock_mode: ClockMode = "cost_bar"
        self.offset_applied: int = 0
        self.preview_jpeg: bytes | None = b"\xff\xd8\xff\xe0FAKEJPEG\xff\xd9"
        self.custom_bindings: list[str] = []
        self.imported_xlsx_paths: list[str] = []
        self.resource_update_calls: list[dict[str, Any]] = []
        self.maps: dict[str, dict[str, Any]] = {
            "1-7": {
                "code": "1-7",
                "name": "暴君",
                "width": 10,
                "height": 6,
                "aspect": 16 / 9,
                "tiles": [],
                "tile_types": {},
            }
        }

    def start_background(self) -> None:
        self.started = True

    def shutdown(self) -> None:
        self.shutdown_called = True

    def get_frame_dict(self) -> dict[str, Any]:
        return {
            "frame": self.frame,
            "time": f"{self.frame / 30.0:.2f}s",
            "cost": "12",
            "in_battle": True,
            "alpha": 0.6,
        }

    def get_state_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "running": self.running,
            "manual_paused": self.manual_paused,
            "recording": self.recording,
            "recorded_count": self.recorded_count,
            "clock": {
                "pkt_seq": 1,
                "sample_ts": 1.0,
                "frame": self.frame,
                "uncertainty": 0,
                "in_battle": True,
                "out_of_battle_s": 0.0,
                "armed": True,
                "running": self.running,
                "speed_m": 2.0,
                "bullet": False,
                "neg_cost": False,
                "phase": 0.5,
                "cycle_len": 30,
                "rate_percent": 100.0,
                "bar_width": 80,
                "warn": "",
                "source": self.clock_mode,
            },
            "hud": {
                "pkt_seq": 1,
                "sample_ts": 1.0,
                "running": self.running,
                "pause_drawn": True,
                "speed_m": 2.0,
                "bullet": False,
                "speed_drawn": True,
                "start_screen": False,
            },
            "ocr": {
                "seq": 0,
                "ts": 0.0,
                "name": None,
                "hp_cur": None,
                "hp_max": None,
                "attack": None,
                "defense": None,
                "resist": None,
                "block": None,
                "cost": 12,
                "deploy_left": 8,
            },
            "deployed": [],
            "selected_unit": None,
            "current_action_id": None,
            "results": {},
            "error": "",
            "game_window_found": True,
            "axis_path": self.axis_path,
            "axis": self.axis.model_dump(mode="json", by_alias=True),
            "custom_bindings": list(self.custom_bindings),
            "resources": {"ready": True},
        }

    def list_axes(self) -> list[dict[str, Any]]:
        return [
            {
                "path": str(self.tmp_path / "demo.json"),
                "name": "demo.json",
                "stem": "demo",
                "type": "json",
                "size": 128,
                "mtime": 1700000000.0,
            }
        ]

    def load_axis_file(self, path: str) -> tuple[AxisDocument, list[str], dict[str, Any] | None]:
        doc = load_axis_json(path)
        self.axis = doc
        self.axis_path = path
        return doc, [], self.get_map_payload(doc.meta.stage_code)

    def new_axis(self, name: str, stage_code: str) -> tuple[AxisDocument, dict[str, Any] | None]:
        doc = AxisDocument(meta=AxisMeta(name=name, stage_code=stage_code))
        self.axis = doc
        self.axis_path = None
        return doc, self.get_map_payload(stage_code)

    def update_current_axis(
        self, doc: AxisDocument
    ) -> tuple[AxisDocument, dict[str, Any] | None]:
        doc.ensure_unique_ids()
        self.axis = doc
        return doc, self.get_map_payload(doc.meta.stage_code)

    def save_current_axis(
        self, path: str | None = None, doc: AxisDocument | None = None
    ) -> str:
        target = path or str(self.tmp_path / "saved_axis.json")
        to_save = doc or self.axis
        save_axis_json(to_save, target)
        self.axis = to_save
        self.axis_path = target
        return target

    def import_json_text(self, raw: str) -> tuple[AxisDocument, dict[str, Any] | None]:
        doc = parse_axis_json(raw)
        self.axis = doc
        return doc, self.get_map_payload(doc.meta.stage_code)

    def import_xlsx_file(
        self, path: str
    ) -> tuple[AxisDocument, list[str], dict[str, Any] | None]:
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        self.imported_xlsx_paths.append(path)
        doc = AxisDocument(
            meta=AxisMeta(name="老模板导入轴", stage_code="1-7"),
            actions=[AxisAction(id="act_x1", frame=60, kind="pause")],
        )
        self.axis = doc
        return doc, ["已自动忽略旧公式列"], self.get_map_payload("1-7")

    def export_report(self, path: str | None = None) -> str:
        out = path or str(self.tmp_path / "report.xlsx")
        Path(out).write_bytes(b"REPORT")
        return out

    def get_map_payload(self, stage_code: str) -> dict[str, Any] | None:
        return self.maps.get(stage_code)

    def start_run(
        self,
        start_frame: int | None = None,
        clock_mode: ClockMode | None = None,
    ) -> None:
        self.running = True
        self.phase = "running"
        self.manual_paused = False
        if start_frame is not None:
            self.frame = int(start_frame)
        if clock_mode is not None:
            self.clock_mode = clock_mode

    def stop_run(self) -> None:
        self.running = False
        self.phase = "idle"
        self.manual_paused = False

    def pause_run(self) -> None:
        self.manual_paused = True
        self.phase = "paused"

    def resume_run(self) -> None:
        self.manual_paused = False
        if self.running:
            self.phase = "running"

    def toggle_manual_pause(self) -> bool:
        self.manual_paused = not self.manual_paused
        self.phase = "paused" if self.manual_paused else ("running" if self.running else "idle")
        return self.manual_paused

    def mark_current_frame(self) -> tuple[AxisAction, int]:
        act = AxisAction(id="act_mark", frame=self.frame, kind="noop", note="F5 记帧")
        self.axis.actions.append(act)
        return act, self.frame

    def start_recording(self) -> dict[str, Any]:
        if self.running:
            raise RuntimeError("运行中无法开始录轴")
        self.recording = True
        self.recorded_count = 0
        self.event_bus.publish("record_start", recorded_count=self.recorded_count)
        return {"recording": True, "recorded_count": self.recorded_count}

    def stop_recording(self) -> dict[str, Any]:
        self.recording = False
        self.event_bus.publish("record_stop", recorded_count=self.recorded_count)
        return {"recording": False, "recorded_count": self.recorded_count}

    def calibrate_clock(
        self,
        frame: int | None = None,
        offset: int | None = None,
        mode: ClockMode | None = None,
    ) -> None:
        if frame is not None:
            self.frame = int(frame)
        if offset is not None:
            self.frame += int(offset)
            self.offset_applied += int(offset)
        if mode is not None:
            self.clock_mode = mode

    def get_preview_jpeg(self) -> bytes | None:
        return self.preview_jpeg

    def bind_card_crop(self, unit: str, x: int, y: int, w: int, h: int) -> list[str]:
        if unit not in self.custom_bindings:
            self.custom_bindings.append(unit)
        return list(self.custom_bindings)

    def unbind_card(self, unit: str) -> list[str]:
        self.custom_bindings = [u for u in self.custom_bindings if u != unit]
        return list(self.custom_bindings)

    def update_resources(
        self,
        force: bool = True,
        mirror: str | None = None,
        async_run: bool = False,
    ) -> dict[str, Any]:
        self.resource_update_calls.append(
            {"force": force, "mirror": mirror, "async_run": async_run}
        )
        if async_run:
            return {"ok": True, "started": True, "mirror": mirror or "direct"}
        return {
            "status": "up-to-date",
            "force": force,
            "mirror": mirror or "direct",
            "message": "资源已是最新",
        }

    def run_selftest(self) -> dict[str, Any]:
        return {
            "ok": True,
            "checks": [
                {"name": "python", "ok": True, "detail": "3.12+"},
                {"name": "capture_bus", "ok": True, "detail": "ready"},
            ],
        }


def test_health_state_frame_and_axes_crud(tmp_path: Path) -> None:
    rt = FakeRuntime(tmp_path)
    app = create_app(runtime=rt, static_dir=str(tmp_path / "no_dist"))

    with TestClient(app) as client:
        assert rt.started is True

        r = client.get("/healthz")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["version"] == waa.__version__
        assert isinstance(body["admin"], bool)

        r = client.get("/api/frame")
        assert r.status_code == 200
        assert r.json()["frame"] == 120

        r = client.get("/api/state")
        assert r.status_code == 200
        assert r.json()["axis"]["meta"]["name"] == "初始测试轴"

        r = client.get("/api/axes")
        assert r.status_code == 200
        assert len(r.json()["files"]) == 1

        # New axis
        r = client.post("/api/axes/new", json={"name": "新轴", "stage_code": "1-7"})
        assert r.status_code == 200
        assert r.json()["axis"]["meta"]["name"] == "新轴"
        assert r.json()["map"]["code"] == "1-7"

        # Update current axis
        updated_payload = r.json()["axis"]
        updated_payload["actions"] = [
            {
                "id": "act_u1",
                "frame": 150,
                "frame_end": None,
                "kind": "deploy",
                "unit": "银灰",
                "alias": None,
                "pos": "E5",
                "dir": "left",
                "enabled": True,
                "when": "cost >= 18",
                "rate_mode": None,
                "rate_percent": None,
                "note": "",
            }
        ]
        r = client.put("/api/axes/current", json=updated_payload)
        assert r.status_code == 200
        assert r.json()["axis"]["actions"][0]["unit"] == "银灰"

        # Save & reload axis
        save_target = str(tmp_path / "my_axis.json")
        r = client.post("/api/axes/save", json={"path": save_target})
        assert r.status_code == 200
        assert r.json()["path"] == save_target
        assert os.path.isfile(save_target)

        r = client.post("/api/axes/load", json={"path": save_target})
        assert r.status_code == 200
        assert r.json()["axis"]["actions"][0]["unit"] == "银灰"

        # Missing file load -> 404
        r = client.post("/api/axes/load", json={"path": str(tmp_path / "missing.json")})
        assert r.status_code == 404

        # AI prompt
        r = client.get("/api/axes/ai-prompt")
        assert r.status_code == 200
        assert "schema_version" in r.json()["prompt"]

    assert rt.shutdown_called is True


def test_import_json_valid_and_422_chinese_issues(tmp_path: Path) -> None:
    rt = FakeRuntime(tmp_path)
    app = create_app(runtime=rt, static_dir=str(tmp_path / "no_dist"))

    with TestClient(app) as client:
        # Invalid JSON syntax -> 422 with Chinese issues
        r = client.post("/api/axes/import-json", json={"raw": "{not valid json"})
        assert r.status_code == 422
        detail = r.json()["detail"]
        assert "JSON" in detail["message"]
        assert isinstance(detail["issues"], list) and len(detail["issues"]) >= 1

        # Schema error: negative frame & invalid kind -> 422 with Chinese issues
        bad_doc = json.dumps(
            {
                "schema_version": 1,
                "meta": {"name": "坏轴", "stage_code": "1-7"},
                "actions": [
                    {"id": "a1", "frame": -5, "kind": "unknown_kind"},
                ],
            },
            ensure_ascii=False,
        )
        r = client.post("/api/axes/import-json", json={"raw": bad_doc})
        assert r.status_code == 422
        detail = r.json()["detail"]
        assert "校验失败" in detail["message"]
        assert len(detail["issues"]) >= 2
        assert any("第 1 条动作" in issue for issue in detail["issues"])

        # Unsafe condition AST -> 422
        bad_cond = json.dumps(
            {
                "schema_version": 1,
                "meta": {"name": "危险条件"},
                "actions": [
                    {"id": "a1", "frame": 10, "kind": "skill", "unit": "银灰", "when": "__import__('os')"}
                ],
            }
        )
        r = client.post("/api/axes/import-json", json={"raw": bad_cond})
        assert r.status_code == 422
        assert len(r.json()["detail"]["issues"]) >= 1

        # Valid JSON -> 200
        good_doc = json.dumps(
            {
                "schema_version": 1,
                "meta": {"name": "AI导入轴", "stage_code": "1-7"},
                "actions": [
                    {
                        "id": "a1",
                        "frame": 30,
                        "kind": "deploy",
                        "unit": "桃金娘",
                        "pos": "D4",
                        "dir": "右",
                    }
                ],
            },
            ensure_ascii=False,
        )
        r = client.post("/api/axes/import-json", json={"raw": good_doc})
        assert r.status_code == 200
        assert r.json()["axis"]["actions"][0]["dir"] == "right"


def test_import_xlsx_json_and_multipart_upload_cleanup(tmp_path: Path) -> None:
    rt = FakeRuntime(tmp_path)
    app = create_app(runtime=rt, static_dir=str(tmp_path / "no_dist"))

    xlsx_path = tmp_path / "legacy.xlsx"
    xlsx_path.write_bytes(b"PK\x03\x04FAKE_XLSX_CONTENT")

    with TestClient(app) as client:
        # 1. JSON path mode
        r = client.post("/api/axes/import-xlsx", json={"path": str(xlsx_path)})
        assert r.status_code == 200
        assert r.json()["axis"]["meta"]["name"] == "老模板导入轴"
        assert r.json()["warnings"] == ["已自动忽略旧公式列"]

        # 2. multipart/form-data upload mode (without python-multipart dependency)
        upload_dir = Path(app_root()) / "out" / "uploads"
        before_files = set(upload_dir.glob("*")) if upload_dir.exists() else set()

        r = client.post(
            "/api/axes/import-xlsx",
            files={
                "file": (
                    "legacy_template.xlsx",
                    b"PK\x03\x04UPLOADED_XLSX",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert r.status_code == 200
        assert r.json()["axis"]["meta"]["name"] == "老模板导入轴"
        assert len(rt.imported_xlsx_paths) == 2
        uploaded_tmp = Path(rt.imported_xlsx_paths[-1])
        assert uploaded_tmp.parent == upload_dir
        assert not uploaded_tmp.exists(), "Temporary uploaded xlsx must be cleaned up"
        after_files = set(upload_dir.glob("*")) if upload_dir.exists() else set()
        assert after_files == before_files

        # Export report
        r = client.post("/api/axes/export-report", json={})
        assert r.status_code == 200
        assert Path(r.json()["path"]).is_file()


def test_run_controls_calibrate_cards_map_resources_selftest(tmp_path: Path) -> None:
    rt = FakeRuntime(tmp_path)
    app = create_app(runtime=rt, static_dir=str(tmp_path / "no_dist"))

    with TestClient(app) as client:
        # Map
        assert client.get("/api/map/1-7").status_code == 200
        assert client.get("/api/map/NO-SUCH-STAGE").status_code == 404

        # Run start/pause/resume/toggle/mark/stop
        r = client.post("/api/run/start", json={"start_frame": 200, "clock_mode": "hybrid"})
        assert r.status_code == 200
        assert rt.running is True
        assert rt.frame == 200
        assert rt.clock_mode == "hybrid"

        assert client.post("/api/run/pause").status_code == 200
        assert rt.manual_paused is True

        assert client.post("/api/run/resume").status_code == 200
        assert rt.manual_paused is False

        r = client.post("/api/run/toggle-pause")
        assert r.status_code == 200
        assert r.json()["manual_paused"] is True

        r = client.post("/api/run/mark")
        assert r.status_code == 200
        assert r.json()["frame"] == 200
        assert r.json()["action"]["id"] == "act_mark"

        assert client.post("/api/run/stop").status_code == 200
        assert rt.running is False

        # Calibrate clock
        r = client.post("/api/clock/calibrate", json={"frame": 300, "offset": -5, "mode": "logic_icon"})
        assert r.status_code == 200
        assert rt.frame == 295
        assert rt.clock_mode == "logic_icon"

        # Card preview & bind/unbind
        r = client.get("/api/cards/preview")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("image/jpeg")
        assert r.content.startswith(b"\xff\xd8")

        rt.preview_jpeg = None
        assert client.get("/api/cards/preview").status_code == 404

        r = client.post("/api/cards/bind", json={"unit": "桃金娘", "x": 10, "y": 20, "w": 64, "h": 64})
        assert r.status_code == 200
        assert "桃金娘" in r.json()["bindings"]

        r = client.delete("/api/cards/bind/桃金娘")
        assert r.status_code == 200
        assert "桃金娘" not in r.json()["bindings"]

        # Resources update & selftest
        r = client.post("/api/resources/update", json={"force": True})
        assert r.status_code == 200
        assert r.json()["status"] == "up-to-date"

        r = client.get("/api/selftest")
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert len(r.json()["checks"]) == 2


def test_websocket_receives_state_and_threadsafe_events(tmp_path: Path) -> None:
    rt = FakeRuntime(tmp_path)
    app = create_app(
        runtime=rt,
        static_dir=str(tmp_path / "no_dist"),
        broadcast_interval_s=0.02,
    )

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            # First frame should be an immediate state snapshot
            first = ws.receive_json()
            assert first["type"] == "state"
            assert first["payload"]["clock"]["frame"] == 120
            # Heavy axis document should not be duplicated in 20Hz WS state stream
            assert "axis" not in first["payload"]

            # Publish a RuntimeEvent from a separate OS thread via EventBus
            def _emit_from_worker() -> None:
                time.sleep(0.03)
                rt.event_bus.publish("action_done", action_id="act_0001", actual_frame=121)

            worker = threading.Thread(target=_emit_from_worker)
            worker.start()

            received_event = None
            for _ in range(25):
                msg = ws.receive_json()
                if msg.get("type") == "event":
                    received_event = msg
                    break

            worker.join(timeout=2.0)
            assert received_event is not None
            assert received_event["payload"]["kind"] == "action_done"
            assert received_event["payload"]["data"]["action_id"] == "act_0001"
            assert received_event["payload"]["data"]["actual_frame"] == 121


def test_static_frontend_hosting_present_and_missing(tmp_path: Path) -> None:
    rt = FakeRuntime(tmp_path)

    # 1. Missing web/dist -> friendly Chinese hint page
    app_missing = create_app(runtime=rt, static_dir=str(tmp_path / "missing_dist"))
    with TestClient(app_missing) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert "npm run build" in r.text

    # 2. Present web/dist -> serves index.html, /assets/*, and SPA fallback
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><body><h1>WAA v2 SPA</h1></body></html>",
        encoding="utf-8",
    )
    (assets / "bundle.js").write_text("console.log('waa-v2');", encoding="utf-8")

    app_static = create_app(runtime=rt, static_dir=str(dist))
    with TestClient(app_static) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert "WAA v2 SPA" in r.text

        r = client.get("/assets/bundle.js")
        assert r.status_code == 200
        assert "waa-v2" in r.text

        # SPA client-side route falls back to index.html
        r = client.get("/editor/1-7")
        assert r.status_code == 200
        assert "WAA v2 SPA" in r.text

        # Unknown /api/* path must still 404 (not return index.html)
        r = client.get("/api/does-not-exist")
        assert r.status_code == 404


def test_frame_window_helpers_handle_valid_and_offline() -> None:
    # Legacy payload compatibility (`time` + `cost`)
    frame, t_str, cost, alpha = frame_window.parse_frame_payload(
        {"frame": 90, "time": "3.00s", "cost": "24", "alpha": 0.75}
    )
    assert (frame, t_str, cost, alpha) == ("90", "3.00s", "24", 0.75)

    # Current `/api/frame` payload (`time_text`, `cost_phase`, `uncertainty`)
    frame2, t_str2, cost2, alpha2 = frame_window.parse_frame_payload(
        {
            "frame": 240,
            "uncertainty": 3,
            "time_text": "00:08:00",
            "cost_phase": "15/30",
            "in_battle": True,
        }
    )
    assert (frame2, t_str2, cost2, alpha2) == ("240~243", "00:08:00", "15/30", None)

    # Missing `time_text`/`time` formats integer `frame` as mm:ss:ff (30fps), empty `cost_phase` -> "—"
    frame3, t_str3, cost3, alpha3 = frame_window.parse_frame_payload(
        {
            "frame": 240,
            "uncertainty": 0,
            "cost_phase": "",
            "in_battle": True,
        }
    )
    assert (frame3, t_str3, cost3, alpha3) == ("240", "00:08:00", "—", None)

    # Offline / invalid port degrades gracefully to dashes without raising
    offline = frame_window.fetch_frame_state("http://127.0.0.1:1/api/frame", timeout_s=0.1)
    assert offline == ("—", "—", "—", None)


def test_recording_start_stop_and_conflict_while_running(tmp_path: Path) -> None:
    rt = FakeRuntime(tmp_path)
    app = create_app(runtime=rt, static_dir=str(tmp_path / "no_dist"))

    with TestClient(app) as client:
        # Initial state has recording=False, recorded_count=0
        st = client.get("/api/state").json()
        assert st["recording"] is False
        assert st["recorded_count"] == 0

        # Start recording when idle -> 200
        r = client.post("/api/record/start")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["recording"] is True
        assert body["recorded_count"] == 0
        assert rt.recording is True

        # Simulate recorded operations updating count
        rt.recorded_count = 3
        st = client.get("/api/state").json()
        assert st["recording"] is True
        assert st["recorded_count"] == 3

        # Stop recording -> 200 with final count
        r = client.post("/api/record/stop")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["recording"] is False
        assert body["recorded_count"] == 3
        assert rt.recording is False

        # Start recording while axis is running -> 409 Conflict
        assert client.post("/api/run/start", json={}).status_code == 200
        r = client.post("/api/record/start")
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert "运行中" in detail["message"]
        assert rt.recording is False


def test_resources_update_forwards_mirror_and_async_run_and_legacy_compat(
    tmp_path: Path,
) -> None:
    rt = FakeRuntime(tmp_path)
    app = create_app(runtime=rt, static_dir=str(tmp_path / "no_dist"))

    with TestClient(app) as client:
        # Async mode with preset mirror
        r = client.post(
            "/api/resources/update",
            json={"force": True, "mirror": "ghfast", "async_run": True},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["started"] is True
        assert body["mirror"] == "ghfast"
        assert rt.resource_update_calls[-1] == {
            "force": True,
            "mirror": "ghfast",
            "async_run": True,
        }

        # Sync mode with custom mirror prefix
        r = client.post(
            "/api/resources/update",
            json={"force": False, "mirror": "https://mirror.example.com/", "async_run": False},
        )
        assert r.status_code == 200
        assert r.json()["status"] == "up-to-date"
        assert rt.resource_update_calls[-1] == {
            "force": False,
            "mirror": "https://mirror.example.com/",
            "async_run": False,
        }

    # Legacy runtime accepting only `force` remains compatible
    class LegacyRuntime(FakeRuntime):
        def update_resources(self, force: bool = True) -> dict[str, Any]:  # type: ignore[override]
            return {"status": "up-to-date", "force": force, "legacy": True}

    legacy_rt = LegacyRuntime(tmp_path)
    legacy_app = create_app(runtime=legacy_rt, static_dir=str(tmp_path / "no_dist"))
    with TestClient(legacy_app) as client:
        r = client.post(
            "/api/resources/update",
            json={"force": True, "mirror": "ghfast", "async_run": True},
        )
        assert r.status_code == 200
        assert r.json()["legacy"] is True
        assert r.json()["force"] is True
