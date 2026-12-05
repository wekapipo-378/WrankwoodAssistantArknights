"""步骤 6-④ 查出来的动作判断问题：认卡、选中上移、同一局头像缓存、面板名字。

数字都来自实机截图（2026-12-04，1-7 演习，1920x1080）：
- 12 张卡时间距 107 像素（标准 1280 宽下），10 张时约 118.5；卡多了只是挤，头像本身不缩小；
- 选中的卡「C」费用标记比别的卡高 13 像素（592 -> 579）；
- 真卡对自己的头像 >= 0.938，别人的卡对它 <= 0.727（伊内丝的卡对「芬」0.705）；
- Castle-3 面板 OCR：第一行「Castle-3」，后面有「wLV30」「法 抗 O」等。
"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from waa.perception.card_detector import (
    FLAG_TEMPLATE_PATH,
    OPER_AVATAR_MOVE,
    OPER_CLICK_MOVE,
    STANDARD_FLAG_PITCH,
    CardDetector,
)
from waa.perception.ocr_service import parse_hud_lines

PITCH = 107.0  # 实机 1920x1080 的卡片间距（标准 1280 宽）


def _pattern(seed: int, size: int = 60) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(30, 220, size=(size, size, 3), dtype=np.uint8)
    cv2.circle(base, (size // 3, size // 3), size // 5, (240, 240, 240), -1)
    cv2.rectangle(base, (size // 2, size // 2), (size - 4, size - 4), (20, 20, 20), -1)
    return base


def _card_row(
    pats: list[np.ndarray], *, raised: int | None = None, pitch: float = PITCH
) -> np.ndarray:
    """1280x720 画面，底部一排卡；``raised`` 号卡的标记和头像整体上移 13 像素（选中）。

    头像固定 60 像素（卡多了只挤不缩），位置按间距比例摆（和识别程序算法一致）。
    """
    scale = pitch / STANDARD_FLAG_PITCH
    flag = cv2.imread(FLAG_TEMPLATE_PATH, cv2.IMREAD_GRAYSCALE)
    assert flag is not None
    fh, fw = flag.shape[:2]
    mask = flag > 0
    frame = np.full((720, 1280, 3), 20, dtype=np.uint8)
    for i, pat in enumerate(pats):
        fx = int(round(300 + i * pitch))
        fy = 579 if i == raised else 592
        ax = int(round(fx + (OPER_CLICK_MOVE[0] + OPER_AVATAR_MOVE[0]) * scale))
        ay = int(round(fy + (OPER_CLICK_MOVE[1] + OPER_AVATAR_MOVE[1]) * scale))
        frame[ay : ay + 60, ax : ax + 60] = pat
        frame[fy : fy + 12, fx : fx + 12] = (150, 150, 150)
        p = frame[fy : fy + fh, fx : fx + fw]
        p[mask] = cv2.cvtColor(flag, cv2.COLOR_GRAY2BGR)[mask]
    return frame


def _detector(tmp_path: Path, avatars: dict[str, np.ndarray]) -> CardDetector:
    avatar_dir = tmp_path / "avatar"
    avatar_dir.mkdir()
    mapping = {}
    for i, (name, pat) in enumerate(avatars.items()):
        frag = f"char_{i:03d}_x"
        mapping[name] = frag
        big = np.full((120, 120, 3), 50, dtype=np.uint8)
        big[30:90, 30:90] = pat
        cv2.imwrite(str(avatar_dir / f"{frag}.png"), big)
    mapping_path = tmp_path / "operator_mapping.json"
    mapping_path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
    return CardDetector(
        avatar_root=str(avatar_dir),
        mapping_path=str(mapping_path),
        cache_path=str(tmp_path / "cache.npz"),
    )


# ---- 卡片 ----


def _smooth(seed: int, size: int = 60) -> np.ndarray:
    """像卡面头像那样平滑但有细节的图案（尺寸对不上时分数会明显掉）。"""
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 255, size=(size // 4, size // 4, 3), dtype=np.uint8)
    return cv2.resize(small, (size, size), interpolation=cv2.INTER_CUBIC)


def _identity(det: CardDetector, frame: np.ndarray, idx: int, scope: list[str]) -> tuple[str | None, float]:
    from waa.perception import card_detector as cd

    strip, yo = cd._crop_bottom_strip_standard(frame)
    gray = cd._to_gray(strip)
    cards = cd._operator_cards_in_strip(strip, yo, strip_gray=gray)
    return det._best_card_identity(gray, cards[idx], det._get_scoped_card_templates(scope), y_offset=yo)


@pytest.mark.parametrize("pitch_seen, pitch_later", [(107.0, 107.0), (107.0, 118.5), (118.5, 107.0)])
def test_live_cache_still_matches_same_card(tmp_path: Path, pitch_seen: float, pitch_later: float) -> None:
    """找到一次后存的「同一局头像」，再拿去核对同一张卡必须对得上，卡数变了（间距变了）也一样。

    实机 12 张卡时按间距剪出 54 像素再拉成 40，同一张卡只配上 0.67，第二次找同一个干员
    （复核、判部署成没成）就找不到了。
    """
    a, b = _smooth(11), _smooth(12)
    det = _detector(tmp_path, {"甲": a, "乙": b})
    scope = ["甲", "乙"]
    assert det.locate_operator_detail(_card_row([a, b], pitch=pitch_seen), "乙", scope_units=scope)
    assert "乙" in det.list_live_cache()
    later = _card_row([a, b], pitch=pitch_later)
    name, score = _identity(det, later, 1, scope)
    assert name == "乙"
    assert score >= 0.95
    assert det.locate_operator_detail(later, "乙", scope_units=scope) is not None


def test_selected_raised_card_is_seen(tmp_path: Path) -> None:
    """选中的卡上移 13 像素，也要数得到、认得出。"""
    a, b, c = _pattern(21), _pattern(22), _pattern(23)
    det = _detector(tmp_path, {"甲": a, "乙": b, "丙": c})
    frame = _card_row([a, b, c], raised=1)
    assert len(det.operator_cards(frame)) == 3
    hit = det.locate_operator_detail(frame, "乙", scope_units=["甲", "乙", "丙"])
    assert hit is not None
    normal = det.locate_operator_detail(_card_row([a, b, c]), "乙", scope_units=["甲", "乙", "丙"])
    assert normal is not None
    assert hit["ratio"][0] == pytest.approx(normal["ratio"][0], abs=0.01)


def test_look_alike_card_not_taken_for_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """要找的卡不在栏里时，长得有点像的别人的卡（0.70~门槛）不能当成它（芬 -> 伊内丝）。"""
    from waa.perception import card_detector as cd

    target, other = _smooth(31), _smooth(32)
    look_alike = cv2.addWeighted(target, 0.55, other, 0.45, 0)
    det = _detector(tmp_path, {"芬": target, "路人": other})
    frame = _card_row([look_alike, other])
    # 前提：这张像的卡对「芬」的分数落在旧门槛 0.70 和新门槛之间
    strip, yo = cd._crop_bottom_strip_standard(frame)
    gray = cd._to_gray(strip)
    cards = cd._operator_cards_in_strip(strip, yo, strip_gray=gray)
    score = det._match_target_card(gray, cards[0], "芬", y_offset=yo)
    assert 0.70 <= score < cd.CARD_LOCATE_MIN_MATCH
    # 核对只拿轴里的干员比：编队里的伊内丝不在里面，「芬」就是最像的（实机 0.705）
    monkeypatch.setattr(det, "_best_card_identity", lambda *a, **k: ("芬", 0.705))
    assert det.locate_operator_detail(frame, "芬", scope_units=["芬"]) is None


# ---- 面板名字 ----


def test_panel_name_castle3_real_ocr_lines() -> None:
    lines = ["Castle-3", "wLV30", "攻 击 454", "防 御 99", "法 抗 O", "阻 挡 1", "攻 击 范 围"]
    assert parse_hud_lines(lines, []).name == "Castle-3"
    lines2 = ["Castle-3", "又 30", "LV", "攻 击 454", "防 御 99", "法 抗 0", "阻 挡 1", "攻 击 范 围", "P 卩"]
    assert parse_hud_lines(lines2, []).name == "Castle-3"


def test_panel_name_rejects_garbled_stat_lines() -> None:
    # 「法抗 0」被读成「氵去抗O」，以前会被当成名字，挡住了 Castle-3 的撤退
    assert parse_hud_lines(["氵去抗O", "wLV30", "v90", "又 30", "LV.90"], []).name is None


def test_panel_name_trims_noise_and_keeps_real_names() -> None:
    assert parse_hud_lines(["。 。 机 械 师", "v90"], []).name == "机械师"
    assert parse_hud_lines(["LV.90", "凯尔希"], []).name == "凯尔希"
    for name in ("Lancet-2", "THRM-EX", "12F", "麒麟R夜刀", "Miss.Christine", "凛御银灰"):
        assert parse_hud_lines([name, "攻击 300"], []).name == name


# ---- 失败截图 ----


def test_deploy_fail_screenshot_keeps_unit_name(tmp_path: Path) -> None:
    """中文名以前全变成「_」：同一帧部署两个干员都失败时，后一张盖掉前一张，对不上是谁。"""
    from waa.engine.verifier import ActionVerifier

    verifier = ActionVerifier(debug_dir=str(tmp_path))
    bgr = np.full((90, 160, 3), 40, dtype=np.uint8)
    a = verifier.save_deploy_fail(bgr, frame=1110, unit="芬", drop_screen=(10, 10), geom=None)
    b = verifier.save_deploy_fail(bgr, frame=1110, unit="伊内丝", drop_screen=(10, 10), geom=None)
    assert a is not None and b is not None
    assert Path(a).name == "deploy_fail_1110_芬.png"
    assert Path(b).name == "deploy_fail_1110_伊内丝.png"
    c = verifier.save_deploy_fail(bgr, frame=1, unit="a/b:c", drop_screen=(10, 10), geom=None)
    assert c is not None and Path(c).name == "deploy_fail_1_a_b_c.png"


def test_locate_threshold_between_impostor_and_selected_card() -> None:
    """门槛（2026-12-04 实机，编队 12 人 + 棋子）：别人的卡最高 0.73，被选中上移的真卡最低 0.82。"""
    from waa.perception import card_detector as cd

    assert 0.73 < cd.CARD_LOCATE_MIN_MATCH < 0.82
