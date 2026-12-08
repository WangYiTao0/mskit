"""mskit —— MS-Launchpad 小程序纯后端运行底座。

纯 Python 3.11+ 标准库实现（运行时零第三方依赖，不依赖 pywebview / msui）：

- :mod:`mskit.paths` —— 数据目录（``MSLAUNCHPAD_DATA_DIR`` 优先）与日志目录；
- :mod:`mskit.single_instance` —— 跨平台单实例守卫（Windows 命名 mutex / POSIX flock）；
- :mod:`mskit.runlog` —— 运行日志缓冲、按天落盘与自动过期清理；
- :mod:`mskit.diag` —— 敏感信息脱敏、环境采集与一键导出诊断 zip 包；
- :mod:`mskit.crash` —— 主线程与子线程未捕获异常兜底。
"""
from __future__ import annotations

import importlib.metadata

from mskit import crash, diag, paths, runlog, single_instance
from mskit.crash import CrashHooks, CrashReport, install_exception_hooks
from mskit.diag import DiagnosticResult, collect_env_info, export_diagnostic_zip, redact_text
from mskit.paths import DATA_DIR_ENV, data_dir, logs_dir
from mskit.runlog import (
    LEVEL_LABELS,
    LEVELS,
    RUN_STATUSES,
    RunLog,
    RunLogHandler,
    cleanup_old_logs,
    read_log_file,
)


def get_version() -> str:
    """从安装元数据报出版本号；单一真源为 pyproject.toml 的 version。

    未安装（源码直接运行或冻结产物缺元数据）时返回 ``0.0.0+unknown``，不抛异常。
    """
    try:
        return importlib.metadata.version("mskit")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = get_version()

__all__ = [
    "DATA_DIR_ENV",
    "LEVELS",
    "LEVEL_LABELS",
    "RUN_STATUSES",
    "CrashHooks",
    "CrashReport",
    "DiagnosticResult",
    "RunLog",
    "RunLogHandler",
    "__version__",
    "cleanup_old_logs",
    "collect_env_info",
    "crash",
    "data_dir",
    "diag",
    "export_diagnostic_zip",
    "get_version",
    "install_exception_hooks",
    "logs_dir",
    "paths",
    "read_log_file",
    "redact_text",
    "runlog",
    "single_instance",
]
