"""线程安全的任务协作式取消令牌。

面向耗时导入、批量导出、接口拉取等需要支持用户点击「取消」的长任务：
- 业务代码在循环或关键步骤调用 ``token.raise_if_cancelled()`` 或检查 ``token.is_cancelled``；
- 界面或控制线程调用 ``token.cancel(reason=...)`` 触发取消并通知已注册回调；
- 若在已取消后注册 ``on_cancel(callback)``，会立即同步触发；回调异常被安全隔离，
  不会干扰其他回调或向外抛出二次错误。
"""
from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from typing import Any

__all__ = [
    "CancelToken",
    "TaskCancelled",
]

_DEFAULT_CANCEL_REASON = "操作已取消"


class TaskCancelled(Exception):
    """任务被用户或系统协作取消时抛出的异常，携带中文人话原因。"""

    def __init__(self, reason: str = _DEFAULT_CANCEL_REASON) -> None:
        self.reason = (reason or "").strip() or _DEFAULT_CANCEL_REASON
        super().__init__(self.reason)


class CancelToken:
    """线程安全的任务取消令牌。"""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason = ""
        self._callbacks: list[Callable[[], Any]] = []

    @property
    def is_cancelled(self) -> bool:
        """返回当前令牌是否已进入取消状态。"""
        return self._event.is_set()

    @property
    def reason(self) -> str:
        """返回取消原因；未取消时返回空字符串。"""
        with self._lock:
            return self._reason

    def cancel(self, reason: str = _DEFAULT_CANCEL_REASON) -> bool:
        """触发取消状态并执行所有已注册回调（幂等；重复调用不重复触发）。

        首次触发取消时返回 ``True``，若此前已取消则返回 ``False``。
        """
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = (reason or "").strip() or _DEFAULT_CANCEL_REASON
            self._event.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()

        for callback in callbacks:
            with contextlib.suppress(Exception):
                callback()
        return True

    def raise_if_cancelled(self) -> None:
        """若已取消则抛出 :class:`TaskCancelled`（携带取消原因）。"""
        if self._event.is_set():
            raise TaskCancelled(self.reason)

    def on_cancel(self, callback: Callable[[], Any]) -> None:
        """注册取消回调；若令牌已处于取消状态则立即触发，回调异常不向外抛。"""
        run_immediately = False
        with self._lock:
            if self._event.is_set():
                run_immediately = True
            else:
                self._callbacks.append(callback)

        if run_immediately:
            with contextlib.suppress(Exception):
                callback()
