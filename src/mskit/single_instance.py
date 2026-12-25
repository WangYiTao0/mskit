"""跨平台单实例守卫：同一个 app_id 同时只允许一个实例运行。

机制与 ``msui.single_instance`` 保持完全对齐，便于后续 ``msui`` 兼容层平滑转发，
并确保同一小程序的界面进程与无头定时进程共享同一把锁：

- **Windows**：命名 mutex（``Local\\msui-<app_id>``，ctypes ``CreateMutexW`` +
  ``ERROR_ALREADY_EXISTS``），内核对象随进程消亡自动释放，无残留死锁。
- **POSIX（macOS / Linux）**：系统临时目录下的 ``flock`` 锁文件（``msui-<app_id>.lock``），
  同样随进程退出自动释放。

两条硬纪律：
1. **防空 id**：空串、纯空白或非字符串立即报错，避免不同工具共用裸前缀锁。
2. **失败朝「放行」降级**：遇到权限不足、临时目录不可写、不支持 flock 等系统故障时，
   记录日志并返回 ``True``，绝不因为守卫自身故障把正常业务程序挡死。
"""
from __future__ import annotations

import atexit
import contextlib
import errno
import logging
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

__all__ = [
    "ERROR_ALREADY_EXISTS",
    "MUTEX_PREFIX",
    "SW_RESTORE",
    "AcquireLock",
    "acquire",
    "lock_path",
    "mutex_name",
    "raise_existing_window",
]

_log = logging.getLogger(__name__)

# 与 msui.single_instance 保持一致的前缀，保证 GUI 与无头/CLI 共用同一命名空间。
MUTEX_PREFIX = "Local\\msui-"

# CreateMutexW 之后 GetLastError 的这个值表示名字已被其他实例创建（winerror.h）。
ERROR_ALREADY_EXISTS = 183

# ShowWindow 的命令码（winuser.h）：把最小化的窗口还原。
SW_RESTORE = 9

# 拿到的锁挂在模块级列表上防止被 GC 回收，随进程退出通过 atexit 显式关闭释放。
_held: list[object] = []


def _release_held() -> None:
    """进程退出时安全关闭仍持有的文件句柄，兼容 Windows 整数句柄与测试桩对象。"""
    while _held:
        handle = _held.pop()
        close = getattr(handle, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()


atexit.register(_release_held)

# 注入缝形状：app_id -> 持有对象（拿到锁）或 None（已被占用）。
AcquireLock = Callable[[str], object | None]


def _validate_app_id(app_id: str) -> str:
    if not isinstance(app_id, str):
        raise TypeError(
            f"app_id 必须是非空字符串（miniprog.toml 的 id），收到 {type(app_id).__name__}"
        )
    if not app_id.strip():
        raise ValueError("app_id 不能为空或纯空白：空 id 会导致不同小程序共用同一把单实例锁。")
    if any(ch in app_id for ch in ("/", "\\", "\x00")) or ".." in app_id:
        raise ValueError(
            "app_id 不能包含路径分隔符（/、\\）、空字符或 '..'，以免触发路径穿越或导致系统锁名非法。"
        )
    return app_id


def mutex_name(app_id: str) -> str:
    """Windows 命名 mutex 的完整名字。``app_id`` 使用 ``miniprog.toml`` 的 ``id``。"""
    normalized = _validate_app_id(app_id)
    return f"{MUTEX_PREFIX}{normalized}"


def lock_path(app_id: str) -> Path:
    """POSIX 侧锁文件路径：系统临时目录下 ``msui-<app_id>.lock``。"""
    normalized = _validate_app_id(app_id)
    return Path(tempfile.gettempdir()) / f"msui-{normalized}.lock"


def _acquire_posix(path: Path) -> object | None:
    """POSIX：对锁文件加非阻塞独占 flock。拿到返回文件对象，被占返回 None。"""
    import fcntl

    handle = path.open("a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if isinstance(exc, BlockingIOError) or exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None
        raise
    return handle


def _acquire_windows(app_id: str) -> object | None:
    """Windows：创建命名 mutex。名字已存在返回 None。"""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.CreateMutexW(None, False, mutex_name(app_id))
    last_error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(last_error)
    if last_error == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return handle


def acquire(
    app_id: str,
    *,
    platform: str | None = None,
    acquire_lock: AcquireLock | None = None,
) -> bool:
    """尝试成为 ``app_id`` 的唯一实例。``True`` 表示可继续运行，``False`` 表示已有实例在跑。

    空 ``app_id`` 会立刻抛 ``ValueError``（非字符串抛 ``TypeError``）；
    实际加锁阶段的底层异常一律按「放行」降级返回 ``True``。
    """
    normalized = _validate_app_id(app_id)

    if acquire_lock is None:
        resolved_platform = platform if platform is not None else sys.platform
        if resolved_platform == "win32":
            acquire_lock = _acquire_windows
        else:
            acquire_lock = lambda aid: _acquire_posix(lock_path(aid))  # noqa: E731

    try:
        held = acquire_lock(normalized)
    except Exception:  # noqa: BLE001 - 单实例守卫自身异常一律朝放行降级，不挡死业务程序
        _log.info("单实例守卫加锁失败，按「放行」处理（id=%s）", normalized, exc_info=True)
        return True

    if held is None:
        return False
    _held.append(held)
    return True


def raise_existing_window(
    title: str,
    *,
    platform: str | None = None,
    find_window: Callable[[str], int] | None = None,
    set_foreground: Callable[[int], bool] | None = None,
) -> bool:
    """尽力把已打开的窗口带到前台。带成返回 ``True``，其余一律返回 ``False``。"""
    resolved_platform = platform if platform is not None else sys.platform
    if resolved_platform != "win32":
        _log.info("带前台：非 Windows（%s），no-op", resolved_platform)
        return False

    finder = find_window if find_window is not None else _find_window
    raiser = set_foreground if set_foreground is not None else _set_foreground
    try:
        hwnd = finder(title)
        if not hwnd:
            _log.info("带前台：没找到标题为 %r 的窗口", title)
            return False
        return bool(raiser(hwnd))
    except Exception:  # noqa: BLE001 - 尽力而为的唤起动作，任何异常都只降级返回 False
        _log.info("带前台失败，静默退出", exc_info=True)
        return False


def _find_window(title: str) -> int:
    """Windows：按窗口标题找顶层窗口 HWND，找不到返回 0。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    return int(user32.FindWindowW(None, title) or 0)


def _set_foreground(hwnd: int) -> bool:
    """Windows：仅在最小化时还原，再尝试切到前台。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    return bool(user32.SetForegroundWindow(hwnd))
