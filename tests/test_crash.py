"""mskit.crash 测试：主线程/子线程异常落盘、回调容错、KeyboardInterrupt 放行与恢复。"""
from __future__ import annotations

import datetime as dt
import sys
import threading
from pathlib import Path

from mskit.crash import CrashReport, install_exception_hooks
from mskit.runlog import RunLog, read_log_file


def test_main_thread_exception_logged_and_reported_in_plain_language(tmp_path: Path):
    runlog = RunLog(log_dir=tmp_path, clock=lambda: dt.datetime(2026, 12, 8, 10, 0, 0))
    reports: list[CrashReport] = []

    hooks = install_exception_hooks(
        runlog,
        on_error=reports.append,
        app_name="排产工具",
    )
    try:
        try:
            raise ValueError("secret_column_x is None")
        except ValueError as exc:
            sys.excepthook(type(exc), exc, exc.__traceback__)
    finally:
        hooks.uninstall()

    assert len(reports) == 1
    report = reports[0]
    assert report.app_name == "排产工具"
    assert report.exc_type == "ValueError"
    assert "secret_column_x" in report.exc_message
    assert "ValueError" in report.traceback_text
    assert "排产工具" in report.user_message
    assert "导出诊断日志" in report.user_message
    # 给用户看的中文人话中不暴露异常类名或技术变量名
    assert "ValueError" not in report.user_message
    assert "Traceback" not in report.user_message
    assert "secret_column_x" not in report.user_message
    assert report.to_dict()["exc_type"] == "ValueError"

    # 同步写入 RunLog 并触发落盘
    entries = read_log_file(tmp_path / "2026-12-08.log")
    assert len(entries) == 1
    assert entries[0]["level"] == "error"
    assert "ValueError" in entries[0]["text"]
    assert "导出诊断日志" in entries[0]["text"]


def test_child_thread_uncaught_exception_is_captured(tmp_path: Path):
    runlog = RunLog(log_dir=tmp_path, clock=lambda: dt.datetime(2026, 12, 8, 10, 5, 0))
    reports: list[CrashReport] = []
    done = threading.Event()

    def on_err(report: CrashReport) -> None:
        reports.append(report)
        done.set()

    with install_exception_hooks(runlog, on_error=on_err, app_name="后台任务") as hooks:
        assert hooks.installed is True

        def worker() -> None:
            raise RuntimeError("worker boom")

        t = threading.Thread(target=worker, name="SyncWorker")
        t.start()
        t.join(timeout=5)
        assert done.wait(timeout=5)

    assert hooks.installed is False
    assert len(reports) == 1
    assert reports[0].thread_name == "SyncWorker"
    assert reports[0].exc_type == "RuntimeError"
    assert "worker boom" in reports[0].traceback_text

    entries = read_log_file(tmp_path / "2026-12-08.log")
    assert len(entries) == 1
    assert "SyncWorker" in entries[0]["text"]


def test_keyboard_interrupt_passes_through_without_logging_or_callback():
    runlog = RunLog()
    called_prev: list[type[BaseException]] = []
    called_on_error: list[CrashReport] = []

    orig_sys = sys.excepthook
    orig_thread = threading.excepthook
    try:
        sys.excepthook = lambda exc_type, _val, _tb: called_prev.append(exc_type)
        hooks = install_exception_hooks(runlog, on_error=called_on_error.append)
        try:
            sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
        finally:
            hooks.uninstall()
    finally:
        sys.excepthook = orig_sys
        threading.excepthook = orig_thread

    assert called_prev == [KeyboardInterrupt]
    assert called_on_error == []
    assert runlog.since(0)["lines"] == []


def test_failing_callback_and_uninstall_restore_do_not_crash():
    prev_sys = sys.excepthook
    prev_thread = threading.excepthook

    def broken_callback(_report: CrashReport) -> None:
        raise RuntimeError("回调自身出错")

    hooks = install_exception_hooks(on_error=broken_callback)
    assert sys.excepthook is not prev_sys
    assert threading.excepthook is not prev_thread

    # 回调抛异常绝不再二次崩溃
    sys.excepthook(ZeroDivisionError, ZeroDivisionError("division by zero"), None)

    hooks.uninstall()
    assert sys.excepthook is prev_sys
    assert threading.excepthook is prev_thread
    # 重复卸载幂等安全
    hooks.uninstall()
    assert sys.excepthook is prev_sys
    assert threading.excepthook is prev_thread


def test_runlog_failure_still_invokes_on_error_and_default_app_name_message(monkeypatch):
    runlog = RunLog()
    monkeypatch.setattr(runlog, "error", lambda _msg: (_ for _ in ()).throw(OSError("disk dead")))
    reports: list[CrashReport] = []

    with install_exception_hooks(runlog, on_error=reports.append):
        sys.excepthook(RuntimeError, RuntimeError("boom"), None)

    assert len(reports) == 1
    assert reports[0].user_message.startswith("程序遇到意外问题")
    assert "导出诊断日志" in reports[0].user_message


def test_system_exit_main_passes_original_arguments(monkeypatch, tmp_path):
    runlog = RunLog(log_dir=tmp_path)
    calls, reports = [], []
    monkeypatch.setattr(sys, "excepthook", lambda *args: calls.append(args))
    exc = SystemExit(0)
    with install_exception_hooks(runlog, on_error=reports.append):
        sys.excepthook(SystemExit, exc, None)
    assert calls == [(SystemExit, exc, None)]
    assert reports == []
    assert runlog.since()["lines"] == []
    assert list(tmp_path.iterdir()) == []


def test_child_sys_exit_passes_to_original_hook(monkeypatch, tmp_path):
    runlog = RunLog(log_dir=tmp_path)
    calls, reports = [], []
    monkeypatch.setattr(threading, "excepthook", calls.append)
    with install_exception_hooks(runlog, on_error=reports.append):
        thread = threading.Thread(target=lambda: sys.exit(0))
        thread.start()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert len(calls) == 1
    assert calls[0].exc_type is SystemExit
    assert calls[0].exc_value.code == 0
    assert calls[0].thread is thread
    assert reports == []
    assert runlog.since()["lines"] == []
    assert list(tmp_path.iterdir()) == []


def test_child_keyboard_interrupt_passes_original_args(monkeypatch):
    runlog = RunLog()
    calls, reports = [], []
    monkeypatch.setattr(threading, "excepthook", calls.append)
    args = threading.ExceptHookArgs((KeyboardInterrupt, KeyboardInterrupt(), None, None))
    with install_exception_hooks(runlog, on_error=reports.append):
        threading.excepthook(args)
    assert calls == [args]
    assert reports == []
    assert runlog.since()["lines"] == []


def test_crash_hook_survives_exception_with_broken_str(monkeypatch, tmp_path):
    class _BrokenExc(Exception):
        def __str__(self) -> str:
            raise RuntimeError("str exploded")

    runlog = RunLog(log_dir=tmp_path)
    reports = []
    exc = _BrokenExc()
    with install_exception_hooks(runlog, on_error=reports.append, app_name="测试工具"):
        sys.excepthook(_BrokenExc, exc, None)

    assert len(reports) == 1
    assert reports[0].exc_type == "_BrokenExc"
    assert reports[0].exc_message == "<_BrokenExc>"
    assert "测试工具" in reports[0].user_message
    assert len(runlog.since()["lines"]) == 1
