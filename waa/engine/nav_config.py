"""自动重进的开发配置 ``out/nav_dev.json``：读取并做启动前检查。

规则见 ``docs/stage_nav_plan.md`` 第 6 节。没文件或 ``auto_restart`` 为 false 时一切照旧。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .nav_policy import REF_H, REF_W, Target, TargetError, missing_glyph_text, resolve_target


class NavConfigError(Exception):
    """配置不合格；消息直接给用户看。"""


@dataclass(frozen=True)
class NavConfig:
    auto_restart: bool
    practice: bool = True
    leak_limit: int = 1  # 扣多少点血就放弃重开（决定 10）


def load_levels(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TargetError(f"读不到关卡资料 {path}：{exc}") from exc
    return [lv for lv in data if isinstance(lv, dict)]


def read_nav_config(path: Path | str) -> NavConfig | None:
    """没文件返回 None；文件坏了或值不是 true/false 就报错。"""
    path = Path(path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NavConfigError(f"{path.name} 读不懂：{exc}") from exc
    return parse_nav_config(data, path.name)


def parse_nav_config(data: Any, name: str = "nav_dev.json") -> NavConfig:
    """检查一份配置的值；网页保存时也走这里。"""
    if not isinstance(data, dict):
        raise NavConfigError(f"{name} 最外层要是 {{...}}")
    path = Path(name)
    values = {}
    for key, default in (("auto_restart", False), ("practice", True)):
        value = data.get(key, default)
        if not isinstance(value, bool):
            raise NavConfigError(f"{path.name} 里 {key} 要写 true 或 false，现在是 {value!r}")
        values[key] = value
    limit = data.get("leak_limit", 1)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise NavConfigError(f"{path.name} 里 leak_limit 要写 1 以上的整数，现在是 {limit!r}")
    return NavConfig(**values, leak_limit=limit)


def check_auto_restart(
    cfg: NavConfig,
    *,
    stage_code: str,
    end_pause: bool,
    levels_path: Path | str,
    make_detector: Callable[[], Any],
    client_size: Callable[[], tuple[int, int]],
) -> Target:
    """自动重进开着时的启动检查；第一条不合格就报错。"""
    if not cfg.practice:
        raise NavConfigError("首版只支持演习，practice 不能写 false")
    if end_pause:
        raise NavConfigError("轴设置开了「结束后暂停」，和自动重进冲突，请先关掉")
    try:
        target = resolve_target(load_levels(Path(levels_path)), stage_code)
    except TargetError as exc:
        raise NavConfigError(str(exc)) from exc
    missing = missing_glyph_text(make_detector(), target.code)
    if missing is not None:
        raise NavConfigError(f"{target.code} 还缺字模，认不全：{missing}")
    w, h = client_size()
    if (w, h) != (REF_W, REF_H):
        raise NavConfigError(f"游戏画面是 {w}x{h}，不是 {REF_W}x{REF_H}")
    return target


def write_nav_config(path: Path | str, cfg: NavConfig) -> None:
    """网页保存：整份写回（只有这三项）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"auto_restart": cfg.auto_restart, "practice": cfg.practice, "leak_limit": cfg.leak_limit}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
