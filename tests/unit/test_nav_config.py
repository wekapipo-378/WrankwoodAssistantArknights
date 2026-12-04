"""步骤 5-5a：读 out/nav_dev.json，自动重进不合格就拒绝启动。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from waa.domain.axis import AxisDocument, AxisMeta
from waa.engine import WaaRuntime
from waa.engine.nav_config import (
    NavConfig,
    NavConfigError,
    check_auto_restart,
    load_levels,
    read_nav_config,
)
from waa.engine.nav_policy import Target, TargetError

LEVELS = [
    {"code": "1-7", "stageId": "main_01-07", "name": "暴君"},
    {"code": "TR-1", "stageId": "tr_01", "name": "训练"},
]


class FakeDetector:
    def __init__(self, missing: dict[str, list[str]] | None = None) -> None:
        self._missing = missing or {}

    def missing_glyphs(self, code: str, glyph_set: str) -> list[str]:
        return self._missing.get(glyph_set, [])


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _levels(tmp_path: Path) -> Path:
    return _write(tmp_path, "levels.json", json.dumps(LEVELS, ensure_ascii=False))


def _check(tmp_path: Path, **kw: Any) -> Target:
    args: dict[str, Any] = {
        "stage_code": "1-7",
        "end_pause": False,
        "levels_path": _levels(tmp_path),
        "make_detector": FakeDetector,
        "client_size": lambda: (1920, 1080),
    }
    args.update(kw)
    cfg = args.pop("cfg", NavConfig(auto_restart=True, practice=True))
    return check_auto_restart(cfg, **args)


# ---- 读配置 ----


def test_no_file_means_off(tmp_path: Path) -> None:
    assert read_nav_config(tmp_path / "nav_dev.json") is None


def test_auto_restart_false(tmp_path: Path) -> None:
    cfg = read_nav_config(_write(tmp_path, "nav_dev.json", '{"auto_restart": false}'))
    assert cfg == NavConfig(auto_restart=False, practice=True)


def test_practice_defaults_true(tmp_path: Path) -> None:
    cfg = read_nav_config(_write(tmp_path, "nav_dev.json", '{"auto_restart": true}'))
    assert cfg == NavConfig(auto_restart=True, practice=True)


@pytest.mark.parametrize(
    "text",
    [
        "{auto_restart: true",
        "[true]",
        '{"auto_restart": "yes"}',
        '{"auto_restart": true, "practice": 1}',
    ],
)
def test_broken_json_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises(NavConfigError):
        read_nav_config(_write(tmp_path, "nav_dev.json", text))


# ---- 启动检查 ----


def test_all_ok(tmp_path: Path) -> None:
    assert _check(tmp_path) == Target("1-7", "暴君")


def test_practice_false_rejected(tmp_path: Path) -> None:
    with pytest.raises(NavConfigError, match="演习"):
        _check(tmp_path, cfg=NavConfig(auto_restart=True, practice=False))


def test_end_pause_rejected(tmp_path: Path) -> None:
    with pytest.raises(NavConfigError, match="结束后暂停"):
        _check(tmp_path, end_pause=True)


def test_not_main_rejected(tmp_path: Path) -> None:
    with pytest.raises(NavConfigError, match="主线"):
        _check(tmp_path, stage_code="TR-1")


def test_missing_glyph_rejected(tmp_path: Path) -> None:
    with pytest.raises(NavConfigError, match="字模"):
        _check(tmp_path, make_detector=lambda: FakeDetector({"map": ["7"]}))


def test_wrong_resolution_rejected(tmp_path: Path) -> None:
    with pytest.raises(NavConfigError, match="1920x1080"):
        _check(tmp_path, client_size=lambda: (1280, 720))


def test_load_levels_moved(tmp_path: Path) -> None:
    assert load_levels(_levels(tmp_path))[0]["code"] == "1-7"
    with pytest.raises(TargetError):
        load_levels(tmp_path / "none.json")


# ---- runtime：拒绝时不建调度器 ----


class _FakeBus:
    hwnd = 1


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[WaaRuntime, list[int]]:
    rt = WaaRuntime(
        axes_dir=str(tmp_path / "axes"),
        enable_hotkeys=False,
        auto_discover_window=False,
        auto_update_resources=False,
    )
    rt._doc = AxisDocument(meta=AxisMeta(name="t", stage_code="1-7"))  # 默认「结束后暂停」开着
    rt._nav_dev_path = str(tmp_path / "nav_dev.json")
    monkeypatch.setattr(type(rt._clock_pump), "capture_bus", property(lambda _s: _FakeBus()))
    calls: list[int] = []

    def fake_prepare(*_a: Any, **_k: Any) -> Any:
        calls.append(1)
        raise RuntimeError("已建调度器")

    monkeypatch.setattr(rt, "_prepare_round", fake_prepare)
    return rt, calls


def test_runtime_rejects_before_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, calls = _runtime(tmp_path, monkeypatch)
    _write(tmp_path, "nav_dev.json", '{"auto_restart": true}')
    with pytest.raises(RuntimeError, match="自动重进不能启动.*结束后暂停"):
        rt.start_run()
    assert calls == []


def test_runtime_no_file_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, calls = _runtime(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="已建调度器"):
        rt.start_run()
    assert calls == [1]
