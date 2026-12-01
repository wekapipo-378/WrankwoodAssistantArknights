"""End-to-end integration tests with REAL WaaRuntime + FastAPI + web/dist + architecture guardrails."""

from __future__ import annotations

import ast
import os

from fastapi.testclient import TestClient

from waa.engine import WaaRuntime
from waa.paths import app_root
from waa.server import create_app


def _make_runtime(tmp_path) -> WaaRuntime:
    return WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        enable_hotkeys=False,
        auto_discover_window=False,
    )


def test_real_runtime_full_http_and_ws_flow(tmp_path):
    rt = _make_runtime(tmp_path)
    static_dir = os.path.join(app_root(), "web", "dist")
    app = create_app(runtime=rt, static_dir=static_dir)

    with TestClient(app) as client:
        # 1. Static built Vue 3 WebUI served at /
        r_index = client.get("/")
        assert r_index.status_code == 200
        assert "<html" in r_index.text.lower()

        # 2. Health & selftest & frame & state
        assert client.get("/healthz").json()["ok"] is True
        st = client.get("/api/state").json()
        assert st["phase"]
        assert "clock" in st and "ocr" in st

        fr = client.get("/api/frame").json()
        assert "time_text" in fr and "source" in fr

        sf = client.get("/api/selftest").json()
        assert isinstance(sf["checks"], list) and len(sf["checks"]) >= 5

        # 3. Create new axis -> F5 mark -> edit -> save -> export report
        r_new = client.post("/api/axes/new", json={"name": "E2E测试轴", "stage_code": "1-7"})
        assert r_new.status_code == 200
        doc = r_new.json()["axis"]
        assert doc["meta"]["name"] == "E2E测试轴"

        r_mark = client.post("/api/run/mark")
        assert r_mark.status_code == 200
        marked = r_mark.json()["action"]
        assert marked["id"].startswith("act_")

        r_save = client.post("/api/axes/save", json={"path": str(tmp_path / "axes" / "e2e.json")})
        assert r_save.status_code == 200
        assert os.path.isfile(r_save.json()["path"])

        r_rep = client.post(
            "/api/axes/export-report",
            json={"path": str(tmp_path / "report.xlsx")},
        )
        assert r_rep.status_code == 200
        assert os.path.isfile(r_rep.json()["path"])

        # 4. AI prompt & JSON import (valid + invalid 422)
        prompt = client.get("/api/axes/ai-prompt").json()["prompt"]
        assert "schema_version" in prompt

        r_bad = client.post("/api/axes/import-json", json={"raw": '{"schema_version": 1, "actions": [{"frame": -5, "kind": "deploy"}]}'})
        assert r_bad.status_code == 422
        assert r_bad.json()["detail"]["issues"]

        # 5. Import real shipped WAA standard template .xlsx
        tpl_path = os.path.join(app_root(), "waa", "templates", "WAA_标准模板.xlsx")
        assert os.path.isfile(tpl_path)
        r_xlsx = client.post("/api/axes/import-xlsx", json={"path": tpl_path})
        assert r_xlsx.status_code == 200
        assert r_xlsx.json()["axis"]["schema_version"] == 1

        # 6. WebSocket receives live state & published event
        with client.websocket_connect("/ws") as ws:
            msg = ws.receive_json()
            assert msg["type"] in ("state", "event")
            rt.event_bus.publish("e2e_ping", ok=True)
            seen_ping = False
            for _ in range(10):
                m = ws.receive_json()
                if m.get("type") == "event" and m["payload"].get("kind") == "e2e_ping":
                    seen_ping = True
                    break
            assert seen_ping


def test_architectural_red_lines():
    """Enforce AGENTS.md architectural invariants across the entire waa/ package."""
    root = os.path.join(app_root(), "waa")
    assert not os.path.exists(os.path.join(root, "core")), "Legacy waa/core/ must be removed"

    layer_rank = {
        "domain": 0,
        "io": 1,
        "platform": 1,
        "resources": 1,
        "perception": 2,
        "clock": 2,
        "engine": 3,
        "server": 4,
    }
    wgc_instantiations = []

    for dp, _, fns in os.walk(root):
        for fn in fns:
            if not fn.endswith(".py"):
                continue
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            pkg = rel.split("/")[0] if "/" in rel else ""
            with open(full, encoding="utf-8") as fh:
                src = fh.read()

            # Red line 1: No win32com imports anywhere
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith("win32com"), f"win32com forbidden: {rel}"
                        assert not alias.name.startswith("waa.core"), f"waa.core forbidden: {rel}"
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    assert not mod.startswith("win32com"), f"win32com forbidden: {rel}"
                    assert not mod.startswith("waa.core"), f"waa.core forbidden: {rel}"
                    # Red line 6: One-way layering
                    if pkg in layer_rank and node.level >= 2 and mod:
                        target_pkg = mod.split(".")[0]
                        if target_pkg in layer_rank:
                            assert layer_rank[target_pkg] <= layer_rank[pkg], (
                                f"Upward import violation: {rel} imports {mod}"
                            )
                    if pkg in layer_rank and mod.startswith("waa."):
                        target_pkg = mod.split(".")[1]
                        if target_pkg in layer_rank:
                            assert layer_rank[target_pkg] <= layer_rank[pkg], (
                                f"Upward import violation: {rel} imports {mod}"
                            )

            # Red line 2: Single WindowsCapture instantiation site
            if "WindowsCapture(" in src:
                wgc_instantiations.append(rel)

            # Red line 3: No global _last_vscale
            assert "_last_vscale" not in src, f"_last_vscale forbidden: {rel}"

    assert wgc_instantiations == ["platform/capture_bus.py"], (
        f"WindowsCapture must only be instantiated in platform/capture_bus.py, got {wgc_instantiations}"
    )
