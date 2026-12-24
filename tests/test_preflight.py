"""mskit.preflight 单元测试：路径可达/可写、超时防卡死、TCP 探针与聚合容错。"""
from __future__ import annotations

import errno
import socket
import threading
import time
from pathlib import Path

import pytest

from mskit import preflight
from mskit.preflight import (
    PreflightItem,
    check_path_accessible,
    check_tcp_reachable,
    run_preflight,
)


def test_check_path_accessible_ok_and_missing(tmp_path: Path):
    sample = tmp_path / "input.csv"
    sample.write_text("a,b\n1,2\n", encoding="utf-8")

    dir_ok = check_path_accessible(tmp_path, name="工作目录", writable=True)
    assert dir_ok.ok is True
    assert dir_ok.name == "工作目录"
    assert dir_ok.to_dict()["ok"] is True

    file_ok = check_path_accessible(sample, writable=True)
    assert file_ok.ok is True

    missing_read = check_path_accessible(tmp_path / "missing.csv", writable=False)
    assert missing_read.ok is False
    assert "不存在" in missing_read.message
    assert missing_read.hint != ""

    # writable=True 且目标文件尚不存在、但父目录可写时应通过
    future_out = check_path_accessible(tmp_path / "new_output.xlsx", writable=True)
    assert future_out.ok is True


def test_check_path_accessible_times_out_quickly(tmp_path: Path, monkeypatch):
    gate = threading.Event()

    def _slow_probe(_target: Path, *, writable: bool) -> tuple[bool, str, str]:
        gate.wait(timeout=2.0)
        return (True, "late", "")

    monkeypatch.setattr(preflight, "_probe_path_sync", _slow_probe)

    started = time.monotonic()
    item = check_path_accessible(tmp_path, name="共享盘", timeout_sec=0.05)
    elapsed = time.monotonic() - started
    gate.set()

    assert item.ok is False
    assert item.name == "共享盘"
    assert "超时" in item.message
    assert item.hint != ""
    assert elapsed < 0.8


def test_check_tcp_reachable_success_and_failure():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        ok_item = check_tcp_reachable("127.0.0.1", port, name="本地测试服务", timeout_sec=1.0)
        assert ok_item.ok is True
        assert ok_item.name == "本地测试服务"

    # 端口关闭后应返回失败与人话建议，不泄露英文 strerror 或异常类名
    fail_item = check_tcp_reachable("127.0.0.1", port, name="已关闭服务", timeout_sec=1.0)
    assert fail_item.ok is False
    assert "拒绝连接" in fail_item.message
    assert "Connection refused" not in fail_item.message
    assert "ConnectionRefusedError" not in fail_item.message
    assert "OSError" not in fail_item.message
    assert fail_item.hint != ""


def test_check_tcp_reachable_timeout_message(monkeypatch):
    def _raise_timeout(_addr: tuple[str, int], timeout: float | None = None):
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", _raise_timeout)

    item = check_tcp_reachable("10.0.0.1", 5432, name="内网库", timeout_sec=0.2)
    assert item.ok is False
    assert "超时" in item.message
    assert "VPN" in item.hint


def test_run_preflight_aggregates_and_catches_unexpected_exceptions():
    def _ok_check() -> PreflightItem:
        return PreflightItem(name="A", ok=True, message="通过")

    def _broken_check() -> PreflightItem:
        raise RuntimeError("驱动加载失败")

    def _fail_check() -> PreflightItem:
        return PreflightItem(name="C", ok=False, message="不可达", hint="检查网络")

    ok_report = run_preflight([_ok_check])
    assert ok_report.ok is True
    assert len(ok_report.items) == 1
    assert ok_report.to_dict()["ok"] is True

    mixed_report = run_preflight([_ok_check, _broken_check, _fail_check])
    assert mixed_report.ok is False
    assert [item.ok for item in mixed_report.items] == [True, False, False]
    assert mixed_report.items[1].name == "_broken_check"
    assert "驱动加载失败" in mixed_report.items[1].message
    assert len(mixed_report.to_dict()["items"]) == 3


def test_check_path_accessible_rejects_blank_string_instead_of_probing_cwd():
    for raw in ("", "   "):
        item = check_path_accessible(raw, name="导出目录")
        assert item.ok is False
        assert item.name == "导出目录"
        assert "未配置" in item.message
        assert item.hint != ""


def test_check_tcp_reachable_validates_host_and_port_without_crashing():
    blank_host = check_tcp_reachable("   ", 5432, name="内网库")
    assert blank_host.ok is False
    assert "不能为空" in blank_host.message

    bad_port_str = check_tcp_reachable("127.0.0.1", "abc", name="内网库")  # type: ignore[arg-type]
    assert bad_port_str.ok is False
    assert "端口号无效" in bad_port_str.message

    bad_port_bool = check_tcp_reachable("127.0.0.1", True, name="内网库")  # type: ignore[arg-type]
    assert bad_port_bool.ok is False
    assert "端口号无效" in bad_port_bool.message

    for out_of_range in (0, -1, 65536):
        item = check_tcp_reachable("127.0.0.1", out_of_range, name="内网库")
        assert item.ok is False
        assert "有效范围" in item.message


def test_check_tcp_reachable_times_out_when_dns_or_connect_blocks(monkeypatch):
    gate = threading.Event()

    def _hanging_connect(_addr: tuple[str, int], timeout: float | None = None):
        # 模拟 Windows/macOS 上 getaddrinfo DNS 阻塞，无视 socket timeout
        gate.wait(timeout=2.0)
        raise TimeoutError("late")

    monkeypatch.setattr(socket, "create_connection", _hanging_connect)

    started = time.monotonic()
    item = check_tcp_reachable("db.internal", 5432, name="内网库", timeout_sec=0.05)
    elapsed = time.monotonic() - started
    gate.set()

    assert item.ok is False
    assert item.name == "内网库"
    assert "超时" in item.message
    assert elapsed < 0.8


def test_run_preflight_handles_non_preflight_item_return():
    def _bad_return():
        return None

    report = run_preflight([_bad_return])  # type: ignore[list-item]
    assert report.ok is False
    assert len(report.items) == 1
    assert report.items[0].name == "_bad_return"
    assert report.items[0].ok is False
    assert "格式异常" in report.items[0].message


@pytest.mark.parametrize(
    ("exc", "expected_cn", "forbidden_tokens"),
    [
        (
            OSError(errno.EACCES, "Permission denied"),
            "没有访问权限",
            ("Permission denied", "PermissionError", "OSError"),
        ),
        (
            OSError(errno.ENOSPC, "No space left on device"),
            "磁盘空间不足",
            ("No space left on device", "OSError"),
        ),
        (
            OSError(errno.EROFS, "Read-only file system"),
            "只读",
            ("Read-only file system", "OSError"),
        ),
        (
            OSError(errno.EIO, "Input/output error"),
            "读写出错",
            ("Input/output error", "OSError"),
        ),
        (
            OSError("unknown raw failure"),
            "文件系统访问异常",
            ("unknown raw failure", "OSError"),
        ),
    ],
)
def test_check_path_accessible_translates_os_errors_to_plain_chinese(
    tmp_path: Path,
    monkeypatch,
    exc: OSError,
    expected_cn: str,
    forbidden_tokens: tuple[str, ...],
):
    def _raise_exists(_self: Path) -> bool:
        raise exc

    monkeypatch.setattr(Path, "exists", _raise_exists)

    item = check_path_accessible(tmp_path, name="共享目录")
    assert item.ok is False
    assert expected_cn in item.message
    for token in forbidden_tokens:
        assert token not in item.message


def test_check_path_accessible_writable_disk_full_and_unexpected_exception(
    tmp_path: Path,
    monkeypatch,
):
    def _raise_enospc(_directory: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(preflight, "_probe_directory_writable", _raise_enospc)

    # 目标文件不存在但父目录磁盘满
    parent_full = check_path_accessible(tmp_path / "new.xlsx", name="导出路径", writable=True)
    assert parent_full.ok is False
    assert "磁盘空间不足" in parent_full.message
    assert "No space left on device" not in parent_full.message
    assert "OSError" not in parent_full.message

    # 目标目录本身磁盘满
    dir_full = check_path_accessible(tmp_path, name="导出目录", writable=True)
    assert dir_full.ok is False
    assert "磁盘空间不足" in dir_full.message
    assert "No space left on device" not in dir_full.message
    assert "OSError" not in dir_full.message

    # 线程兜底遇到非 OSError 时也不泄露英文异常信息
    def _raise_value_error(_target: Path, *, writable: bool):
        raise ValueError("embedded null byte")

    monkeypatch.setattr(preflight, "_probe_path_sync", _raise_value_error)
    unexpected = check_path_accessible(tmp_path, name="异常路径")
    assert unexpected.ok is False
    assert "系统未能完成路径检测" in unexpected.message
    assert "embedded null byte" not in unexpected.message
    assert "ValueError" not in unexpected.message


@pytest.mark.parametrize(
    ("exc", "expected_cn", "forbidden_tokens"),
    [
        (
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            "拒绝连接",
            ("Connection refused", "ConnectionRefusedError", "OSError"),
        ),
        (
            PermissionError(errno.EACCES, "Permission denied"),
            "防火墙或系统权限拦截",
            ("Permission denied", "PermissionError", "OSError"),
        ),
        (
            OSError(errno.ENETUNREACH, "Network is unreachable"),
            "当前网络不可达",
            ("Network is unreachable", "OSError"),
        ),
        (
            OSError(errno.EHOSTUNREACH, "No route to host"),
            "无法到达目标主机",
            ("No route to host", "OSError"),
        ),
        (
            ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
            "连接被对方重置",
            ("Connection reset by peer", "ConnectionResetError", "OSError"),
        ),
        (
            OSError("socket boom"),
            "网络连接异常",
            ("socket boom", "OSError"),
        ),
    ],
)
def test_check_tcp_reachable_translates_socket_errors_to_plain_chinese(
    monkeypatch,
    exc: OSError,
    expected_cn: str,
    forbidden_tokens: tuple[str, ...],
):
    def _raise_connect(_addr: tuple[str, int], timeout: float | None = None):
        raise exc

    monkeypatch.setattr(socket, "create_connection", _raise_connect)

    item = check_tcp_reachable("10.0.0.1", 5432, name="内网库", timeout_sec=0.5)
    assert item.ok is False
    assert expected_cn in item.message
    for token in forbidden_tokens:
        assert token not in item.message


def test_check_tcp_reachable_unexpected_exception_hides_raw_english(monkeypatch):
    def _raise_runtime(_addr: tuple[str, int], timeout: float | None = None):
        raise RuntimeError("raw socket state error")

    monkeypatch.setattr(socket, "create_connection", _raise_runtime)

    item = check_tcp_reachable("10.0.0.1", 5432, name="内网库", timeout_sec=0.5)
    assert item.ok is False
    assert "系统未能完成网络检测" in item.message
    assert "raw socket state error" not in item.message
    assert "RuntimeError" not in item.message
