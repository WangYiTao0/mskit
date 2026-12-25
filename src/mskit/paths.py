"""数据与日志目录寻址：遵循 MS-Launchpad 接入契约（§2.2）。

客户端拉起小程序时会注入环境变量 ``MSLAUNCHPAD_DATA_DIR``，指向跨版本持久目录
``apps/<id>/data``。本模块统一封装目录读取与回退：

- 优先读 ``MSLAUNCHPAD_DATA_DIR``（空串或纯空白视作未设置）；
- 未设置时退回调用方传入的 ``fallback``；
- 未传 ``fallback`` 时：冻结态（PyInstaller 等设置 ``sys.frozen``）退回可执行文件
  所在目录，源码态退回当前工作目录；
- 全程不主动抛异常；传入 ``ensure=True`` 时尽力建目录，遇权限或磁盘异常只记日志不崩。
"""
from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import sys
import uuid
from pathlib import Path

__all__ = [
    "DATA_DIR_ENV",
    "data_dir",
    "desktop_dir",
    "logs_dir",
]

DATA_DIR_ENV = "MSLAUNCHPAD_DATA_DIR"
_FOLDERID_DESKTOP_STR = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"

_log = logging.getLogger(__name__)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _windows_known_desktop_dir() -> Path | None:
    """通过 Windows SHGetKnownFolderPath 获取真实桌面路径（兼容 OneDrive 重定向）。"""
    ptr = ctypes.c_void_p()
    co_task_mem_free = None
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        guid = _GUID.from_buffer_copy(uuid.UUID(_FOLDERID_DESKTOP_STR).bytes_le)
        sh_get_known_folder_path = windll.shell32.SHGetKnownFolderPath
        co_task_mem_free = windll.ole32.CoTaskMemFree
        with contextlib.suppress(AttributeError, TypeError):
            sh_get_known_folder_path.argtypes = [
                ctypes.POINTER(_GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            sh_get_known_folder_path.restype = ctypes.c_int32
        with contextlib.suppress(AttributeError, TypeError):
            co_task_mem_free.argtypes = [ctypes.c_void_p]
            co_task_mem_free.restype = None
        hr = sh_get_known_folder_path(
            ctypes.byref(guid),
            ctypes.c_uint32(0),
            ctypes.c_void_p(0),
            ctypes.byref(ptr),
        )
        if hr != 0 or not ptr.value:
            return None
        raw_path = ctypes.wstring_at(ptr.value).strip()
        return Path(raw_path) if raw_path else None
    except Exception:  # noqa: BLE001 - 桌面解析失败时安全降级，绝不抛异常
        return None
    finally:
        if ptr.value and co_task_mem_free is not None:
            with contextlib.suppress(Exception):
                co_task_mem_free(ptr)


def desktop_dir() -> Path | None:
    """返回当前用户的真实桌面目录；目录不存在或解析失败时返回 ``None``，绝不抛异常。

    - Windows：优先调用 ``SHGetKnownFolderPath(FOLDERID_Desktop)``（兼容 OneDrive 重定向），
      失败时退回 ``Path.home() / "Desktop"``；
    - macOS / Linux：使用 ``Path.home() / "Desktop"``。
    """
    candidates: list[Path] = []
    if sys.platform == "win32":
        known = _windows_known_desktop_dir()
        if known is not None:
            candidates.append(known)

    with contextlib.suppress(Exception):
        candidates.append(Path.home() / "Desktop")

    for candidate in candidates:
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return None


def _default_fallback() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    try:
        return Path.cwd()
    except OSError:
        return Path(".")


def _ensure_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _log.warning("目录创建失败，继续返回原路径（原因类型=%s）", type(exc).__name__)


def data_dir(fallback: str | Path | None = None, *, ensure: bool = False) -> Path:
    """返回小程序用户数据目录，不主动抛异常。

    优先级：
    1. 环境变量 ``MSLAUNCHPAD_DATA_DIR``（去除首尾空白后非空）；
    2. 参数 ``fallback``（若传入非空路径）；
    3. 冻结态为 ``Path(sys.executable).parent``，源码态为 ``Path.cwd()``。
    """
    given = os.environ.get(DATA_DIR_ENV, "").strip()
    if given:
        target = Path(given)
    elif fallback is not None and (not isinstance(fallback, str) or fallback.strip()):
        target = Path(fallback.strip()) if isinstance(fallback, str) else Path(fallback)
    else:
        target = _default_fallback()

    if ensure:
        _ensure_dir(target)
    return target


def logs_dir(base_dir: str | Path | None = None, *, ensure: bool = False) -> Path:
    """返回运行日志目录 ``data_dir(fallback=base_dir) / "logs"``，不主动抛异常。"""
    target = data_dir(fallback=base_dir, ensure=False) / "logs"
    if ensure:
        _ensure_dir(target)
    return target
