"""mskit.single_instance 测试：防空 id、真锁互斥、跨进程无 stale、失败放行与带前台。"""
from __future__ import annotations

import ctypes
import errno
import os
import subprocess
import sys
import tempfile
import textwrap
import types
from pathlib import Path

import pytest

from mskit import single_instance

posix_only = pytest.mark.skipif(os.name != "posix", reason="flock 锁文件是 POSIX 侧实现")


@pytest.fixture(autouse=True)
def _release_held_locks(monkeypatch: pytest.MonkeyPatch):
    """隔离并释放每个用例期间持有的临时锁句柄，避免泄漏到解释器退出阶段。"""
    monkeypatch.setattr(single_instance, "_held", [])
    try:
        yield
    finally:
        single_instance._release_held()


def _real_posix_acquire(tmp_path: Path):
    return lambda app_id: single_instance._acquire_posix(tmp_path / f"{app_id}.lock")


# ---------------------------------------------------------------------------
# 防空 id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["", "   ", "\t\n"])
def test_empty_app_id_is_rejected(bad_id: str):
    with pytest.raises(ValueError, match="app_id"):
        single_instance.acquire(bad_id)
    with pytest.raises(ValueError, match="app_id"):
        single_instance.mutex_name(bad_id)
    with pytest.raises(ValueError, match="app_id"):
        single_instance.lock_path(bad_id)


@pytest.mark.parametrize("bad_id", [None, 123, False])
def test_non_string_app_id_raises_type_error(bad_id):
    with pytest.raises(TypeError, match="app_id"):
        single_instance.acquire(bad_id)


# ---------------------------------------------------------------------------
# POSIX 真锁与跨进程互斥
# ---------------------------------------------------------------------------


@posix_only
def test_first_acquire_succeeds_and_second_same_id_fails(tmp_path: Path):
    acq = _real_posix_acquire(tmp_path)
    assert single_instance.acquire("solo-a", acquire_lock=acq) is True
    assert single_instance.acquire("solo-a", acquire_lock=acq) is False
    assert single_instance.acquire("solo-b", acquire_lock=acq) is True


_CHILD = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    sys.path.insert(0, {src!r})
    from mskit import single_instance
    lock = Path({lock!r})
    got = single_instance.acquire("child", acquire_lock=lambda a: single_instance._acquire_posix(lock))
    print("GOT" if got else "BLOCKED", flush=True)
    time.sleep(float(sys.argv[1]))
    """
)


def _child(lock: Path, hold_seconds: float) -> subprocess.Popen[str]:
    src = str(Path(single_instance.__file__).resolve().parent.parent)
    code = _CHILD.format(src=src, lock=str(lock))
    return subprocess.Popen(
        [sys.executable, "-c", code, str(hold_seconds)],
        stdout=subprocess.PIPE,
        text=True,
    )


@posix_only
def test_two_processes_only_one_gets_lock_and_lock_releases_on_exit(tmp_path: Path):
    lock = tmp_path / "child.lock"
    with _child(lock, hold_seconds=30) as first:
        try:
            assert first.stdout is not None
            assert first.stdout.readline().strip() == "GOT"

            with _child(lock, hold_seconds=0) as second:
                assert second.stdout is not None
                assert second.stdout.readline().strip() == "BLOCKED"
                second.wait(timeout=10)
        finally:
            first.kill()
            first.wait(timeout=10)

    with _child(lock, hold_seconds=0) as after:
        assert after.stdout is not None
        assert after.stdout.readline().strip() == "GOT"
        after.wait(timeout=10)


def test_release_held_closes_handles_and_tolerates_non_closeable_or_failing():
    closed: list[str] = []

    class _GoodHandle:
        def close(self) -> None:
            closed.append("good")

    class _BrokenHandle:
        def close(self) -> None:
            closed.append("broken")
            raise OSError("模拟关闭失败")

    single_instance._held.extend(
        [
            _GoodHandle(),
            12345,  # Windows 整数句柄
            object(),  # 无 close 方法的测试桩对象
            types.SimpleNamespace(close="not-callable"),
            _BrokenHandle(),
        ]
    )

    single_instance._release_held()

    assert single_instance._held == []
    assert closed == ["broken", "good"]


@posix_only
def test_posix_lock_exits_without_resource_warning(tmp_path: Path):
    lock = tmp_path / "atexit.lock"
    src = str(Path(single_instance.__file__).resolve().parent.parent)
    code = textwrap.dedent(
        f"""
        import sys
        from pathlib import Path
        sys.path.insert(0, {src!r})
        from mskit import single_instance
        ok = single_instance.acquire(
            "atexit-check",
            acquire_lock=lambda _a: single_instance._acquire_posix(Path({str(lock)!r})),
        )
        assert ok is True
        """
    )
    res = subprocess.run(
        [sys.executable, "-X", "dev", "-W", "error::ResourceWarning", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "ResourceWarning" not in res.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="命名 mutex 只有 Windows 有")
def test_named_mutex_blocks_second_acquire():
    app_id = f"mskit-win-{os.getpid()}"
    assert single_instance.acquire(app_id) is True
    assert single_instance.acquire(app_id) is False


# ---------------------------------------------------------------------------
# 命名对齐、平台分支与降级纪律
# ---------------------------------------------------------------------------


def test_mutex_name_and_lock_path_align_with_msui():
    assert single_instance.mutex_name("counter") == "Local\\msui-counter"
    assert single_instance.mutex_name("  counter  ") == "Local\\msui-  counter  "
    path = single_instance.lock_path("counter")
    assert path.name == "msui-counter.lock"
    assert path.parent == Path(tempfile.gettempdir())


def test_platform_dispatch_and_degrade_to_allow(monkeypatch):
    seen_win: list[str] = []
    monkeypatch.setattr(
        single_instance, "_acquire_windows", lambda aid: seen_win.append(aid) or object()
    )
    assert single_instance.acquire("tool-a", platform="win32") is True
    assert seen_win == ["tool-a"]

    seen_posix: list[Path] = []
    monkeypatch.setattr(
        single_instance, "_acquire_posix", lambda p: seen_posix.append(p) or object()
    )
    assert single_instance.acquire("tool-a", platform="darwin") is True
    assert seen_posix == [single_instance.lock_path("tool-a")]

    def boom(_aid: str):
        raise PermissionError("临时目录不可写")

    assert single_instance.acquire("tool-a", acquire_lock=boom) is True


@posix_only
@pytest.mark.parametrize("err_no", [errno.EOPNOTSUPP, errno.ENOLCK, errno.EIO])
def test_posix_non_contention_oserror_degrades_to_allow(
    tmp_path: Path, monkeypatch, err_no: int
):
    import fcntl

    lock_file = tmp_path / "broken.lock"

    def fail_flock(_fd, _op):
        raise OSError(err_no, "simulated flock error")

    monkeypatch.setattr(fcntl, "flock", fail_flock)

    assert (
        single_instance.acquire(
            "broken",
            acquire_lock=lambda _aid: single_instance._acquire_posix(lock_file),
        )
        is True
    )


# ---------------------------------------------------------------------------
# 带前台
# ---------------------------------------------------------------------------


def test_raise_existing_window_behavior():
    assert single_instance.raise_existing_window("工具", platform="darwin") is False

    focused: list[int] = []
    assert (
        single_instance.raise_existing_window(
            "工具",
            platform="win32",
            find_window=lambda t: 1001 if t == "工具" else 0,
            set_foreground=lambda hwnd: focused.append(hwnd) or True,
        )
        is True
    )
    assert focused == [1001]

    assert (
        single_instance.raise_existing_window(
            "找不到",
            platform="win32",
            find_window=lambda _t: 0,
            set_foreground=lambda _h: True,
        )
        is False
    )

    def boom(_t: str) -> int:
        raise OSError("user32 不可用")

    assert (
        single_instance.raise_existing_window("工具", platform="win32", find_window=boom)
        is False
    )


@pytest.mark.parametrize(("iconic", "expect_restore"), [(1, True), (0, False)])
def test_set_foreground_restores_only_when_minimized(
    monkeypatch, iconic: int, expect_restore: bool
):
    calls: list[tuple[str, tuple]] = []

    class _Fn:
        def __init__(self, name: str, ret: int) -> None:
            self.name = name
            self.ret = ret
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            calls.append((self.name, args))
            return self.ret

    fake_user32 = types.SimpleNamespace(
        IsIconic=_Fn("IsIconic", iconic),
        ShowWindow=_Fn("ShowWindow", 1),
        SetForegroundWindow=_Fn("SetForegroundWindow", 1),
    )
    fake_wintypes = types.ModuleType("ctypes.wintypes")
    fake_wintypes.HWND = ctypes.c_void_p
    fake_wintypes.BOOL = ctypes.c_int

    monkeypatch.setitem(sys.modules, "ctypes.wintypes", fake_wintypes)
    monkeypatch.setattr(ctypes, "wintypes", fake_wintypes, raising=False)
    monkeypatch.setattr(
        ctypes,
        "WinDLL",
        lambda name, use_last_error=False: fake_user32
        if name == "user32" and use_last_error
        else None,
        raising=False,
    )

    assert single_instance._set_foreground(4242) is True
    expected = [("IsIconic", (4242,))]
    if expect_restore:
        expected.append(("ShowWindow", (4242, single_instance.SW_RESTORE)))
    expected.append(("SetForegroundWindow", (4242,)))
    assert calls == expected


@pytest.mark.parametrize("app_id", ["counter", "  counter  ", "\tcounter\t", "工具"])
def test_msui_naming_contract_preserves_nonempty_id(app_id):
    # msui/src/msui/single_instance.py uses these literal formats, with no normalization.
    assert single_instance.mutex_name(app_id) == f"Local\\msui-{app_id}"
    assert single_instance.lock_path(app_id) == Path(tempfile.gettempdir()) / f"msui-{app_id}.lock"
    seen = []
    assert not single_instance.acquire(app_id, acquire_lock=seen.append)
    assert seen == [app_id]


@pytest.mark.parametrize("bad_id", ["../evil", "a/b", r"a\b", "foo\x00bar", "..", "x/../y"])
def test_app_id_rejects_path_traversal_and_illegal_separators(bad_id: str):
    with pytest.raises(ValueError, match="app_id"):
        single_instance.acquire(bad_id)
    with pytest.raises(ValueError, match="app_id"):
        single_instance.mutex_name(bad_id)
    with pytest.raises(ValueError, match="app_id"):
        single_instance.lock_path(bad_id)
