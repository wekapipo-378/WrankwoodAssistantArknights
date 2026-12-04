"""自动重进只读识别的测试。

整张截图带账号信息、不进 git：素材不在时，用到截图的测试自动跳过。
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

import tools.nav_look as nav_look
from waa.perception import HudDetector, OcrService
from waa.perception import nav_detector as nd
from waa.perception.nav_detector import DetailInfo, NavDetector
from waa.platform import CaptureBus

SHOTS = Path(__file__).resolve().parents[2] / "out" / "nav_shots"
VIDEO = SHOTS / "V1.mp4"


@pytest.fixture(scope="module")
def detector() -> NavDetector:
    return NavDetector()


@pytest.fixture(scope="module")
def ocr():
    service = OcrService()
    yield lambda img: [str(line.get("text") or "") for line in service.ocr_text_boxes(img)]
    service.close()


def _shot(prefix: str) -> np.ndarray:
    found = sorted(SHOTS.glob(f"{prefix}*.png"))
    if not found:
        pytest.skip(f"没有素材 {prefix}")
    return cv2.imdecode(np.fromfile(found[0], dtype=np.uint8), cv2.IMREAD_COLOR)


def _template(name: str) -> np.ndarray:
    path = Path(nd.asset_path(*nd.TEMPLATE_DIR)) / f"{name}.png"
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)


def _paste(*names: str) -> np.ndarray:
    frame = np.full((1080, 1920, 3), 60, dtype=np.uint8)
    for name in names:
        x0, y0, x1, y1 = nd.PATCH_BOXES[name]
        frame[y0:y1, x0:x1] = _template(name)[:, :, None]
    return frame


# ---- 不需要素材 -----------------------------------------------------------


def test_blank_noise_and_black_are_unknown(detector):
    rng = np.random.default_rng(3)
    for frame in (
        np.zeros((1080, 1920, 3), np.uint8),
        np.full((1080, 1920, 3), 255, np.uint8),
        rng.integers(0, 256, (1080, 1920, 3), dtype=np.uint8),
    ):
        page = detector.detect(frame)
        assert page.kind == "unknown"
        assert page.nodes == () and page.detail is None


def test_non_16_9_is_unsupported(detector):
    assert detector.detect(np.zeros((1200, 1920, 3), np.uint8)).kind == "unsupported"
    assert detector.detect(np.zeros((0, 0, 3), np.uint8)).kind == "unsupported"


def test_single_page_is_recognized_and_two_at_once_is_unknown(detector):
    assert detector.detect(_paste("settle")).kind == "settle"
    assert detector.detect(_paste("failed")).kind == "failed"
    assert detector.detect(_paste("settle", "failed")).kind == "unknown"
    # 只有章节条、一个关卡都认不出，不算地图
    assert detector.detect(_paste("chapter_bar")).kind == "unknown"
    # 只有开始按钮、没有标题，不算详情页
    assert detector.detect(_paste("btn_start")).kind == "unknown"


def test_hud_reading_needs_a_clear_hud(detector):
    assert detector.detect(_paste("hud_enemy")).hud == "clean"
    page = detector.detect(_paste("hud_enemy", "hud_leak"))
    assert (page.kind, page.hud) == ("unknown", "leak")
    assert detector.detect(_paste("hud_leak")).hud is None  # 没有 HUD 不算
    assert detector.detect(_paste("settle", "hud_enemy")).hud is None  # 菜单上不算
    assert nd.read_hud({"hud_enemy": 0.9, "hud_leak": 0.7}) is None  # 像又不像


def _bars(*items: tuple[int, int, int, int]) -> np.ndarray:
    img = np.zeros((54, 300), np.uint8)
    for x, y, w, h in items:
        img[y : y + h, x : x + w] = 255
    return img


def _split(img: np.ndarray) -> nd.Glyphs | None:
    return nd.split_code(img, dark_text=False, glyph_h=(30, 42), header=True)


def test_split_code_needs_digits_hyphen_digits():
    a, dash, b, c = (5, 10, 14, 34), (36, 25, 22, 4), (66, 10, 14, 34), (93, 10, 24, 34)
    one = _split(_bars(a, dash, b))
    assert one is not None and len(one.boxes) == 2 and one.hyphen_at == 1
    two = _split(_bars(a, dash, b, c))
    assert two is not None and len(two.boxes) == 3 and two.hyphen_at == 1

    assert _split(_bars(a, b)) is None  # 没有短横线
    assert _split(_bars(a, dash)) is None  # 横线后面没字
    assert _split(_bars(dash, b, c)) is None  # 横线前面没字
    assert _split(_bars(a, (36, 25, 10, 4), (50, 25, 10, 4), b)) is None  # 两条横线
    assert _split(_bars(a, (36, 42, 22, 4), b)) is None  # 横线在底下
    assert _split(_bars(a, dash, (200, 10, 14, 34))) is None  # 隔太远


def test_split_code_header_stops_at_dot():
    a, dash, b, dot = (5, 10, 14, 34), (36, 25, 22, 4), (66, 10, 14, 34), (123, 15, 4, 4)
    got = _split(_bars(a, dash, b, dot, (145, 10, 24, 34)))
    assert got is not None and len(got.boxes) == 2


@pytest.mark.parametrize(
    ("read", "expected", "ok"),
    [
        ("暴君", "暴君", True),
        ("暴 君", "暴君", True),
        ("爆君", "暴君", False),  # 两个字必须全对
        ("宣告在途", "宣告在途", True),
        ("宣告在图", "宣告在途", True),  # 四个字允许错一个
        ("宣吿在图", "宣告在途", False),
        ("宣告在", "宣告在途", False),
        ("", "暴君", False),
        (None, "暴君", False),
    ],
)
def test_name_matches(read, expected, ok):
    assert nd.name_matches(read, expected) is ok


def test_detail_problems_lists_every_mismatch():
    good = DetailInfo("1-7", 1.0, "暴君", "normal", True, False)
    assert nd.detail_problems(good, code="1-7", name="暴君") == []

    def problems(**kw):
        base = dict(
            code="1-7",
            glyph_score=1.0,
            name="暴君",
            difficulty="normal",
            practice_enabled=True,
            proxy_on=False,
        )
        return nd.detail_problems(DetailInfo(**{**base, **kw}), code="1-7", name="暴君")

    assert len(problems(code="1-1")) == 1
    assert len(problems(code="1-?")) == 1
    assert len(problems(name=None)) == 1
    assert len(problems(difficulty="raid")) == 1
    assert len(problems(difficulty=None)) == 1
    assert len(problems(proxy_on=True)) == 1
    assert len(problems(proxy_on=None)) == 1
    assert len(problems(code="", name="", difficulty=None, proxy_on=True)) == 4


def test_missing_glyphs_and_glyph_sets(detector):
    for glyph_set in ("map", "detail"):
        assert detector.missing_glyphs("1-7", glyph_set) == []
        assert detector.missing_glyphs("1-10", glyph_set) == []
    assert detector.missing_glyphs("H1-7", "detail") == ["H"]


@pytest.mark.parametrize("glyph_set", ["map", "detail"])
def test_glyph_templates_do_not_confuse_each_other(detector, glyph_set):
    glyphs = detector._glyphs[glyph_set]
    for a, img in glyphs.items():
        assert nd.glyph_similarity(img, glyphs[a]) > 0.99
        for b, other in glyphs.items():
            if a != b:
                assert nd.glyph_similarity(img, other) < nd.GLYPH_MIN - nd.GLYPH_MARGIN / 2


def test_missing_template_file_is_reported(tmp_path):
    with pytest.raises((RuntimeError, OSError)):
        NavDetector(str(tmp_path))


# ---- 需要素材 -------------------------------------------------------------


@pytest.mark.parametrize(
    ("prefix", "code", "name", "difficulty", "practice", "proxy"),
    [
        ("A1_20261202_1456", "1-7", "暴君", "normal", True, False),
        ("A2_20261202_1456", "1-7", "暴君", "normal", False, True),
        ("A4_20261202_150207", "1-1", "孤岛", "normal", True, False),
        ("A5_20261202_150229", "1-10", "残留", "normal", True, False),
        ("A10_20261202_150402", "1-7", "暴君", "raid", True, None),
    ],
)
@pytest.mark.parametrize("scale", [1.0, 2 / 3, 4 / 3])
def test_detail_shots(detector, ocr, prefix, code, name, difficulty, practice, proxy, scale):
    img = _shot(prefix)
    if scale != 1.0:
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    page = detector.detect(img, ocr=ocr if scale == 1.0 else None)
    assert page.kind == "detail"
    d = page.detail
    assert (d.code, d.difficulty, d.practice_enabled, d.proxy_on) == (
        code,
        difficulty,
        practice,
        proxy,
    )
    if scale == 1.0:
        assert d.name == name
        # 只有普通难度、代理没勾的那一关才能通过核对；1-1 和 1-10 不会混
        ok = code == "1-1" and difficulty == "normal" and proxy is False
        assert (nd.detail_problems(d, code="1-1", name="孤岛") == []) is ok


@pytest.mark.parametrize(
    ("prefix", "codes", "target", "center"),
    [
        ("A4_20261202_150259", ["1-1", "1-2", "1-3"], "1-1", (959, 518)),
        ("A5_20261202_150307", ["1-10", "1-11", "1-12"], "1-10", (159, 686)),
    ],
)
def test_map_shots(detector, prefix, codes, target, center):
    page = detector.detect(_shot(prefix))
    assert page.kind == "map"
    assert [n.code for n in page.nodes] == codes
    node = next(n for n in page.nodes if n.code == target)
    assert abs(node.x - center[0]) <= 2 and abs(node.y - center[1]) <= 2


@pytest.mark.parametrize("prefix", ["A4_20261202_150259", "A5_20261202_150307"])
@pytest.mark.parametrize("change", ["720p", "darker", "brighter", "stripes"])
def test_chapter_bar_survives_background_and_scale(detector, prefix, change):
    """章节条半透明：背景变亮变暗、有花纹、缩到 720p，都还要认得出是地图。"""
    img = _shot(prefix)
    if change == "720p":
        img = cv2.resize(img, (1280, 720), interpolation=cv2.INTER_AREA)
    else:
        x0, y0, x1, y1 = nd.PATCH_BOXES["chapter_bar"]
        panel = img[y0 - 8 : y1 + 8, x0 - 8 : x1 + 8]
        text = cv2.cvtColor(panel, cv2.COLOR_BGR2GRAY) > 190
        shift = {"darker": -40, "brighter": 40, "stripes": 0}[change]
        bg = np.full(panel.shape[:2], shift, np.int16)
        if change == "stripes":  # 斜着的缓变花纹，像背景透上来
            yy, xx = np.mgrid[: panel.shape[0], : panel.shape[1]]
            bg = (25 * np.sin((xx + yy) / 14)).astype(np.int16)
        bg[text] = 0
        panel[:] = np.clip(panel.astype(np.int16) + bg[:, :, None], 0, 255).astype(np.uint8)
    page = detector.detect(img)
    assert page.scores["chapter_bar"] >= nd.CHAPTER_BAR_MIN
    assert page.kind == "map"


def test_chapter_bar_is_far_below_line_on_other_pages(detector):
    shots = sorted(SHOTS.glob("A*.png"))
    if not shots:
        pytest.skip("没有素材")
    for path in shots:
        img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        page = detector.detect(img)
        if page.kind != "map":
            assert page.scores["chapter_bar"] < 0.5, path.name


def test_map_with_1_10_has_no_1_1(detector):
    page = detector.detect(_shot("A5_20261202_150307"))
    assert all(n.code != "1-1" for n in page.nodes)


@pytest.mark.parametrize(
    ("prefix", "mode"),
    [
        ("A12-普通", "normal"),
        ("A12-演习", "practice"),
        ("A10-普通", "raid"),
        ("A10-演习", "practice"),  # 突袭演习也是蓝的，编队页分不出
    ],
)
def test_squad_shots(detector, prefix, mode):
    page = detector.detect(_shot(prefix))
    assert (page.kind, page.squad_mode) == ("squad", mode)


@pytest.mark.parametrize(("prefix", "kind"), [("A8_", "settle"), ("A9_", "failed")])
def test_result_shots(detector, prefix, kind):
    assert detector.detect(_shot(prefix)).kind == kind


def test_no_menu_shot_looks_like_battle_hud():
    shots = sorted(SHOTS.glob("A*.png"))
    if not shots:
        pytest.skip("没有素材")
    for path in shots:
        img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        bus = CaptureBus(hwnd=0)
        ticks = bus.subscribe_ticks()
        hud_detector = HudDetector()
        for i in range(3):
            bus.feed_frame(img, timespan_s=1.0 + i / 30)
            hud = hud_detector.detect_tick(ticks.get_nowait())
        assert hud.running is None and not hud.pause_drawn, path.name


def test_video_moments(detector):
    if not VIDEO.is_file():
        pytest.skip("没有录像")
    cap = cv2.VideoCapture(str(VIDEO))
    expected = {
        5.0: "unknown",  # 战斗中
        9.2: "unknown",  # 任务完成动画
        11.0: "unknown",  # HUD 变灰
        12.3: "unknown",  # 黑屏
        15.0: "settle",
        18.5: "unknown",  # 加载页
        19.8: "map",
        21.2: "detail",
        23.0: "squad",
        24.3: "unknown",  # 黑屏
        25.6: "unknown",  # 进图加载
        27.0: "unknown",
        30.5: "unknown",  # 战斗中
        32.5: "unknown",  # 放弃行动确认框
        33.5: "failed",
        34.6: "unknown",  # 失败页点掉之后
        37.0: "settle",
        40.5: "unknown",  # 加载页
        44.0: "map",
    }
    got = {}
    for sec in expected:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(sec * 60))
        ok, frame = cap.read()
        assert ok
        page = detector.detect(frame)
        got[sec] = page.kind
        if page.kind == "map":
            hit = [n for n in page.nodes if n.code == "1-7"]
            assert len(hit) == 1 and abs(hit[0].x - 960) <= 4
    cap.release()
    assert got == expected


def _frames(name: str, seconds: list[float]) -> list[np.ndarray]:
    path = SHOTS / f"{name}.mp4"
    if not path.is_file():
        pytest.skip(f"没有录像 {name}")
    cap = cv2.VideoCapture(str(path))
    frames = []
    for sec in seconds:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(sec * 60))
        ok, frame = cap.read()
        assert ok
        frames.append(frame)
    cap.release()
    return frames


@pytest.mark.parametrize(
    ("video", "seconds", "kind", "blocker"),
    [
        ("R2", [15.5, 16.5, 17.2], "unknown", "story_drawer"),
        ("R2", [14.3, 46.0], "detail", None),  # 抽屉没开、剧情看完回来
        ("R5_DS-6", [51.0, 53.5, 55.0], "unknown", "save_proxy"),
        ("R5_DS-6", [56.0, 58.0, 66.0], "settle", None),  # 弹窗点掉之后
        ("R6_DS-6", [31.0, 32.5], "settle", None),
        ("R4", [46.5, 47.5], "settle", None),
        ("R4", [19.5, 34.0], "unknown", "fixed_squad"),
        ("R6_DS-6", [3.3, 4.5], "squad", None),  # 第三、第四编队
        ("R6_DS-6", [6.5, 7.2], "unknown", "fixed_squad"),  # 正在提交，页签被盖住
        ("R7", [33.0, 36.0, 46.5, 56.0], "squad", None),
        ("R4", [8.3, 59.0], "unknown", None),  # 理智药、碎石弹窗
    ],
)
def test_overlays_in_recordings(detector, video, seconds, kind, blocker):
    for sec, frame in zip(seconds, _frames(video, seconds), strict=True):
        page = detector.detect(frame)
        assert (page.kind, page.blocker) == (kind, blocker), sec


@pytest.mark.parametrize(
    ("video", "seconds", "hud"),
    [
        ("V1", [0.5, 4.0, 8.5, 10.5], "leak"),
        ("V1", [29.0, 30.0, 31.5], "clean"),
        ("V1", [12.3, 15.0, 18.5, 19.8, 21.2, 23.0, 32.5, 33.5], None),
        ("R5_DS-6", [5.0, 20.0, 40.0, 48.0], "clean"),  # 正式、代理
        ("R5_DS-6", [23.7, 53.0], None),  # 齿轮弹窗、结算
        ("R6_DS-6", [15.0, 24.0], "clean"),
    ],
)
def test_hud_in_recordings(detector, video, seconds, hud):
    for sec, frame in zip(seconds, _frames(video, seconds), strict=True):
        assert detector.detect(frame).hud == hud, sec


@pytest.mark.parametrize("prefix", ["A4_20261202_150259", "A5_20261202_150307"])
def test_map_under_quick_menu_is_unknown(detector, prefix):
    """快捷菜单盖住上面三分之一，底下的关卡和章节条还看得见。"""
    img = _shot(prefix)
    img[92:340] = 40
    img[:92, 570:] = 40
    page = detector.detect(img)
    assert (page.kind, page.blocker) == ("unknown", "quick_menu")


@pytest.mark.parametrize("tab", range(4))
def test_any_selected_squad_tab_counts(detector, tab):
    img = _shot("A12-演习")
    x0 = 160 + tab * 405
    img[1005:1080, 160:1780] = 90
    img[1005:1080, x0 : x0 + 395] = (160, 112, 0)
    assert detector.detect(img).kind == "squad"


# ---- 验收工具 -------------------------------------------------------------


def test_nav_look_describes_every_kind(detector):
    page = nd.NavPage(
        "detail", detail=DetailInfo("1-7", 0.99, None, "normal", True, None), scores={"a": 0.5}
    )
    text = "\n".join(nav_look.describe(page))
    for word in ("关卡详情页", "1-7", "读不出", "普通", "可点", "认不出/没有", "a=0.50"):
        assert word in text
    for kind in nav_look.KIND_TEXT:
        assert nav_look.describe(nd.NavPage(kind))[0].startswith("画面：")
    for blocker in nav_look.BLOCKER_TEXT:
        text = nav_look.describe(nd.NavPage("unknown", blocker=blocker))
        assert nav_look.BLOCKER_TEXT[blocker] in text[1]
    assert set(nav_look.BLOCKER_TEXT) == set(nd.Blocker.__args__)
    for hud, word in nav_look.HUD_TEXT.items():
        assert word in "\n".join(nav_look.describe(nd.NavPage("unknown", hud=hud)))
    squad = nd.NavPage("squad", squad_mode=None)
    assert "认不出" in nav_look.describe(squad)[1]


def test_look_once_saves_the_same_frame_and_survives_save_failure(detector, tmp_path):
    frame = _paste("failed")
    lines = nav_look.look_once(
        detector, lambda _img: [], grab=lambda: frame, out_dir=tmp_path / "看"
    )
    assert "任务失败" in lines[0]
    (saved,) = (tmp_path / "看").iterdir()
    assert saved.name.startswith("failed_") and saved.name in lines[-1]
    got = cv2.imdecode(np.fromfile(saved, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert np.array_equal(got, frame)

    blocked = tmp_path / "占位"
    blocked.write_text("x", encoding="utf-8")  # 同名文件挡着，建不了文件夹
    lines = nav_look.look_once(detector, lambda _img: [], grab=lambda: frame, out_dir=blocked)
    assert "任务失败" in lines[0] and "存图失败" in lines[-1]


def test_nav_look_never_touches_input_or_local_service():
    src = Path(nav_look.__file__).read_text(encoding="utf-8")
    src += Path(nd.__file__).read_text(encoding="utf-8")
    for word in ("mouse_", "press_key", "key_down", "focus_window", "TouchDevice", "8765", "urllib"):
        assert word not in src


def test_look_now_prints_one_line_and_saves_small_jpg(detector, tmp_path):
    frame = _paste("failed")
    small = tmp_path / "小" / "last_small.jpg"
    line = nav_look.look_now(detector, lambda _img: [], grab=lambda: frame, small_path=small)
    assert "\n" not in line and line.startswith("画面：任务失败页")
    assert "各项分数" not in line
    img = cv2.imdecode(np.fromfile(str(small), dtype=np.uint8), cv2.IMREAD_COLOR)
    assert img.shape[1] == nav_look.SMALL_WIDTH


def test_look_now_reports_grab_failure(detector, tmp_path):
    def boom():
        raise nav_look.SnapError("没找到明日方舟窗口")

    line = nav_look.look_now(detector, lambda _img: [], grab=boom, small_path=tmp_path / "x.jpg")
    assert line == "没看成：没找到明日方舟窗口"


# ---- 6-②：放弃行动确认框、扣了几点血 ----


def test_quit_dialog_needs_all_three_patches(detector):
    assert detector.detect(_paste("quit_door", "quit_ask", "quit_btn")).kind == "quit"
    assert detector.detect(_paste("quit_door", "quit_ask")).kind == "unknown"
    assert detector.detect(_paste("quit_ask", "quit_btn")).kind == "unknown"
    assert "放弃行动确认框" in nav_look.describe(nd.NavPage("quit"))[0]


@pytest.mark.parametrize(
    ("prefix", "count"),
    [("leakseq_02", 1), ("leakseq_03", 2), ("leakseq_04", 9), ("leak_20261204_150546", 5)],
)
def test_leak_count_from_shots(detector, prefix, count):
    page = detector.detect(_shot(prefix))
    assert (page.hud, page.leak) == ("leak", count)
    assert f"一共扣了 {count} 点血" in "\n".join(nav_look.describe(page))


def test_leak_count_none_while_mark_slides_in(detector):
    page = detector.detect(_shot("leakseq_01"))
    assert page.hud == "leak" and page.leak is None


def test_no_leak_count_on_blank(detector):
    assert nd.split_leak_digits(np.full((1080, 1920, 3), 60, np.uint8)) is None
    assert detector.read_leak(np.full((1080, 1920, 3), 60, np.uint8)) is None
