"""启动与执行前环境预检：防 UNC 共享盘卡死与短超时网络连通探针。

面向小程序启动自检与任务前置校验：
- :func:`check_path_accessible` 在守护线程中探测目录/文件可读或可写性，超时立即返回，
  防止 Windows UNC 共享盘断网时主线程或 UI 假死数十秒；
- :func:`check_tcp_reachable` 通过短超时 TCP 连接探测内网服务或数据库端口是否可达；
- :func:`run_preflight` 顺序执行一组检查项并聚合为 :class:`PreflightReport`，
  单个检查抛异常也兜底为 ``ok=False``，绝不导致预检本身崩溃。
"""
from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "PreflightItem",
    "PreflightReport",
    "check_path_accessible",
    "check_tcp_reachable",
    "run_preflight",
]


@dataclass(slots=True)
class PreflightItem:
    """单项环境预检结果，支持 ``to_dict()`` 直接返回给前端或 CLI JSON。"""

    name: str
    ok: bool
    message: str
    hint: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "message": self.message,
            "hint": self.hint,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass(slots=True)
class PreflightReport:
    """环境预检汇总报告。"""

    ok: bool
    items: list[PreflightItem]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "items": [item.to_dict() for item in self.items],
        }


def _probe_directory_writable(directory: Path) -> None:
    with tempfile.NamedTemporaryFile(
        dir=directory,
        prefix=".mskit_probe_",
        suffix=".tmp",
        delete=True,
    ) as fh:
        fh.write(b"ok")
        fh.flush()


def _probe_path_sync(target: Path, *, writable: bool) -> tuple[bool, str, str]:
    """同步执行单次路径可达/可写性探针，返回 ``(ok, message, hint)``。"""
    try:
        exists = target.exists()
    except OSError as exc:
        return (
            False,
            f"无法访问路径：{target}（{exc.strerror or type(exc).__name__}）",
            "请检查路径是否正确，以及网络共享盘或 VPN 是否已正常连接。",
        )

    if not exists:
        if writable:
            parent = target.parent
            try:
                if parent.is_dir():
                    _probe_directory_writable(parent)
                    return (True, f"目标目录可写入：{parent}", "")
            except PermissionError:
                return (
                    False,
                    f"目标目录没有写入权限：{parent}",
                    "请检查目录权限，或改选其他有写入权限的目录。",
                )
            except OSError as exc:
                return (
                    False,
                    f"目标父目录不可写：{parent}（{exc.strerror or type(exc).__name__}）",
                    "请确认目标路径所在目录已创建且磁盘空间充足。",
                )
        return (
            False,
            f"路径不存在或无法访问：{target}",
            "请确认路径拼写正确；若是共享盘，请先检查网络连接或 VPN。",
        )

    try:
        if target.is_dir():
            os.listdir(target)
            if writable:
                _probe_directory_writable(target)
                return (True, f"目录可读可写：{target}", "")
            return (True, f"目录可正常访问：{target}", "")

        with target.open("rb"):
            pass
        if writable:
            with target.open("r+b"):
                pass
            return (True, f"文件可读可写：{target}", "")
        return (True, f"文件可正常读取：{target}", "")
    except PermissionError:
        action = "写入" if writable else "读取"
        return (
            False,
            f"没有{action}权限或文件正被占用：{target}",
            "请检查访问权限；若目标文件正被 Excel 等程序打开，请先关闭后重试。",
        )
    except OSError as exc:
        return (
            False,
            f"路径检查失败：{target}（{exc.strerror or type(exc).__name__}）",
            "请检查网络共享盘、磁盘空间及访问权限后重试。",
        )


def check_path_accessible(
    path: str | Path,
    *,
    name: str = "",
    writable: bool = False,
    timeout_sec: float = 3.0,
) -> PreflightItem:
    """在守护线程中检查路径可达/可写性，超过 ``timeout_sec`` 立即返回失败。

    适用于 Windows UNC 共享盘等可能阻塞数十秒的路径检查，避免界面假死。
    """
    target = Path(path)
    label = name or str(target)
    effective_timeout = max(0.01, float(timeout_sec))
    result_box: list[tuple[bool, str, str]] = []

    def _worker() -> None:
        try:
            result_box.append(_probe_path_sync(target, writable=writable))
        except Exception as exc:  # noqa: BLE001 - 线程内兜底，绝不让未捕获异常溜出
            result_box.append(
                (
                    False,
                    f"路径检查异常：{target}（{exc}）",
                    "请检查路径及网络共享盘状态后重试。",
                )
            )

    started = time.monotonic()
    thread = threading.Thread(target=_worker, name="mskit-path-probe", daemon=True)
    thread.start()
    thread.join(timeout=effective_timeout)
    elapsed_ms = int((time.monotonic() - started) * 1000)

    if thread.is_alive() or not result_box:
        return PreflightItem(
            name=label,
            ok=False,
            message=f"路径检查超时（超过 {effective_timeout:g} 秒未响应）：{target}",
            hint="请检查网络共享盘、VPN 或移动存储设备是否正常连接后重试。",
            elapsed_ms=elapsed_ms,
        )

    ok, message, hint = result_box[0]
    return PreflightItem(
        name=label,
        ok=ok,
        message=message,
        hint=hint,
        elapsed_ms=elapsed_ms,
    )


def check_tcp_reachable(
    host: str,
    port: int,
    *,
    name: str = "",
    timeout_sec: float = 3.0,
) -> PreflightItem:
    """短超时 TCP 连通性检测，失败时返回面向业务用户的中文排查建议。"""
    label = name or f"{host}:{port}"
    effective_timeout = max(0.01, float(timeout_sec))
    started = time.monotonic()

    try:
        with socket.create_connection((host, int(port)), timeout=effective_timeout):
            pass
    except TimeoutError:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return PreflightItem(
            name=label,
            ok=False,
            message=f"连接超时（超过 {effective_timeout:g} 秒未响应）：{host}:{port}",
            hint="请检查公司网络或 VPN 是否已连接，以及目标服务端口是否开放。",
            elapsed_ms=elapsed_ms,
        )
    except socket.gaierror:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return PreflightItem(
            name=label,
            ok=False,
            message=f"无法解析服务器地址：{host}",
            hint="请检查地址拼写、DNS 设置，或确认已接入公司内网 / VPN。",
            elapsed_ms=elapsed_ms,
        )
    except OSError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return PreflightItem(
            name=label,
            ok=False,
            message=f"无法连接到 {host}:{port}（{exc.strerror or type(exc).__name__}）",
            hint="请确认目标服务已启动、端口号正确且未被防火墙拦截。",
            elapsed_ms=elapsed_ms,
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    return PreflightItem(
        name=label,
        ok=True,
        message=f"服务连接正常（{host}:{port}）",
        hint="",
        elapsed_ms=elapsed_ms,
    )


def run_preflight(checks: Sequence[Callable[[], PreflightItem]]) -> PreflightReport:
    """顺序执行一组预检项并返回汇总报告；单项抛异常也会安全兜底为失败。"""
    items: list[PreflightItem] = []
    for index, check in enumerate(checks, start=1):
        started = time.monotonic()
        try:
            item = check()
        except Exception as exc:  # noqa: BLE001 - 单项预检异常不得拖垮整体预检
            elapsed_ms = int((time.monotonic() - started) * 1000)
            fallback_name = getattr(check, "__name__", "") or f"check-{index}"
            items.append(
                PreflightItem(
                    name=fallback_name,
                    ok=False,
                    message=f"预检项执行失败：{exc}",
                    hint="请重试；若问题持续，请导出诊断包联系维护人员。",
                    elapsed_ms=elapsed_ms,
                )
            )
            continue
        items.append(item)

    return PreflightReport(ok=all(item.ok for item in items), items=items)
