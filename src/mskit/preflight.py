"""启动与执行前环境预检：防 UNC 共享盘卡死与短超时网络连通探针。

面向小程序启动自检与任务前置校验：
- :func:`check_path_accessible` 在守护线程中探测目录/文件可读或可写性，超时立即返回，
  防止 Windows UNC 共享盘断网时主线程或 UI 假死数十秒；
- :func:`check_tcp_reachable` 通过短超时 TCP 连接探测内网服务或数据库端口是否可达；
- :func:`run_preflight` 顺序执行一组检查项并聚合为 :class:`PreflightReport`，
  单个检查抛异常也兜底为 ``ok=False``，绝不导致预检本身崩溃。
"""
from __future__ import annotations

import errno
import math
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


def _errno_set(*names: str) -> frozenset[int]:
    return frozenset(
        value
        for name in names
        if isinstance((value := getattr(errno, name, None)), int)
    )


_ERRNO_PERMISSION = _errno_set("EACCES", "EPERM")
_ERRNO_DISK_FULL = _errno_set("ENOSPC", "EDQUOT")
_ERRNO_BUSY = _errno_set("EBUSY", "ETXTBSY")
_ERRNO_NET_UNREACH = _errno_set("ENETUNREACH", "ENETDOWN", "WSAENETUNREACH", "WSAENETDOWN")
_ERRNO_HOST_UNREACH = _errno_set("EHOSTUNREACH", "EHOSTDOWN", "WSAEHOSTUNREACH", "WSAEHOSTDOWN")
_ERRNO_PATH_NET = _ERRNO_NET_UNREACH | _ERRNO_HOST_UNREACH | _errno_set(
    "ENOTCONN", "ECONNRESET", "ECONNABORTED", "ETIMEDOUT"
)
_ERRNO_CONN_REFUSED = _errno_set("ECONNREFUSED", "WSAECONNREFUSED")
_ERRNO_CONN_RESET = _errno_set("ECONNRESET", "WSAECONNRESET")
_ERRNO_CONN_ABORTED = _errno_set("ECONNABORTED", "WSAECONNABORTED")
_ERRNO_TIMED_OUT = _errno_set("ETIMEDOUT", "WSAETIMEDOUT")
_ERRNO_BAD_ADDR = _errno_set("EADDRNOTAVAIL", "EINVAL", "WSAEADDRNOTAVAIL", "WSAEINVAL")


def _describe_path_error(exc: OSError, *, writable: bool = False) -> str:
    """把路径探针遇到的常见 OSError 翻成中文原因，不泄露英文 strerror 或异常类名。"""
    err = exc.errno
    winerr = getattr(exc, "winerror", None)

    if isinstance(exc, PermissionError) or err in _ERRNO_PERMISSION:
        return "没有写入权限" if writable else "没有访问权限"
    if isinstance(exc, FileNotFoundError) or err == errno.ENOENT:
        return "路径不存在或已被移除"
    if isinstance(exc, IsADirectoryError) or err == errno.EISDIR:
        return "目标路径是文件夹而非文件"
    if isinstance(exc, NotADirectoryError) or err == errno.ENOTDIR:
        return "上级路径不是有效目录"
    if isinstance(exc, FileExistsError) or err == errno.EEXIST:
        return "同名文件或目录已存在"
    if err in _ERRNO_DISK_FULL or winerr == 112:
        return "磁盘空间不足"
    if err == errno.EROFS:
        return "所在位置只读"
    if err in _ERRNO_BUSY or winerr in (32, 33):
        return "文件或目录正被其他程序占用"
    if err == errno.ENAMETOOLONG:
        return "路径或文件名过长"
    if err == errno.EINVAL:
        return "路径格式无效"
    if err == errno.EIO:
        return "磁盘或共享盘读写出错"
    if err in _ERRNO_PATH_NET or winerr in (53, 67):
        return "网络连接中断或共享盘不可达"
    return "文件系统访问异常"


def _describe_tcp_error(exc: OSError) -> str:
    """把 TCP 探测遇到的常见 OSError 翻成中文原因，不泄露英文 strerror 或异常类名。"""
    err = exc.errno

    if isinstance(exc, ConnectionRefusedError) or err in _ERRNO_CONN_REFUSED:
        return "目标端口拒绝连接，服务可能未启动"
    if isinstance(exc, TimeoutError) or err in _ERRNO_TIMED_OUT:
        return "连接超时，目标主机未响应"
    if isinstance(exc, ConnectionResetError) or err in _ERRNO_CONN_RESET:
        return "连接被对方重置"
    if isinstance(exc, ConnectionAbortedError) or err in _ERRNO_CONN_ABORTED:
        return "连接被意外中断"
    if err in _ERRNO_NET_UNREACH:
        return "当前网络不可达"
    if err in _ERRNO_HOST_UNREACH:
        return "无法到达目标主机"
    if isinstance(exc, PermissionError) or err in _ERRNO_PERMISSION:
        return "网络访问被防火墙或系统权限拦截"
    if err in _ERRNO_BAD_ADDR:
        return "目标地址或端口不可用"
    return "网络连接异常"


def _normalize_timeout(timeout_sec: float, default: float = 3.0) -> float:
    try:
        value = float(timeout_sec)
    except (TypeError, ValueError):
        value = default
    if not math.isfinite(value):
        value = default
    return max(0.01, value)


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
            f"无法访问路径：{target}（{_describe_path_error(exc, writable=writable)}）",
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
                    f"目标父目录不可写：{parent}（{_describe_path_error(exc, writable=True)}）",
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
            f"路径检查失败：{target}（{_describe_path_error(exc, writable=writable)}）",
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
    if isinstance(path, str) and not path.strip():
        return PreflightItem(
            name=name or "(空路径)",
            ok=False,
            message="未配置需要检查的路径",
            hint="请先填写有效的目录或文件路径后重试。",
            elapsed_ms=0,
        )

    target = Path(path.strip()) if isinstance(path, str) else Path(path)
    label = name or str(target)
    effective_timeout = _normalize_timeout(timeout_sec)
    result_box: list[tuple[bool, str, str]] = []

    def _worker() -> None:
        try:
            result_box.append(_probe_path_sync(target, writable=writable))
        except Exception:  # noqa: BLE001 - 线程内兜底，绝不让未捕获异常溜出
            result_box.append(
                (
                    False,
                    f"路径检查异常：{target}（系统未能完成路径检测）",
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
    """短超时 TCP 连通性检测（含 DNS 防卡死保护），失败时返回面向业务用户的中文排查建议。"""
    clean_host = host.strip() if isinstance(host, str) else ""
    label = name or f"{clean_host or '(空地址)'}:{port}"
    if not clean_host:
        return PreflightItem(
            name=label,
            ok=False,
            message="服务器地址不能为空",
            hint="请检查配置中的服务器地址或域名是否已正确填写。",
            elapsed_ms=0,
        )

    if isinstance(port, bool):
        return PreflightItem(
            name=label,
            ok=False,
            message=f"端口号无效：{port!r}",
            hint="端口号必须是 1 到 65535 之间的整数，请检查配置后重试。",
            elapsed_ms=0,
        )
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        return PreflightItem(
            name=label,
            ok=False,
            message=f"端口号无效：{port!r}",
            hint="端口号必须是 1 到 65535 之间的整数，请检查配置后重试。",
            elapsed_ms=0,
        )
    if not (1 <= port_int <= 65535):
        return PreflightItem(
            name=label,
            ok=False,
            message=f"端口号超出有效范围（1–65535）：{port_int}",
            hint="请确认目标服务端口号配置正确后重试。",
            elapsed_ms=0,
        )

    effective_timeout = _normalize_timeout(timeout_sec)
    result_box: list[tuple[bool, str, str]] = []

    def _probe_tcp() -> None:
        try:
            with socket.create_connection((clean_host, port_int), timeout=effective_timeout):
                pass
            result_box.append((True, f"服务连接正常（{clean_host}:{port_int}）", ""))
        except TimeoutError:
            result_box.append(
                (
                    False,
                    f"连接超时（超过 {effective_timeout:g} 秒未响应）：{clean_host}:{port_int}",
                    "请检查公司网络或 VPN 是否已连接，以及目标服务端口是否开放。",
                )
            )
        except socket.gaierror:
            result_box.append(
                (
                    False,
                    f"无法解析服务器地址：{clean_host}",
                    "请检查地址拼写、DNS 设置，或确认已接入公司内网 / VPN。",
                )
            )
        except OSError as exc:
            result_box.append(
                (
                    False,
                    f"无法连接到 {clean_host}:{port_int}（{_describe_tcp_error(exc)}）",
                    "请确认目标服务已启动、端口号正确且未被防火墙拦截。",
                )
            )
        except Exception:  # noqa: BLE001 - 线程内兜底，绝不让未捕获异常溜出
            result_box.append(
                (
                    False,
                    f"网络连接检查异常：{clean_host}:{port_int}（系统未能完成网络检测）",
                    "请检查网络配置或稍后重试。",
                )
            )

    started = time.monotonic()
    thread = threading.Thread(target=_probe_tcp, name="mskit-tcp-probe", daemon=True)
    thread.start()
    thread.join(timeout=effective_timeout)
    elapsed_ms = int((time.monotonic() - started) * 1000)

    if thread.is_alive() or not result_box:
        return PreflightItem(
            name=label,
            ok=False,
            message=f"连接超时（超过 {effective_timeout:g} 秒未响应）：{clean_host}:{port_int}",
            hint="请检查公司网络或 VPN 是否已连接，以及目标服务端口是否开放。",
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


def run_preflight(checks: Sequence[Callable[[], PreflightItem]]) -> PreflightReport:
    """顺序执行一组预检项并返回汇总报告；单项抛异常或返回非法结果也会安全兜底为失败。"""
    items: list[PreflightItem] = []
    for index, check in enumerate(checks, start=1):
        started = time.monotonic()
        fallback_name = getattr(check, "__name__", "") or f"check-{index}"
        try:
            item = check()
        except Exception as exc:  # noqa: BLE001 - 单项预检异常不得拖垮整体预检
            elapsed_ms = int((time.monotonic() - started) * 1000)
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
        if not isinstance(item, PreflightItem):
            elapsed_ms = int((time.monotonic() - started) * 1000)
            items.append(
                PreflightItem(
                    name=fallback_name,
                    ok=False,
                    message="预检项返回结果格式异常，未能完成校验。",
                    hint="请重试；若问题持续，请导出诊断包联系维护人员。",
                    elapsed_ms=elapsed_ms,
                )
            )
            continue
        items.append(item)

    return PreflightReport(ok=all(item.ok for item in items), items=items)
