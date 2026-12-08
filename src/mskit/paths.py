"""数据与日志目录寻址：遵循 MS-Launchpad 接入契约（§2.2）。

客户端拉起小程序时会注入环境变量 ``MSLAUNCHPAD_DATA_DIR``，指向跨版本持久目录
``apps/<id>/data``。本模块统一封装目录读取与回退：

- 优先读 ``MSLAUNCHPAD_DATA_DIR``（空串或纯空白视作未设置）；
- 未设置时退回调用方传入的 ``fallback``；
- 未传 ``fallback`` 时：冻结态（PyInstaller 等设置 ``sys.frozen``）退回可执行文件
  所在目录，源码态退回当前工作目录；
- 全程不主动抛异常；传入 ``ensure=True`` 时尽力建目录，遇权限或磁盘异常只记日志不崩。
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

__all__ = [
    "DATA_DIR_ENV",
    "data_dir",
    "logs_dir",
]

DATA_DIR_ENV = "MSLAUNCHPAD_DATA_DIR"

_log = logging.getLogger(__name__)


def _default_fallback() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    try:
        return Path.cwd()
    except OSError:
        return Path(".")


def _ensure_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _log.warning("目录创建失败，继续返回原路径（原因类型=%s）", type(exc).__name__)


def data_dir(fallback: str | Path | None = None, *, ensure: bool = False) -> Path:
    """返回小程序用户数据目录，不主动抛异常。

    优先级：
    1. 环境变量 ``MSLAUNCHPAD_DATA_DIR``（去除首尾空白后非空）；
    2. 参数 ``fallback``（若传入非空路径）；
    3. 冻结态为 ``Path(sys.executable).parent``，源码态为 ``Path.cwd()``。
    """
    given = os.environ.get(DATA_DIR_ENV, "").strip()
    if given:
        target = Path(given)
    elif fallback is not None and (not isinstance(fallback, str) or fallback.strip()):
        target = Path(fallback.strip()) if isinstance(fallback, str) else Path(fallback)
    else:
        target = _default_fallback()

    if ensure:
        _ensure_dir(target)
    return target


def logs_dir(base_dir: str | Path | None = None, *, ensure: bool = False) -> Path:
    """返回运行日志目录 ``data_dir(fallback=base_dir) / "logs"``，不主动抛异常。"""
    target = data_dir(fallback=base_dir, ensure=False) / "logs"
    if ensure:
        _ensure_dir(target)
    return target
