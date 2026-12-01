"""Game resource manager: local paths, operator mapping, SHA-256 fingerprint, and git bootstrap/sync.

Key improvements over legacy `waa/core/resource_update.py`:
- Supports initial `git clone --depth 1` when `out/ArknightsGameResource` does not yet exist.
- Supports configurable GitHub mirrors (presets + custom prefix URL) persisted in state.json.
- Streams `git clone/pull --progress` stderr in real time with throttled progress callbacks.
- Computes deterministic SHA-256 content fingerprints for avatar template cache validation
  instead of fragile file mtime checks.
- Uses structured `logging` instead of `print()`.
"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Callable

from ..paths import app_root

logger = logging.getLogger("waa.resources")

ROOT = app_root()
GAME_RESOURCE_ROOT = os.path.join(ROOT, "out", "ArknightsGameResource")
AVATAR_ROOT = os.path.join(GAME_RESOURCE_ROOT, "avatar")
LEVELS_PATH = os.path.join(GAME_RESOURCE_ROOT, "levels.json")
GAMEDATA_ROOT = os.path.join(ROOT, "out", "gamedata")
OPERATOR_MAPPING_PATH = os.path.join(GAMEDATA_ROOT, "operator_mapping.json")

GIT_REPO_PATH = GAME_RESOURCE_ROOT
GIT_REMOTE = "https://github.com/yuanyan3060/ArknightsGameResource.git"
UPDATE_STATE_PATH = os.path.join(ROOT, "out", "resource_update_state.json")

RESOURCE_LOCK = threading.RLock()
AUTO_INTERVAL_S = 6 * 3600
GIT_TIMEOUT_S = 240
PROGRESS_THROTTLE_S = 0.1

MIRROR_PRESETS: list[dict[str, str]] = [
    {"id": "direct", "label": "GitHub 直连（默认）", "prefix": ""},
    {"id": "ghfast", "label": "ghfast.top 镜像", "prefix": "https://ghfast.top/"},
    {"id": "ghproxy", "label": "gh-proxy.com 镜像", "prefix": "https://gh-proxy.com/"},
    {
        "id": "gitclone",
        "label": "gitclone.com 镜像",
        "prefix": "https://gitclone.com/github.com/",
    },
]

_MIRROR_BY_ID: dict[str, dict[str, str]] = {item["id"]: item for item in MIRROR_PRESETS}

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_GIT_STAGE_RE = re.compile(
    r"^(?:remote:\s*)?"
    r"(Enumerating objects|Counting objects|Compressing objects|Receiving objects|"
    r"Resolving deltas|Unpacking objects|Updating files|Checking out files)"
    r"\s*:\s*(.+)$",
    re.IGNORECASE,
)
_GIT_PCT_RE = re.compile(r"^\s*(\d{1,3})%(?:\s*\((\d+/\d+)\))?(?:,\s*(.*))?$")
_GIT_COUNT_ONLY_RE = re.compile(r"^\s*(\d+)(?:,\s*done\.?)?$")
_DONE_SUFFIX_RE = re.compile(r"(?:,\s*)?done\.?\s*$", re.IGNORECASE)

# Maps lowercase git phase name -> (stage_key, chinese_label, pct_low, pct_high)
_GIT_STAGE_META: dict[str, tuple[str, str, int, int]] = {
    "enumerating objects": ("counting", "枚举对象", 2, 3),
    "counting objects": ("counting", "统计对象", 3, 10),
    "compressing objects": ("compressing", "压缩对象", 10, 18),
    "receiving objects": ("receiving", "接收对象", 18, 82),
    "resolving deltas": ("resolving", "解析增量", 82, 92),
    "unpacking objects": ("unpacking", "解压对象", 82, 92),
    "updating files": ("updating", "检出文件", 92, 99),
    "checking out files": ("updating", "检出文件", 92, 99),
}


def parse_git_progress_line(line: str) -> tuple[str, int | None, str] | None:
    """Parse a single `git clone/pull --progress` stderr line.

    Returns ``(stage, overall_percent_0_to_99_or_None, chinese_message)`` or ``None``
    if the line does not carry recognized progress information.
    """
    if not line:
        return None
    cleaned = _ANSI_ESCAPE_RE.sub("", line).strip()
    if not cleaned:
        return None

    if cleaned.lower().startswith("cloning into"):
        return ("cloning", None, "正在连接远程仓库...")

    m = _GIT_STAGE_RE.match(cleaned)
    if not m:
        return None

    raw_phase = m.group(1).lower()
    rest = m.group(2).strip()
    stage_key, label, lo, hi = _GIT_STAGE_META[raw_phase]

    pm = _GIT_PCT_RE.match(rest)
    if pm:
        raw_pct = max(0, min(100, int(pm.group(1))))
        counts = pm.group(2)
        extra = (pm.group(3) or "").strip()
        extra = _DONE_SUFFIX_RE.sub("", extra).strip(" ,")
        overall = min(99, max(0, lo + round((hi - lo) * raw_pct / 100.0)))
        parts = [f"{label} {raw_pct}%"]
        if counts:
            parts.append(f"({counts})")
        msg = " ".join(parts)
        if extra:
            msg = f"{msg} · {extra}"
        return (stage_key, overall, msg)

    cm = _GIT_COUNT_ONLY_RE.match(rest)
    if cm:
        count_str = cm.group(1)
        if raw_phase == "enumerating objects":
            return (stage_key, lo, f"{label} {count_str}")
        return (stage_key, None, f"{label} {count_str}")

    return None


def atomic_write_json(path: str, data: object) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def atomic_write_bytes(path: str, data: bytes) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def clean_name(name: str) -> str:
    for ch in ("“", "”", "「", "」", "　"):
        name = name.replace(ch, "")
    return name.strip()


def _write_mapping_if_changed(mapping: dict[str, str], path: str = OPERATOR_MAPPING_PATH) -> None:
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                if json.load(fh) == mapping:
                    return
        except (OSError, json.JSONDecodeError):
            pass
    atomic_write_json(path, mapping)


def build_operator_mapping(
    existing: dict[str, str] | None = None,
    *,
    write: bool = True,
    gamedata_root: str = GAMEDATA_ROOT,
    mapping_path: str = OPERATOR_MAPPING_PATH,
) -> dict[str, str]:
    """Build operator display-name -> internal ID mapping from local gamedata tables."""
    with RESOURCE_LOCK:
        mapping: dict[str, str] = dict(existing or {})
        if not mapping and os.path.exists(mapping_path):
            try:
                with open(mapping_path, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    mapping = {str(k): str(v) for k, v in loaded.items()}
            except (OSError, json.JSONDecodeError):
                mapping = {}

        for table_name in ("character_table.json", "token_table.json"):
            path = os.path.join(gamedata_root, table_name)
            if not os.path.exists(path):
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    table = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(table, dict):
                continue
            for item_id, item in table.items():
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                mapping.setdefault(name, str(item_id))
                cleaned = clean_name(name)
                if cleaned and cleaned != name:
                    mapping.setdefault(cleaned, str(item_id))

        if write:
            _write_mapping_if_changed(mapping, path=mapping_path)
        return mapping


def load_operator_mapping(
    *,
    gamedata_root: str = GAMEDATA_ROOT,
    mapping_path: str = OPERATOR_MAPPING_PATH,
) -> dict[str, str]:
    with RESOURCE_LOCK:
        if os.path.exists(mapping_path):
            try:
                with open(mapping_path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items()}
            except (OSError, json.JSONDecodeError):
                pass
        return build_operator_mapping(
            write=True, gamedata_root=gamedata_root, mapping_path=mapping_path
        )


def compute_avatar_fingerprint(
    *,
    mapping_path: str = OPERATOR_MAPPING_PATH,
    avatar_root: str = AVATAR_ROOT,
) -> str:
    """Compute a deterministic SHA-256 fingerprint over operator mapping + avatar filenames.

    Replaces brittle mtime-based cache invalidation and eliminates `os.utime` hacks in packaging.
    """
    h = hashlib.sha256()
    if os.path.isfile(mapping_path):
        try:
            with open(mapping_path, "rb") as fh:
                h.update(fh.read())
        except OSError:
            pass
    h.update(b"\0avatars\0")
    if os.path.isdir(avatar_root):
        try:
            names = sorted(os.listdir(avatar_root))
        except OSError:
            names = []
        h.update(f"count={len(names)}\n".encode("utf-8"))
        for name in names:
            h.update(name.encode("utf-8"))
            h.update(b"\n")
    return h.hexdigest()


class ResourceManager:
    """Manages ArknightsGameResource clone/update and derived gamedata extraction."""

    def __init__(
        self,
        repo: str = GIT_REPO_PATH,
        remote: str = GIT_REMOTE,
        gamedata_root: str = GAMEDATA_ROOT,
        mapping_path: str = OPERATOR_MAPPING_PATH,
        state_path: str = UPDATE_STATE_PATH,
        on_cache_clear: Callable[[], None] | None = None,
    ) -> None:
        self.repo = repo
        self.remote = remote
        self.gamedata_root = gamedata_root
        self.mapping_path = mapping_path
        self.state_path = state_path
        self._on_cache_clear = on_cache_clear
        self._thread: threading.Thread | None = None
        self.git_exe: str | None = None

        self._progress_lock = threading.Lock()
        self._progress: dict[str, object] = {
            "active": False,
            "stage": "idle",
            "percent": None,
            "message": "",
        }
        self._update_active_lock = threading.Lock()
        self._async_active = False
        self._sync_active = False

    def _load_state(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self, **values: object) -> None:
        state = self._load_state()
        state.update(values)
        try:
            atomic_write_json(self.state_path, state)
        except OSError:
            pass

    def get_mirror(self) -> str:
        state = self._load_state()
        raw = state.get("mirror")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return "direct"

    @staticmethod
    def build_remote_url(mirror: str | None, remote: str = GIT_REMOTE) -> str:
        """Resolve a preset mirror ID or custom mirror prefix into a full git remote URL."""
        m = (mirror or "").strip()
        if not m or m == "direct":
            return remote

        preset = _MIRROR_BY_ID.get(m)
        if preset is not None:
            prefix = preset["prefix"]
            if not prefix:
                return remote
        else:
            if "ArknightsGameResource" in m:
                return m
            prefix = m if m.endswith("/") else f"{m}/"

        lower_prefix = prefix.lower()
        lower_remote = remote.lower()
        if lower_prefix.endswith("/github.com/"):
            for gh_origin in ("https://github.com/", "http://github.com/"):
                if lower_remote.startswith(gh_origin):
                    return prefix + remote[len(gh_origin) :]

        return f"{prefix}{remote}"

    def _emit_progress(
        self,
        *,
        active: bool,
        stage: str,
        percent: int | None,
        message: str,
        on_progress: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        snap: dict[str, object] = {
            "active": bool(active),
            "stage": str(stage),
            "percent": int(percent) if percent is not None else None,
            "message": str(message),
        }
        with self._progress_lock:
            self._progress = dict(snap)
        if on_progress is not None:
            try:
                on_progress(dict(snap))
            except Exception:
                logger.debug("Resource progress callback failed", exc_info=True)

    @staticmethod
    def find_git() -> str | None:
        exe = shutil.which("git")
        if exe:
            return exe
        candidates: list[str] = []
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if not base:
                continue
            candidates.extend(
                [
                    os.path.join(base, "Git", "cmd", "git.exe"),
                    os.path.join(base, "Git", "bin", "git.exe"),
                    os.path.join(base, "Programs", "Git", "cmd", "git.exe"),
                ]
            )
        # Fallback: WorkBuddy portable Git (vendor install & user versions)
        wb_bases: list[str] = []
        for env in ("ProgramFiles", "ProgramW6432"):
            base = os.environ.get(env)
            if base and base not in wb_bases:
                wb_bases.append(base)
        if not wb_bases:
            wb_bases.append(r"C:\Program Files")
        for base in wb_bases:
            vendor_git = os.path.join(base, "WorkBuddy", "resources", "vendor", "PortableGit")
            candidates.extend(
                [
                    os.path.join(vendor_git, "mingw64", "bin", "git.exe"),
                    os.path.join(vendor_git, "cmd", "git.exe"),
                ]
            )
        wb_versions = os.path.join(
            os.path.expanduser("~"), ".workbuddy", "binaries", "PortableGit", "versions"
        )
        for pattern in (
            os.path.join(wb_versions, "*", "bin", "git.exe"),
            os.path.join(wb_versions, "*", "cmd", "git.exe"),
            os.path.join(wb_versions, "*", "mingw64", "bin", "git.exe"),
        ):
            candidates.extend(sorted(glob.glob(pattern), reverse=True))
        for path in candidates:
            if path and os.path.isfile(path):
                return path
        return None

    def _run_git(
        self,
        *args: str,
        cwd_repo: bool = True,
        timeout: int = GIT_TIMEOUT_S,
        text: bool = True,
    ) -> subprocess.CompletedProcess:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        exe = self.git_exe or self.find_git() or "git"
        cmd = [exe, "-C", self.repo, *args] if cwd_repo else [exe, *args]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=text,
            timeout=timeout,
            creationflags=flags,
        )

    def _run_git_streaming(
        self,
        *args: str,
        cwd_repo: bool = True,
        timeout: int = GIT_TIMEOUT_S,
        on_progress: Callable[[dict[str, object]], None] | None = None,
    ) -> tuple[int, str, str]:
        """Run a git command while streaming `--progress` stderr updates in real time."""
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        exe = self.git_exe or self.find_git() or "git"
        cmd = [exe, "-C", self.repo, *args] if cwd_repo else [exe, *args]

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )

        stdout_chunks: list[bytes] = []

        def _drain_stdout() -> None:
            if proc.stdout is None:
                return
            try:
                while True:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        break
                    stdout_chunks.append(chunk)
            except OSError:
                pass

        stdout_thread = threading.Thread(
            target=_drain_stdout, daemon=True, name="waa-git-stdout"
        )
        stdout_thread.start()

        timed_out = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(float(timeout), _on_timeout)
        timer.daemon = True
        timer.start()

        stderr_lines: list[str] = []
        last_emit_ts = 0.0
        last_stage = ""

        def _handle_line(raw_line: bytes) -> None:
            nonlocal last_emit_ts, last_stage
            text = raw_line.decode("utf-8", "replace").strip()
            if not text:
                return
            stderr_lines.append(text)
            if len(stderr_lines) > 80:
                del stderr_lines[: len(stderr_lines) - 80]

            parsed = parse_git_progress_line(text)
            if parsed is None:
                return
            stage, pct, message = parsed
            now = time.monotonic()
            if stage != last_stage or (now - last_emit_ts) >= PROGRESS_THROTTLE_S:
                last_emit_ts = now
                last_stage = stage
                self._emit_progress(
                    active=True,
                    stage=stage,
                    percent=pct,
                    message=message,
                    on_progress=on_progress,
                )

        try:
            buf = bytearray()
            stderr_pipe = proc.stderr
            if stderr_pipe is not None:
                fd: int | None = None
                try:
                    fd = stderr_pipe.fileno()
                except (AttributeError, OSError, ValueError):
                    fd = None

                while True:
                    if fd is not None:
                        chunk = os.read(fd, 1024)
                    else:
                        chunk = stderr_pipe.read(256)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while True:
                        idx_r = buf.find(b"\r")
                        idx_n = buf.find(b"\n")
                        if idx_r == -1 and idx_n == -1:
                            break
                        if idx_r == -1:
                            cut = idx_n
                        elif idx_n == -1:
                            cut = idx_r
                        else:
                            cut = min(idx_r, idx_n)
                        raw_line = bytes(buf[:cut])
                        del buf[: cut + 1]
                        _handle_line(raw_line)
                if buf:
                    _handle_line(bytes(buf))

            returncode = proc.wait(timeout=max(5, timeout))
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            raise
        finally:
            timer.cancel()
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            stdout_thread.join(timeout=2.0)

        if timed_out.is_set():
            raise RuntimeError(f"git 命令执行超时（>{timeout}s）")

        stdout_text = b"".join(stdout_chunks).decode("utf-8", "replace")
        stderr_text = "\n".join(stderr_lines)
        return returncode, stdout_text, stderr_text

    def is_present(self) -> bool:
        return os.path.isfile(os.path.join(self.repo, "levels.json"))

    def status(self) -> dict[str, object]:
        state = self._load_state()
        with self._progress_lock:
            progress = dict(self._progress)
        return {
            "present": self.is_present(),
            "repo": self.repo,
            "has_git": self.find_git() is not None,
            "has_git_dir": os.path.isdir(os.path.join(self.repo, ".git")),
            "last_check": state.get("last_check"),
            "last_head": state.get("last_head"),
            "last_error": state.get("last_error", ""),
            "mirror": self.get_mirror(),
            "mirrors": [dict(m) for m in MIRROR_PRESETS],
            "progress": progress,
        }

    def _clone_fresh(
        self,
        remote_url: str,
        on_progress: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        os.makedirs(os.path.dirname(self.repo), exist_ok=True)
        if os.path.isdir(self.repo) and not os.listdir(self.repo):
            os.rmdir(self.repo)
        if os.path.exists(self.repo):
            raise RuntimeError(f"目标目录已存在但不是 git 仓库: {self.repo}")
        logger.info("Cloning %s into %s (shallow depth=1)...", remote_url, self.repo)
        self._emit_progress(
            active=True,
            stage="cloning",
            percent=None,
            message="正在连接远程仓库并准备克隆...",
            on_progress=on_progress,
        )
        rc, stdout_text, stderr_text = self._run_git_streaming(
            "clone",
            "--depth",
            "1",
            "--single-branch",
            "--progress",
            remote_url,
            self.repo,
            cwd_repo=False,
            timeout=GIT_TIMEOUT_S * 2,
            on_progress=on_progress,
        )
        if rc != 0:
            err = (stderr_text or stdout_text or "").strip()
            raise RuntimeError(f"git clone 失败: {err}")

    def _get_origin_url(self) -> str | None:
        try:
            proc = self._run_git("remote", "get-url", "origin", timeout=20)
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        return (proc.stdout or "").strip()

    def _set_origin_url(self, remote_url: str) -> None:
        proc = self._run_git("remote", "set-url", "origin", remote_url, timeout=20)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"切换镜像地址失败: {err}")

    def _origin_ok(self) -> bool:
        url = self._get_origin_url()
        return url is not None and "ArknightsGameResource" in url

    def _local_head(self) -> str:
        proc = self._run_git("rev-parse", "HEAD", timeout=20)
        if proc.returncode != 0:
            raise RuntimeError(f"读取本地版本失败: {(proc.stderr or '').strip()}")
        return (proc.stdout or "").strip()

    def _remote_head(self) -> str:
        proc = self._run_git("ls-remote", "origin", "HEAD", timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"连接远程仓库失败: {(proc.stderr or '').strip()}")
        lines = (proc.stdout or "").strip().splitlines()
        if not lines:
            raise RuntimeError("远程仓库没有返回 HEAD 引用")
        return lines[0].split()[0]

    def _is_dirty(self) -> bool:
        proc = self._run_git("status", "--porcelain", timeout=20)
        return proc.returncode == 0 and bool((proc.stdout or "").strip())

    def _extract_gamedata(self) -> None:
        for name in ("character_table.json", "token_table.json"):
            # Try working-tree copy first (works for both clone and bundled resources)
            direct = os.path.join(self.repo, "gamedata", "excel", name)
            if os.path.isfile(direct):
                with open(direct, "rb") as fh:
                    raw = fh.read()
                atomic_write_bytes(os.path.join(self.gamedata_root, name), raw)
                continue
            proc = self._run_git(
                "show", f"HEAD:gamedata/excel/{name}", timeout=GIT_TIMEOUT_S, text=False
            )
            if proc.returncode != 0:
                err = (proc.stderr or b"").decode("utf-8", "replace").strip()
                raise RuntimeError(f"提取 {name} 失败: {err}")
            atomic_write_bytes(os.path.join(self.gamedata_root, name), proc.stdout or b"")

    def _refresh_mapping(self) -> int:
        existing: dict[str, str] = {}
        if os.path.exists(self.mapping_path):
            try:
                with open(self.mapping_path, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    existing = {str(k): str(v) for k, v in loaded.items()}
            except (OSError, json.JSONDecodeError):
                existing = {}
        mapping = build_operator_mapping(
            existing=existing,
            write=True,
            gamedata_root=self.gamedata_root,
            mapping_path=self.mapping_path,
        )
        return len(mapping)

    def _clear_caches(self) -> None:
        if self._on_cache_clear is not None:
            try:
                self._on_cache_clear()
            except Exception:
                logger.exception("Failed to clear resource caches")

    def update(
        self,
        force: bool = False,
        mirror: str | None = None,
        on_progress: Callable[[dict[str, object]], None] | None = None,
    ) -> dict[str, object]:
        """Bootstrap (clone if missing) or fast-forward update local game resources."""
        with RESOURCE_LOCK:
            with self._update_active_lock:
                self._sync_active = True
            try:
                state = self._load_state()
                now = time.time()

                if mirror is not None:
                    effective_mirror = mirror.strip() or "direct"
                    self._save_state(mirror=effective_mirror)
                else:
                    effective_mirror = self.get_mirror()

                if not force:
                    last = float(state.get("last_check") or 0)
                    if last and now - last < AUTO_INTERVAL_S and self.is_present():
                        return {
                            "status": "skipped",
                            "mirror": effective_mirror,
                            "message": "距离上次检查未满 6 小时",
                        }

                remote_url = self.build_remote_url(effective_mirror, remote=self.remote)
                self._emit_progress(
                    active=True,
                    stage="preparing",
                    percent=None,
                    message="正在检查 Git 与本地资源状态...",
                    on_progress=on_progress,
                )

                try:
                    self.git_exe = self.find_git()
                    if self.git_exe is None:
                        raise RuntimeError(
                            "找不到 git.exe，请安装 Git for Windows 或将 git 加入 PATH"
                        )

                    cloned = False
                    if not os.path.isdir(os.path.join(self.repo, ".git")):
                        self._clone_fresh(remote_url, on_progress=on_progress)
                        cloned = True

                    if not self._origin_ok():
                        raise RuntimeError("本地数据仓库 origin 与 ArknightsGameResource 不匹配")

                    if not cloned:
                        current_origin = self._get_origin_url()
                        if current_origin != remote_url:
                            logger.info(
                                "Switching resource git origin: %s -> %s",
                                current_origin,
                                remote_url,
                            )
                            self._set_origin_url(remote_url)

                    if not cloned and self._is_dirty():
                        raise RuntimeError("本地数据目录有未提交修改，已跳过自动更新")

                    old = self._local_head()
                    if cloned:
                        self._emit_progress(
                            active=True,
                            stage="extracting",
                            percent=99,
                            message="正在提取干员数据并重建索引...",
                            on_progress=on_progress,
                        )
                        self._extract_gamedata()
                        count = self._refresh_mapping()
                        self._clear_caches()
                        self._save_state(
                            last_check=now,
                            last_head=old,
                            last_error="",
                            mirror=effective_mirror,
                        )
                        msg = f"首次拉取完成：{old[:12]}，角色映射 {count} 条"
                        logger.info(msg)
                        self._emit_progress(
                            active=False,
                            stage="done",
                            percent=100,
                            message=msg,
                            on_progress=on_progress,
                        )
                        return {
                            "status": "cloned",
                            "old": "",
                            "new": old,
                            "count": count,
                            "mirror": effective_mirror,
                            "message": msg,
                        }

                    self._emit_progress(
                        active=True,
                        stage="checking",
                        percent=None,
                        message="正在检查远程仓库最新版本...",
                        on_progress=on_progress,
                    )
                    remote = self._remote_head()
                    if old == remote:
                        self._emit_progress(
                            active=True,
                            stage="extracting",
                            percent=99,
                            message="已是最新，正在校验本地索引...",
                            on_progress=on_progress,
                        )
                        self._extract_gamedata()
                        count = self._refresh_mapping()
                        self._clear_caches()
                        self._save_state(
                            last_check=now,
                            last_head=old,
                            last_error="",
                            mirror=effective_mirror,
                        )
                        msg = f"已是最新：{old[:12]}"
                        logger.info(msg)
                        self._emit_progress(
                            active=False,
                            stage="done",
                            percent=100,
                            message=msg,
                            on_progress=on_progress,
                        )
                        return {
                            "status": "up-to-date",
                            "old": old,
                            "new": old,
                            "count": count,
                            "mirror": effective_mirror,
                            "message": msg,
                        }

                    self._emit_progress(
                        active=True,
                        stage="pulling",
                        percent=None,
                        message="发现新版本，正在拉取更新...",
                        on_progress=on_progress,
                    )
                    rc, stdout_text, stderr_text = self._run_git_streaming(
                        "pull",
                        "--ff-only",
                        "--progress",
                        timeout=GIT_TIMEOUT_S,
                        on_progress=on_progress,
                    )
                    if rc != 0:
                        err = (stderr_text or stdout_text or "").strip()
                        raise RuntimeError(f"git pull 失败: {err}")

                    new = self._local_head()
                    self._emit_progress(
                        active=True,
                        stage="extracting",
                        percent=99,
                        message="正在提取干员数据并重建索引...",
                        on_progress=on_progress,
                    )
                    self._extract_gamedata()
                    count = self._refresh_mapping()
                    self._clear_caches()
                    self._save_state(
                        last_check=now,
                        last_head=new,
                        last_error="",
                        mirror=effective_mirror,
                    )
                    msg = f"已更新：{old[:12]} -> {new[:12]}，角色映射 {count} 条"
                    logger.info(msg)
                    self._emit_progress(
                        active=False,
                        stage="done",
                        percent=100,
                        message=msg,
                        on_progress=on_progress,
                    )
                    return {
                        "status": "updated",
                        "old": old,
                        "new": new,
                        "count": count,
                        "mirror": effective_mirror,
                        "message": msg,
                    }
                except Exception as exc:
                    self._save_state(last_check=now, last_error=str(exc), mirror=effective_mirror)
                    msg = f"更新失败：{exc}"
                    logger.warning(msg)
                    self._emit_progress(
                        active=False,
                        stage="error",
                        percent=None,
                        message=msg,
                        on_progress=on_progress,
                    )
                    return {"status": "error", "mirror": effective_mirror, "message": msg}
            finally:
                with self._update_active_lock:
                    self._sync_active = False

    def start_update_async(
        self,
        force: bool = True,
        mirror: str | None = None,
        on_progress: Callable[[dict[str, object]], None] | None = None,
        on_done: Callable[[dict[str, object]], None] | None = None,
    ) -> bool:
        """Start an asynchronous resource update thread; returns False if already running."""
        with self._update_active_lock:
            if (
                self._async_active
                or self._sync_active
                or (self._thread is not None and self._thread.is_alive())
            ):
                return False
            self._async_active = True

        def _worker() -> None:
            try:
                result = self.update(force=force, mirror=mirror, on_progress=on_progress)
            except Exception as exc:
                result = {"status": "error", "message": f"更新失败：{exc}"}
            finally:
                with self._update_active_lock:
                    self._async_active = False
            if on_done is not None:
                try:
                    on_done(result)
                except Exception:
                    logger.exception("Resource update callback failed")

        self._thread = threading.Thread(
            target=_worker, daemon=True, name="waa-resource-update"
        )
        self._thread.start()
        return True

    def start_background(self, report: Callable[[dict[str, object]], None] | None = None) -> None:
        self.start_update_async(force=False, on_done=report)
