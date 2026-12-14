"""文件原子写入、占用检测与跨平台打开。

面向小程序常见的 Excel / JSON / 文本导出场景：
- 通过「同目录临时文件 + flush/fsync + os.replace」避免中途崩溃留下半截文件；
- 遇到 Excel 等程序独占打开导致的 ``PermissionError`` 或 Windows 占用错误时，
  统一转为携带中文人话提示的 :class:`FileBusyError`；
- 提供跨平台文件占用检测 :func:`is_file_locked` 与一键打开 :func:`open_path`
  （无头、定时任务及 pytest 环境自动静默不弹窗）。
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

__all__ = [
    "FileBusyError",
    "atomic_output",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "is_file_locked",
    "open_path",
]

_WIN_BUSY_ERRORS = frozenset({5, 32, 33})
_POSIX_LOCKED_ERRNOS = frozenset(
    err
    for err in (
        getattr(errno, "EACCES", None),
        getattr(errno, "EAGAIN", None),
        getattr(errno, "EWOULDBLOCK", None),
    )
    if err is not None
)


def _busy_message(path: Path) -> str:
    name = path.name or str(path)
    return f"文件正被其他程序占用（如 Excel），请先关闭「{name}」后重试。"


def _is_busy_oserror(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerror = getattr(exc, "winerror", None)
    return winerror in _WIN_BUSY_ERRORS


def _is_headless_or_test_env() -> bool:
    return (
        os.environ.get("MSLAUNCHPAD_SCHEDULED", "").strip() == "1"
        or os.environ.get("APP_SMOKE", "").strip() == "1"
        or bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
    )


class FileBusyError(OSError):
    """目标文件正被其他程序占用或无写入权限时抛出的业务可读异常。"""

    def __init__(self, path: str | Path, message: str | None = None) -> None:
        self.path = Path(path)
        self.user_message = message or _busy_message(self.path)
        super().__init__(self.user_message)

    def __str__(self) -> str:
        return self.user_message


@contextlib.contextmanager
def atomic_output(
    path: str | Path,
    *,
    mode: str = "wb",
    encoding: str | None = "utf-8",
    newline: str | None = "\n",
    suffix: str = ".tmp",
) -> Iterator[IO[Any]]:
    """原子输出上下文管理器：先写同目录临时文件，成功后再原子替换目标文件。

    - 正常退出时先执行 ``flush()`` 与 ``os.fsync()``，关闭后再 ``os.replace``；
    - 文本模式默认使用 LF（``newline="\\n"``），保证 Windows/macOS/Linux 行尾一致；
    - 块内或替换过程中发生任何异常时自动删除临时文件；
    - 仅在临时文件创建或替换阶段遇 ``PermissionError`` 或 Windows 文件占用错误
      （``winerror in (5, 32, 33)``）时，转抛 :class:`FileBusyError` 并附带面向业务用户的
      中文提示；用户代码块自身抛出的 ``PermissionError`` 原样透传，不误报为目标文件被占用。
    """
    target = Path(path)
    is_binary = "b" in mode
    tmp_path: Path | None = None
    user_raised = False

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        open_kwargs: dict[str, Any] = {
            "mode": mode,
            "dir": target.parent,
            "prefix": f".{target.name}.",
            "suffix": suffix,
            "delete": False,
        }
        if not is_binary:
            if encoding is not None:
                open_kwargs["encoding"] = encoding
            if newline is not None:
                open_kwargs["newline"] = newline

        with tempfile.NamedTemporaryFile(**open_kwargs) as tmp_file:
            tmp_path = Path(tmp_file.name)
            try:
                yield tmp_file
            except BaseException:
                user_raised = True
                raise
            if not tmp_file.closed:
                tmp_file.flush()
                with contextlib.suppress(OSError, ValueError):
                    os.fsync(tmp_file.fileno())

        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if not user_raised and _is_busy_oserror(exc):
            raise FileBusyError(target) from exc
        raise
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def atomic_write_bytes(path: str | Path, data: bytes) -> Path:
    """以原子方式写入二进制内容，返回目标路径。"""
    target = Path(path)
    with atomic_output(target, mode="wb") as fh:
        fh.write(data)
    return target


def atomic_write_text(
    path: str | Path,
    text: str,
    encoding: str = "utf-8",
    *,
    newline: str | None = "\n",
) -> Path:
    """以原子方式写入文本内容（默认 LF 行尾），返回目标路径。"""
    target = Path(path)
    with atomic_output(target, mode="w", encoding=encoding, newline=newline) as fh:
        fh.write(text)
    return target


def atomic_write_json(path: str | Path, obj: Any, *, indent: int = 2) -> Path:
    """以原子方式写入 UTF-8 JSON 文件（保留中文），返回目标路径。"""
    payload = json.dumps(obj, ensure_ascii=False, indent=indent) + "\n"
    return atomic_write_text(path, payload, encoding="utf-8")


def is_file_locked(path: str | Path) -> bool:
    """跨平台检查目标文件是否被其他进程独占占用或不可写。

    文件不存在或目标为目录时返回 ``False``。
    """
    target = Path(path)
    try:
        if not target.exists() or target.is_dir():
            return False
    except OSError:
        return True

    if sys.platform == "win32":
        return _is_file_locked_windows(target)
    return _is_file_locked_posix(target)


def _is_file_locked_windows(target: Path) -> bool:
    try:
        with target.open("r+b") as fh:
            try:
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                with contextlib.suppress(OSError):
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except ImportError:
                pass
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EDEADLK) or _is_busy_oserror(exc):
                    return True
        return False
    except FileNotFoundError:
        return False
    except OSError as exc:
        return _is_busy_oserror(exc)


def _is_file_locked_posix(target: Path) -> bool:
    try:
        with target.open("r+b") as fh:
            try:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with contextlib.suppress(OSError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except ImportError:
                pass
            except BlockingIOError:
                return True
            except OSError as exc:
                if exc.errno in _POSIX_LOCKED_ERRNOS:
                    return True
        return False
    except FileNotFoundError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno in _POSIX_LOCKED_ERRNOS


def open_path(path: str | Path) -> bool:
    """跨平台一键用系统默认程序打开文件或目录。

    在 ``MSLAUNCHPAD_SCHEDULED=1``、``APP_SMOKE=1`` 或 ``PYTEST_CURRENT_TEST`` 等
    无头/测试环境下自动静默返回 ``False``，不弹窗、不抛异常。
    """
    if _is_headless_or_test_env():
        return False

    try:
        target = Path(path).resolve()
        if not target.exists():
            return False
        target_str = str(target)

        if sys.platform == "win32":
            startfile = getattr(os, "startfile", None)
            if startfile is None:
                return False
            startfile(target_str)
            return True

        if sys.platform == "darwin":
            open_exe = Path("/usr/bin/open")
            executable = str(open_exe) if open_exe.is_file() else "open"
            subprocess.Popen([executable, target_str], shell=False)  # noqa: S603
            return True

        executable = next(
            (
                str(candidate)
                for candidate in (Path("/usr/bin/xdg-open"), Path("/bin/xdg-open"))
                if candidate.is_file()
            ),
            "xdg-open",
        )
        subprocess.Popen([executable, target_str], shell=False)  # noqa: S603
        return True
    except Exception:  # noqa: BLE001 - 打开外部程序失败时静默降级，不阻断主流程
        return False
