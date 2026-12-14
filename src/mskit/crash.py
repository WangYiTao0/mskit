"""未捕获异常兜底：统一接管主线程与子线程异常并落盘。

接管 ``sys.excepthook`` 与 ``threading.excepthook``（放行 ``KeyboardInterrupt`` 与 ``SystemExit``），
在发生未捕获异常时：
1. 生成包含面向业务用户的中文人话提示与技术堆栈摘要的 :class:`CrashReport`；
2. 自动写入 ``RunLog.error(...)`` 触发落盘；
3. 安全通知 ``on_error(report)``，回调自身出错也不再引发二次崩溃。
"""
from __future__ import annotations

import contextlib
import sys
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Any

from mskit.runlog import RunLog

__all__ = [
    "CrashHooks",
    "CrashReport",
    "install_exception_hooks",
]


@dataclass(slots=True)
class CrashReport:
    """未捕获异常摘要：将「给用户看的中文人话」与「给维护者看的堆栈」清晰分离。"""

    app_name: str
    thread_name: str
    exc_type: str
    exc_message: str
    user_message: str
    traceback_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_name": self.app_name,
            "thread_name": self.thread_name,
            "exc_type": self.exc_type,
            "exc_message": self.exc_message,
            "user_message": self.user_message,
            "traceback_text": self.traceback_text,
        }


def _build_user_message(app_name: str) -> str:
    """生成符合「说人话」规范的中文故障提示（不含异常类名、堆栈或路径）。"""
    subject = app_name.strip() if app_name and app_name.strip() else "程序"
    return (
        f"{subject}遇到意外问题，本次操作未能完成。"
        "这通常是数据格式异常或临时环境问题引起的。"
        "请重新尝试；如果反复出现，请导出诊断日志并把文件发给 IT 或维护人员排查。"
    )


def _build_crash_report(
    exc_type: type[BaseException],
    exc_value: BaseException | None,
    exc_tb: TracebackType | None,
    *,
    app_name: str,
    thread_name: str,
) -> CrashReport:
    formatted = "".join(traceback.format_exception(exc_type, exc_value, exc_tb)).strip()
    if exc_value is None:
        exc_message = ""
    else:
        try:
            exc_message = str(exc_value)
        except Exception:  # noqa: BLE001 - 异常对象自身 __str__ 报错不得导致兜底钩子二次崩溃
            exc_message = f"<{type(exc_value).__name__}>"
    return CrashReport(
        app_name=app_name,
        thread_name=thread_name,
        exc_type=exc_type.__name__,
        exc_message=exc_message,
        user_message=_build_user_message(app_name),
        traceback_text=formatted,
    )


class CrashHooks:
    """已安装的异常钩子句柄，可调用 :meth:`uninstall` 幂等恢复原钩子。"""

    def __init__(
        self,
        *,
        prev_sys_hook: Callable[..., Any],
        prev_threading_hook: Callable[..., Any],
    ) -> None:
        self._prev_sys_hook = prev_sys_hook
        self._prev_threading_hook = prev_threading_hook
        self._installed = True

    @property
    def installed(self) -> bool:
        return self._installed

    def uninstall(self) -> None:
        """恢复安装前的 ``sys.excepthook`` 与 ``threading.excepthook``（可重复调用）。"""
        if not self._installed:
            return
        sys.excepthook = self._prev_sys_hook
        threading.excepthook = self._prev_threading_hook
        self._installed = False

    def __enter__(self) -> CrashHooks:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.uninstall()


def install_exception_hooks(
    runlog: RunLog | None = None,
    *,
    on_error: Callable[[CrashReport], None] | None = None,
    app_name: str = "",
) -> CrashHooks:
    """安装主线程与子线程未捕获异常兜底钩子，返回可恢复的 :class:`CrashHooks`。"""
    prev_sys_hook = sys.excepthook
    prev_threading_hook = threading.excepthook

    def _dispatch(report: CrashReport) -> None:
        if runlog is not None:
            # 记日志本身失败绝不再引发二次崩溃
            with contextlib.suppress(Exception):
                log_body = (
                    f"[未捕获异常][线程={report.thread_name}] {report.user_message}\n"
                    f"{report.traceback_text}"
                )
                runlog.error(log_body)
        if on_error is not None:
            # 业务/界面回调异常绝不再引发二次崩溃
            with contextlib.suppress(Exception):
                on_error(report)

    def _sys_hook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            prev_sys_hook(exc_type, exc_value, exc_tb)
            return
        report = _build_crash_report(
            exc_type,
            exc_value,
            exc_tb,
            app_name=app_name,
            thread_name=threading.current_thread().name,
        )
        _dispatch(report)

    def _threading_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not None and issubclass(args.exc_type, (KeyboardInterrupt, SystemExit)):
            prev_threading_hook(args)
            return
        exc_type = args.exc_type if args.exc_type is not None else BaseException
        thread_name = args.thread.name if args.thread is not None else "UnknownThread"
        report = _build_crash_report(
            exc_type,
            args.exc_value,
            args.exc_traceback,
            app_name=app_name,
            thread_name=thread_name,
        )
        _dispatch(report)

    sys.excepthook = _sys_hook
    threading.excepthook = _threading_hook
    return CrashHooks(
        prev_sys_hook=prev_sys_hook,
        prev_threading_hook=prev_threading_hook,
    )
