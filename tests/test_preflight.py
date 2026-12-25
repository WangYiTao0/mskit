"""mskit.preflight 单元测试：路径可达/可写、超时防卡死、TCP 探针与聚合容错。"""
from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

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

    # 端口关闭后应返回失败与人话建议
    fail_item = check_tcp_reachable("127.0.0.1", port, name="已关闭服务", timeout_sec=1.0)
    assert fail_item.ok is False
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


def test_check_path_accessible_rejects_none_and_non_path_inputs():
    none_item = check_path_accessible(None, name="导出目录")  # type: ignore[arg-type]
    assert none_item.ok is False
    assert none_item.name == "导出目录"
    assert "未配置" in none_item.message
    assert none_item.hint != ""

    none_default_name = check_path_accessible(None)  # type: ignore[arg-type]
    assert none_default_name.ok is False
    assert none_default_name.name == "(空路径)"

    for bad in (123, ["a"], {"p": 1}, object()):
        item = check_path_accessible(bad, name="共享盘")  # type: ignore[arg-type]
        assert item.ok is False
        assert item.name == "共享盘"
        assert "路径格式无效" in item.message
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

    for bad_float in (float("inf"), float("-inf"), float("nan"), 5432.5, 0.1, -1.5):
        item = check_tcp_reachable("127.0.0.1", bad_float, name="内网库")  # type: ignore[arg-type]
        assert item.ok is False
        assert "端口号无效" in item.message
        assert item.hint != ""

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


def _install_scandir_spy(monkeypatch) -> list[dict[str, int | bool]]:
    def _forbid_listdir(_path):
        raise AssertionError("目录可读性预检不应调用 os.listdir")

    real_scandir = os.scandir
    records: list[dict[str, int | bool]] = []

    class _CountingScandir:
        def __init__(self, path):
            self._inner = real_scandir(path)
            self.record: dict[str, int | bool] = {"next_calls": 0, "yielded": 0, "closed": False}
            records.append(self.record)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            self.record["closed"] = True
            return self._inner.__exit__(exc_type, exc_val, exc_tb)

        def __iter__(self):
            return self

        def __next__(self):
            self.record["next_calls"] = int(self.record["next_calls"]) + 1
            entry = next(self._inner)
            self.record["yielded"] = int(self.record["yielded"]) + 1
            return entry

    monkeypatch.setattr(os, "listdir", _forbid_listdir)
    monkeypatch.setattr(os, "scandir", _CountingScandir)
    return records


def test_check_path_accessible_dir_uses_scandir_at_most_one_item(tmp_path: Path, monkeypatch):
    non_empty_dir = tmp_path / "many_files"
    non_empty_dir.mkdir()
    for idx in range(5):
        (non_empty_dir / f"file_{idx}.txt").write_text(str(idx), encoding="utf-8")

    records = _install_scandir_spy(monkeypatch)

    read_item = check_path_accessible(non_empty_dir, writable=False)
    assert read_item.ok is True
    assert "目录可正常访问" in read_item.message

    write_item = check_path_accessible(non_empty_dir, writable=True)
    assert write_item.ok is True
    assert "目录可读可写" in write_item.message

    assert records == [
        {"next_calls": 1, "yielded": 1, "closed": True},
        {"next_calls": 1, "yielded": 1, "closed": True},
    ]


def test_check_path_accessible_empty_dir_and_permission_denied(tmp_path: Path, monkeypatch):
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()

    records = _install_scandir_spy(monkeypatch)

    empty_item = check_path_accessible(empty_dir, writable=False)
    assert empty_item.ok is True
    assert "目录可正常访问" in empty_item.message
    assert records == [{"next_calls": 1, "yielded": 0, "closed": True}]

    def _deny_scandir(_path):
        raise PermissionError("Access is denied")

    monkeypatch.setattr(os, "scandir", _deny_scandir)

    denied_read = check_path_accessible(empty_dir, writable=False)
    assert denied_read.ok is False
    assert "没有读取权限" in denied_read.message
    assert denied_read.hint != ""

    denied_write = check_path_accessible(empty_dir, writable=True)
    assert denied_write.ok is False
    assert "没有写入权限" in denied_write.message
    assert denied_write.hint != ""


def test_check_tcp_reachable_handles_none_overflow_and_keeps_str_and_int_float_ports():
    class _OverflowPort:
        def __int__(self) -> int:
            raise OverflowError("port overflow")

    for bad_port in (None, _OverflowPort()):
        item = check_tcp_reachable("127.0.0.1", bad_port, name="内网库")  # type: ignore[arg-type]
        assert item.ok is False
        assert item.name == "内网库"
        assert "端口号无效" in item.message
        assert item.hint != ""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        str_item = check_tcp_reachable("127.0.0.1", str(port), name="字符串端口", timeout_sec=1.0)  # type: ignore[arg-type]
        assert str_item.ok is True
        assert str_item.name == "字符串端口"
        # Windows 上只容纳一条待接连接，先接收第一条，再验证第二种端口。
        server.settimeout(1.0)
        server.accept()[0].close()

        float_item = check_tcp_reachable("127.0.0.1", float(port), name="整数浮点端口", timeout_sec=1.0)  # type: ignore[arg-type]
        assert float_item.ok is True
        assert float_item.name == "整数浮点端口"


def test_check_path_accessible_handles_broken_pathlike_objects():
    class _BytesPathLike:
        def __fspath__(self) -> bytes:
            return b"/tmp/demo"

    class _ValueErrorPathLike:
        def __fspath__(self) -> str:
            raise ValueError("bad path")

    for bad_path in (_BytesPathLike(), _ValueErrorPathLike()):
        item = check_path_accessible(bad_path, name="配置目录")  # type: ignore[arg-type]
        assert item.ok is False
        assert item.name == "配置目录"
        assert "路径格式无效" in item.message
        assert item.hint != ""
