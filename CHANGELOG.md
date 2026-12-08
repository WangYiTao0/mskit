# Changelog

本文件记录 `mskit` 各版本的用户可见改动。

## [0.1.1] - 2026-12-08

### 修复

- 清理随安装包分发的用户路径示例，避免下游工具发布时被安全扫描误拦；诊断脱敏行为保持不变。
- 新增真实 wheel 全文件用户路径扫描，覆盖安装元数据与包内源码，防止同类问题再次进入发行包。

## [0.1.0] - 2026-12-08

### 新增能力

- **数据与日志目录（`mskit.paths`）**：提供 `data_dir()` 与 `logs_dir()`，优先读取 `MSLAUNCHPAD_DATA_DIR`（空串或纯空白视作未设置），缺失时按冻结态/源码态或传入回退目录优雅降级，支持 `ensure=True` 安全建目录且不主动抛异常。
- **跨平台单实例守卫（`mskit.single_instance`）**：与 `msui.single_instance` 对齐的 Windows 命名 mutex / POSIX flock 实现，补充防空 `app_id` 校验，加锁异常一律朝放行降级，并保留 `raise_existing_window()` 尽力唤起已有窗口。
- **运行日志落盘与自动清理（`mskit.runlog`）**：完全兼容 `msui.runlog` 的 `RunLog`、`RunLogHandler`、`read_log_file` 与按天落盘格式；新增 `cleanup_old_logs()` 与 `RunLog(..., retention_days=30)`，支持初始化及跨天轮转时安全清理过期 `YYYY-MM-DD.log` 文件而不误删其他文件。
- **一键脱敏诊断包（`mskit.diag`）**：提供 `redact_text()`、`collect_env_info()`、`export_diagnostic_zip()` 与 `DiagnosticResult`，自动脱敏用户主目录路径、系统用户名及额外敏感词，按天与字节上限优先保留最新日志并输出带 `summary.json` 的 zip 诊断包。
- **未捕获异常兜底（`mskit.crash`）**：提供 `install_exception_hooks()`、`CrashHooks` 与 `CrashReport`，统一接管主线程与子线程未捕获异常（不吞 `KeyboardInterrupt`），生成中文人话提示与堆栈摘要，自动落盘到 `RunLog` 并安全通知回调，支持 `uninstall()` 恢复原始钩子。
