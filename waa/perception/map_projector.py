"""3D perspective map projection & WebUI map payload serialization.

CRITICAL GEOMETRY INVARIANT (AGENTS.md Red Line #3):
Arknights map projection is calibrated strictly against `CALIBRATED_ASPECT = 16 / 9`.
NEVER recalculate the projection matrix with `1.6` for 16:10 viewports — doing so
shifts left-side tiles horizontally by ~60px on real 16:10 gameplay captures.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
from typing import Any

import numpy as np

from ..resources.manager import LEVELS_PATH, RESOURCE_LOCK

# Fixed 16:9 calibration aspect ratio (mandatory for both 16:9 and 16:10 viewports)
CALIBRATED_ASPECT: float = 16.0 / 9.0

_POS_RE = re.compile(r"^\s*([A-Za-z])(\d+)\s*$")

_level_index_cache: dict[str, tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]] = {}


def _load_level_index(
    levels_path: str = LEVELS_PATH,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    key = os.path.normcase(os.path.abspath(levels_path))
    with RESOURCE_LOCK:
        cached = _level_index_cache.get(key)
        if cached is not None:
            return cached
        if not os.path.isfile(levels_path):
            raise FileNotFoundError(
                f"找不到本地地图数据: {levels_path}；请检查 out/ArknightsGameResource"
            )
        with open(levels_path, encoding="utf-8") as fh:
            levels = json.load(fh)
        by_code: dict[str, dict[str, Any]] = {}
        by_name: dict[str, dict[str, Any]] = {}
        for level in levels:
            if not isinstance(level, dict):
                continue
            code = str(level.get("code") or "").strip()
            name = str(level.get("name") or "").strip()
            if code:
                by_code.setdefault(code, level)
            if name:
                by_name.setdefault(name, level)
        pair = (by_code, by_name)
        _level_index_cache[key] = pair
        return pair


def clear_map_cache() -> None:
    """Clear in-process `levels.json` lookup caches."""
    with RESOURCE_LOCK:
        _level_index_cache.clear()


def load_map_by_code(
    map_code: str,
    *,
    levels_path: str = LEVELS_PATH,
) -> dict[str, Any]:
    """Load a deep copy of a stage definition from local `levels.json` by code or name."""
    with RESOURCE_LOCK:
        by_code, by_name = _load_level_index(levels_path=levels_path)
        key = str(map_code or "").strip()
        level = by_code.get(key) or by_name.get(key)
        if level is None:
            raise KeyError(f"本地 levels.json 里没有地图代号: {map_code}")
        return copy.deepcopy(level)


def convert_position(pos: str, height: int, width: int) -> tuple[int, int]:
    """Convert prts-plus tile notation (e.g. `'D2'`) to `(x_col, y_row)`.

    Matches prts-plus convention:
      - Letter `'A'` is the bottom row (`y_row = height - 1`), increasing upwards.
      - Number `'1'` is the leftmost column (`x_col = 0`), increasing rightwards.
      - Example for `height=7`: `convert_position('D2', 7, 10) == (1, 3)`.
      - Indexing projected views uses `view[y_row][x_col]`.
    """
    m = _POS_RE.match(str(pos or ""))
    if not m:
        raise ValueError(f"无效格子坐标: {pos!r}")
    letter = m.group(1).upper()
    col_1based = int(m.group(2))
    x_col = col_1based - 1
    y_row = int(height) - 1 - (ord(letter) - ord("A"))
    if width > 0 and not (0 <= x_col < int(width)):
        raise ValueError(f"格子列超出地图范围: {pos!r} (width={width})")
    if height > 0 and not (0 <= y_row < int(height)):
        raise ValueError(f"格子行超出地图范围: {pos!r} (height={height})")
    return (x_col, y_row)


def transform_map_to_view(
    level: dict[str, Any],
    side: bool,
) -> list[list[tuple[float, float]]]:
    """Project every map tile to normalized screen coordinates `(rx, ry)` in `[0, 1]`.

    Always uses `CALIBRATED_ASPECT = 16 / 9` (forbids 1.6 recalculation on 16:10).
    Returns a 2D list indexed as `view[row][col]` with shape `[height][width]`.
    """
    degree = math.pi / 180.0
    height = int(level["height"])
    width = int(level["width"])
    x, y, z = level["view"][1 if side else 0]

    transform = np.array(
        [
            [1.0, 0.0, 0.0, -float(x)],
            [0.0, 1.0, 0.0, -float(y)],
            [0.0, 0.0, 1.0, -float(z)],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    perspective = np.array(
        [
            [1.0 / CALIBRATED_ASPECT / math.tan(20.0 * degree), 0.0, 0.0, 0.0],
            [0.0, 1.0 / math.tan(20.0 * degree), 0.0, 0.0],
            [0.0, 0.0, -(1000.0 + 0.3) / (1000.0 - 0.3), -(1000.0 * 0.3 * 2.0) / (1000.0 - 0.3)],
            [0.0, 0.0, -1.0, 0.0],
        ],
        dtype=np.float64,
    )
    rotate_x = np.array(
        [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, math.cos(30.0 * degree), -math.sin(30.0 * degree), 0.0],
            [0.0, -math.sin(30.0 * degree), -math.cos(30.0 * degree), 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    rotate_y = np.array(
        [
            [math.cos(10.0 * degree), 0.0, math.sin(10.0 * degree), 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [-math.sin(10.0 * degree), 0.0, math.cos(10.0 * degree), 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    final = (
        perspective @ rotate_x @ rotate_y @ transform
        if side
        else perspective @ rotate_x @ transform
    )

    out: list[list[tuple[float, float]]] = []
    for i in range(height):
        row: list[tuple[float, float]] = []
        for j in range(width):
            tile = level["tiles"][i][j]
            height_type = float(tile.get("heightType", 0))
            point = np.array(
                [
                    j - (width - 1) / 2.0,
                    (height - 1) / 2.0 - i,
                    height_type * -0.4,
                    1.0,
                ],
                dtype=np.float64,
            )
            view = final @ point
            view = view / view[3]
            view = (view + 1.0) / 2.0
            row.append((float(view[0]), float(1.0 - view[1])))
        out.append(row)
    return out


class MapProjector:
    """Single-stage 16:9 calibrated map projector and WebUI Canvas payload builder."""

    def __init__(self, level: dict[str, Any]) -> None:
        self._level = copy.deepcopy(level)
        self.code: str = str(self._level.get("code") or "")
        self.name: str = str(self._level.get("name") or "")
        self.width: int = int(self._level["width"])
        self.height: int = int(self._level["height"])
        self.view_front: list[list[tuple[float, float]]] = transform_map_to_view(
            self._level, side=False
        )
        self.view_side: list[list[tuple[float, float]]] = transform_map_to_view(
            self._level, side=True
        )

    @classmethod
    def from_code(
        cls,
        map_code: str,
        *,
        levels_path: str = LEVELS_PATH,
    ) -> MapProjector:
        return cls(load_map_by_code(map_code, levels_path=levels_path))

    @property
    def level(self) -> dict[str, Any]:
        return self._level

    def tile_label(self, x_col: int, y_row: int) -> str:
        """Inverse of `convert_position`: `(x_col, y_row)` -> `'D2'`."""
        letter = chr(ord("A") + (self.height - 1 - int(y_row)))
        return f"{letter}{int(x_col) + 1}"

    def view_for_tile(
        self, tile_pos: tuple[int, int]
    ) -> tuple[tuple[float, float], tuple[float, float]]:
        """Look up `(view_front, view_side)` for a `(x_col, y_row)` `tile_pos`."""
        x_col, y_row = int(tile_pos[0]), int(tile_pos[1])
        if not (0 <= x_col < self.width and 0 <= y_row < self.height):
            raise ValueError(
                f"tile_pos {tile_pos} out of bounds ({self.width}x{self.height})"
            )
        return self.view_front[y_row][x_col], self.view_side[y_row][x_col]

    def query(
        self, pos: str
    ) -> tuple[tuple[int, int], tuple[float, float], tuple[float, float]]:
        """Query a tile string (e.g. `'D2'`) -> `(tile_pos, view_front, view_side)`."""
        tile_pos = convert_position(pos, self.height, self.width)
        vf, vs = self.view_for_tile(tile_pos)
        return tile_pos, vf, vs

    def nearest_pos(
        self,
        rx: float,
        ry: float,
        *,
        side: bool = False,
        max_dist: float = 0.085,
    ) -> tuple[str, tuple[int, int], float] | None:
        """Inverse-project normalized coordinates `(rx, ry)` to the nearest map tile.

        Uses `view_side` (`side=True`, slanted drag-deploy view) or `view_front`
        (`side=False`, standard/unit-selection view). Returns `(pos_label, (col, row), dist)`
        when the closest tile center is within `max_dist`, otherwise `None`.
        """
        view = self.view_side if side else self.view_front
        best_dist = float("inf")
        best_col = -1
        best_row = -1
        target_x = float(rx)
        target_y = float(ry)
        for row_idx in range(self.height):
            row = view[row_idx]
            for col_idx in range(self.width):
                px, py = row[col_idx]
                dist = math.hypot(px - target_x, py - target_y)
                if dist < best_dist:
                    best_dist = dist
                    best_col = col_idx
                    best_row = row_idx
        if best_col < 0 or best_dist > float(max_dist):
            return None
        return (self.tile_label(best_col, best_row), (best_col, best_row), best_dist)

    def to_web_payload(self) -> dict[str, Any]:
        """Serialize stage map geometry and tile metadata for WebUI Canvas rendering."""
        tiles_grid: list[list[dict[str, Any]]] = []
        tile_types: dict[str, dict[str, Any]] = {}

        raw_tiles = self._level.get("tiles") or []
        for i in range(self.height):
            row_payload: list[dict[str, Any]] = []
            for j in range(self.width):
                raw = raw_tiles[i][j] if i < len(raw_tiles) and j < len(raw_tiles[i]) else {}
                tile_key = str(raw.get("tileKey") or "tile_empty")
                height_type = int(raw.get("heightType", 0))
                buildable_type = raw.get("buildableType", 0)
                vf = self.view_front[i][j]
                vs = self.view_side[i][j]
                row_payload.append(
                    {
                        "pos": self.tile_label(j, i),
                        "row": i,
                        "col": j,
                        "tile_pos": [j, i],
                        "tile_key": tile_key,
                        "height_type": height_type,
                        "buildable_type": buildable_type,
                        "view_front": [round(vf[0], 6), round(vf[1], 6)],
                        "view_side": [round(vs[0], 6), round(vs[1], 6)],
                    }
                )
                meta = tile_types.get(tile_key)
                if meta is None:
                    tile_types[tile_key] = {
                        "height_type": height_type,
                        "buildable_type": buildable_type,
                        "count": 1,
                    }
                else:
                    meta["count"] += 1
            tiles_grid.append(row_payload)

        return {
            "code": self.code,
            "name": self.name,
            "width": self.width,
            "height": self.height,
            "aspect": CALIBRATED_ASPECT,
            "tiles": tiles_grid,
            "tile_types": tile_types,
        }
