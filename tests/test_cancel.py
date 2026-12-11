"""mskit.cancel 单元测试：线程安全取消、幂等性、回调隔离与多线程协作退出。"""
from __future__ import annotations

import threading
import time

import pytest

from mskit.cancel import CancelToken, TaskCancelled


def test_cancel_token_basic_lifecycle_and_idempotency():
    token = CancelToken()
    assert token.is_cancelled is False
    assert token.reason == ""
    token.raise_if_cancelled()

    assert token.cancel("用户手动取消") is True
    assert token.is_cancelled is True
    assert token.reason == "用户手动取消"

    # 重复 cancel 幂等，不覆盖首次原因
    assert token.cancel("第二次原因") is False
    assert token.reason == "用户手动取消"

    with pytest.raises(TaskCancelled) as exc_info:
        token.raise_if_cancelled()
    assert exc_info.value.reason == "用户手动取消"
    assert str(exc_info.value) == "用户手动取消"


def test_cancel_token_callbacks_before_and_after_cancel_and_exception_isolation():
    token = CancelToken()
    called: list[str] = []

    def _bad_cb() -> None:
        called.append("bad")
        raise RuntimeError("回调自身出错")

    token.on_cancel(_bad_cb)
    token.on_cancel(lambda: called.append("good"))

    # 触发取消时回调异常不向外抛，且后续回调仍执行
    assert token.cancel() is True
    assert token.reason == "操作已取消"
    assert called == ["bad", "good"]

    # 再次 cancel 不重复触发回调
    assert token.cancel() is False
    assert called == ["bad", "good"]

    # 已取消后再注册回调会立即触发，异常同样不向外抛
    token.on_cancel(lambda: (_ for _ in ()).throw(ValueError("late boom")))
    token.on_cancel(lambda: called.append("late_good"))
    assert called == ["bad", "good", "late_good"]


def test_cancel_token_multithreaded_worker_and_concurrent_cancel():
    token = CancelToken()
    started = threading.Event()
    caught: list[str] = []

    def _worker() -> None:
        started.set()
        try:
            while True:
                token.raise_if_cancelled()
                time.sleep(0.005)
        except TaskCancelled as exc:
            caught.append(exc.reason)

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    assert started.wait(timeout=1.0)

    cb_count = 0
    cb_lock = threading.Lock()

    def _inc() -> None:
        nonlocal cb_count
        with cb_lock:
            cb_count += 1

    token.on_cancel(_inc)

    # 多线程并发调用 cancel，应仅一次返回 True，回调仅执行一次
    results: list[bool] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(6)

    def _canceller(idx: int) -> None:
        barrier.wait()
        ok = token.cancel(f"线程 {idx} 取消")
        with results_lock:
            results.append(ok)

    threads = [threading.Thread(target=_canceller, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.0)

    worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert results.count(True) == 1
    assert cb_count == 1
    assert len(caught) == 1
    assert caught[0] == token.reason
