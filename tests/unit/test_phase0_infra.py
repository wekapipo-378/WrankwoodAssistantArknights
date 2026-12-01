"""Phase 0 infrastructure tests: logging_setup and ResourceManager."""

from __future__ import annotations

import json
import os
import threading
import time

from waa.logging_setup import setup_logging, start_session_log, stop_session_log
from waa.resources.manager import (
    GIT_REMOTE,
    MIRROR_PRESETS,
    ResourceManager,
    build_operator_mapping,
    compute_avatar_fingerprint,
    parse_git_progress_line,
)


def test_logging_setup_and_session_log(tmp_path, monkeypatch):
    monkeypatch.setattr("waa.logging_setup.app_root", lambda: str(tmp_path))
    logger = setup_logging(verbose=True)
    path = start_session_log(prefix="unit")
    logger.info("hello waa v2")
    stop_session_log()
    assert os.path.isfile(path)
    with open(path, encoding="utf-8") as fh:
        content = fh.read()
    assert "hello waa v2" in content


def test_build_operator_mapping_and_fingerprint(tmp_path):
    gamedata = tmp_path / "gamedata"
    gamedata.mkdir()
    (gamedata / "character_table.json").write_text(
        json.dumps({"char_102_texas": {"name": "德克萨斯"}, "char_002_amiya": {"name": "“阿米娅”"}}),
        encoding="utf-8",
    )
    avatars = tmp_path / "avatar"
    avatars.mkdir()
    (avatars / "char_102_texas.png").write_bytes(b"png1")

    mapping_path = str(gamedata / "operator_mapping.json")
    mapping = build_operator_mapping(
        write=True, gamedata_root=str(gamedata), mapping_path=mapping_path
    )
    assert mapping["德克萨斯"] == "char_102_texas"
    assert mapping["阿米娅"] == "char_002_amiya"

    fp1 = compute_avatar_fingerprint(mapping_path=mapping_path, avatar_root=str(avatars))
    fp2 = compute_avatar_fingerprint(mapping_path=mapping_path, avatar_root=str(avatars))
    assert fp1 == fp2

    (avatars / "char_002_amiya.png").write_bytes(b"png2")
    fp3 = compute_avatar_fingerprint(mapping_path=mapping_path, avatar_root=str(avatars))
    assert fp3 != fp1


def test_resource_manager_status_without_repo(tmp_path):
    mgr = ResourceManager(
        repo=str(tmp_path / "ArknightsGameResource"),
        gamedata_root=str(tmp_path / "gamedata"),
        mapping_path=str(tmp_path / "gamedata" / "operator_mapping.json"),
        state_path=str(tmp_path / "state.json"),
    )
    st = mgr.status()
    assert st["present"] is False
    assert st["has_git_dir"] is False
    assert st["mirror"] == "direct"
    assert isinstance(st["mirrors"], list) and len(st["mirrors"]) == len(MIRROR_PRESETS)
    assert isinstance(st["progress"], dict)
    assert st["progress"]["active"] is False


def test_build_remote_url_all_mirrors_and_custom():
    assert ResourceManager.build_remote_url(None) == GIT_REMOTE
    assert ResourceManager.build_remote_url("") == GIT_REMOTE
    assert ResourceManager.build_remote_url("direct") == GIT_REMOTE

    assert ResourceManager.build_remote_url("ghfast") == f"https://ghfast.top/{GIT_REMOTE}"
    assert ResourceManager.build_remote_url("ghproxy") == f"https://gh-proxy.com/{GIT_REMOTE}"
    assert (
        ResourceManager.build_remote_url("gitclone")
        == "https://gitclone.com/github.com/yuanyan3060/ArknightsGameResource.git"
    )

    # Custom prefix with and without trailing slash
    assert (
        ResourceManager.build_remote_url("https://mirror.example.com")
        == f"https://mirror.example.com/{GIT_REMOTE}"
    )
    assert (
        ResourceManager.build_remote_url("https://mirror.example.com/")
        == f"https://mirror.example.com/{GIT_REMOTE}"
    )
    # Custom /github.com prefix deduplicates https://github.com/
    assert (
        ResourceManager.build_remote_url("https://custom.mirror/github.com")
        == "https://custom.mirror/github.com/yuanyan3060/ArknightsGameResource.git"
    )
    # Full repo URL containing ArknightsGameResource is used as-is
    direct_repo = "https://git.internal.local/arknights/ArknightsGameResource.git"
    assert ResourceManager.build_remote_url(direct_repo) == direct_repo


def test_parse_git_progress_line_stages_and_monotonic_percent():
    assert parse_git_progress_line("") is None
    assert parse_git_progress_line("Already up to date.") is None
    assert parse_git_progress_line("From https://github.com/yuanyan3060/ArknightsGameResource") is None

    cloning = parse_git_progress_line("Cloning into 'out/ArknightsGameResource'...")
    assert cloning is not None
    assert cloning[0] == "cloning"
    assert cloning[1] is None

    count_only = parse_git_progress_line("remote: Counting objects: 120")
    assert count_only is not None
    assert count_only[0] == "counting"
    assert "120" in count_only[2]

    c_pct = parse_git_progress_line("remote: Counting objects:  50% (142/285)")
    comp = parse_git_progress_line("remote: Compressing objects:  50% (142/285)")
    recv = parse_git_progress_line("Receiving objects:  63% (180/285), 45.2 MiB | 8.1 MiB/s")
    delta = parse_git_progress_line("Resolving deltas:  80% (80/100), done.")
    upd = parse_git_progress_line("Updating files:  90% (256/285)")

    assert c_pct is not None and c_pct[0] == "counting" and isinstance(c_pct[1], int)
    assert comp is not None and comp[0] == "compressing" and isinstance(comp[1], int)
    assert recv is not None and recv[0] == "receiving" and isinstance(recv[1], int)
    assert "63%" in recv[2] and "45.2 MiB | 8.1 MiB/s" in recv[2]
    assert delta is not None and delta[0] == "resolving" and isinstance(delta[1], int)
    assert upd is not None and upd[0] == "updating" and isinstance(upd[1], int)

    percents = [c_pct[1], comp[1], recv[1], delta[1], upd[1]]
    assert all(0 <= p <= 99 for p in percents)
    assert percents == sorted(percents)
    assert len(set(percents)) == len(percents)


def test_resource_manager_async_reentrancy_and_mirror_persistence(tmp_path, monkeypatch):
    mgr = ResourceManager(
        repo=str(tmp_path / "ArknightsGameResource"),
        gamedata_root=str(tmp_path / "gamedata"),
        mapping_path=str(tmp_path / "gamedata" / "operator_mapping.json"),
        state_path=str(tmp_path / "state.json"),
    )
    gate = threading.Event()
    done_results: list[dict[str, object]] = []
    done_evt = threading.Event()

    def fake_update(force=False, mirror=None, on_progress=None):
        if mirror:
            mgr._save_state(mirror=mirror)
        gate.wait(timeout=3.0)
        return {"status": "up-to-date", "mirror": mgr.get_mirror(), "message": "ok"}

    monkeypatch.setattr(mgr, "update", fake_update)

    def _on_done(res: dict[str, object]) -> None:
        done_results.append(res)
        done_evt.set()

    started1 = mgr.start_update_async(force=True, mirror="ghfast", on_done=_on_done)
    assert started1 is True
    # Re-entrant call while first update is still active must return False
    started2 = mgr.start_update_async(force=True, mirror="ghproxy")
    assert started2 is False

    gate.set()
    assert done_evt.wait(timeout=3.0)
    # Give worker thread a moment to exit cleanly
    time.sleep(0.05)
    assert done_results and done_results[0]["mirror"] == "ghfast"
    assert mgr.status()["mirror"] == "ghfast"


def test_find_git_priority_and_workbuddy_fallbacks(tmp_path, monkeypatch):
    pf = tmp_path / "ProgramFiles"
    pf86 = tmp_path / "ProgramFiles86"
    local_app = tmp_path / "LocalAppData"
    home = tmp_path / "Home"
    for d in (pf, pf86, local_app, home):
        d.mkdir()

    monkeypatch.setattr("waa.resources.manager.shutil.which", lambda _name: None)
    monkeypatch.setenv("ProgramFiles", str(pf))
    monkeypatch.setenv("ProgramFiles(x86)", str(pf86))
    monkeypatch.setenv("ProgramW6432", str(pf))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", str(home), 1))

    # 1. Nothing installed -> None
    assert ResourceManager.find_git() is None

    # 2. WorkBuddy user versions fallback (~/.workbuddy/binaries/PortableGit/versions/*/bin/git.exe)
    wb_user_git = home / ".workbuddy" / "binaries" / "PortableGit" / "versions" / "2.47.0" / "bin" / "git.exe"
    wb_user_git.parent.mkdir(parents=True)
    wb_user_git.write_bytes(b"")
    assert ResourceManager.find_git() == str(wb_user_git)

    # 3. WorkBuddy vendor PortableGit takes precedence over user versions
    wb_vendor_git = pf / "WorkBuddy" / "resources" / "vendor" / "PortableGit" / "cmd" / "git.exe"
    wb_vendor_git.parent.mkdir(parents=True)
    wb_vendor_git.write_bytes(b"")
    assert ResourceManager.find_git() == str(wb_vendor_git)

    # 4. Standard Git for Windows takes precedence over WorkBuddy PortableGit
    std_git = pf / "Git" / "cmd" / "git.exe"
    std_git.parent.mkdir(parents=True)
    std_git.write_bytes(b"")
    assert ResourceManager.find_git() == str(std_git)

    # 5. PATH git takes highest precedence
    monkeypatch.setattr("waa.resources.manager.shutil.which", lambda _name: r"C:\path\git.exe")
    assert ResourceManager.find_git() == r"C:\path\git.exe"
