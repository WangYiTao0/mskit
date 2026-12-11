"""mskit —— MS-Launchpad 小程序纯后端运行底座。

纯 Python 3.11+ 标准库实现（运行时零第三方依赖，不依赖 pywebview / msui）：

- :mod:`mskit.paths` —— 数据目录（``MSLAUNCHPAD_DATA_DIR`` 优先）、桌面目录与日志目录；
- :mod:`mskit.single_instance` —— 跨平台单实例守卫（Windows 命名 mutex / POSIX flock）；
- :mod:`mskit.runlog` —— 运行日志缓冲、按天落盘与自动过期清理；
- :mod:`mskit.actionlog` —— 用户操作日志按天 JSONL 落盘、脱敏裁剪与过期清理；
- :mod:`mskit.diag` —— 敏感信息脱敏、环境采集、默认落桌面诊断包与可读时间线；
- :mod:`mskit.crash` —— 主线程与子线程未捕获异常兜底；
- :mod:`mskit.files` —— 原子写盘、文件占用检测、中文占用异常与跨平台打开；
- :mod:`mskit.config` —— 带默认值深合并、坏文件备份与一键重置的 JSON 配置存储；
- :mod:`mskit.preflight` —— 防卡死路径探针与短超时 TCP 环境预检；
- :mod:`mskit.cancel` —— 线程安全的任务协作式取消令牌。
"""
from __future__ import annotations

import importlib.metadata

from mskit import (
    actionlog,
    cancel,
    config,
    crash,
    diag,
    files,
    paths,
    preflight,
    runlog,
    single_instance,
)
from mskit.actionlog import ActionLog, cleanup_old_action_logs, read_action_log_file
from mskit.cancel import CancelToken, TaskCancelled
from mskit.config import ConfigStore
from mskit.crash import CrashHooks, CrashReport, install_exception_hooks
from mskit.diag import (
    DIAG_DIR_ENV,
    DiagnosticResult,
    collect_env_info,
    default_diagnostic_zip_path,
    export_diagnostic_zip,
    redact_text,
    reveal_in_file_manager,
)
from mskit.files import (
    FileBusyError,
    atomic_output,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    is_file_locked,
    open_path,
)
from mskit.paths import DATA_DIR_ENV, data_dir, desktop_dir, logs_dir
from mskit.preflight import (
    PreflightItem,
    PreflightReport,
    check_path_accessible,
    check_tcp_reachable,
    run_preflight,
)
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
    "DIAG_DIR_ENV",
    "LEVELS",
    "LEVEL_LABELS",
    "RUN_STATUSES",
    "ActionLog",
    "CancelToken",
    "ConfigStore",
    "CrashHooks",
    "CrashReport",
    "DiagnosticResult",
    "FileBusyError",
    "PreflightItem",
    "PreflightReport",
    "RunLog",
    "RunLogHandler",
    "TaskCancelled",
    "__version__",
    "actionlog",
    "atomic_output",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "cancel",
    "check_path_accessible",
    "check_tcp_reachable",
    "cleanup_old_action_logs",
    "cleanup_old_logs",
    "collect_env_info",
    "config",
    "crash",
    "data_dir",
    "default_diagnostic_zip_path",
    "desktop_dir",
    "diag",
    "export_diagnostic_zip",
    "files",
    "get_version",
    "install_exception_hooks",
    "is_file_locked",
    "logs_dir",
    "open_path",
    "paths",
    "preflight",
    "read_action_log_file",
    "read_log_file",
    "redact_text",
    "reveal_in_file_manager",
    "run_preflight",
    "runlog",
    "single_instance",
]
