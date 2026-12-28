# Changelog

本文件记录 `mskit` 各版本的用户可见改动。

## [0.3.1] - 2026-12-28

### 新增能力

- **诊断包默认落点支持环境变量覆写（`mskit.diag`）**：新增 `DIAG_DIR_ENV`（`MSKIT_DIAG_DIR`），设置非空路径时 `default_diagnostic_zip_path()` 与 `export_diagnostic_zip()` 优先写入该目录（空串或纯空白视作未设置），便于测试、CI 或自定义目录隔离而不污染真实桌面。

### 性能优化

- **运行日志增量轮询提速（`mskit.runlog`）**：优化 `RunLog.since()` 增量拉取策略，没有新增日志时直接 O(1) 返回空列表，有新日志时从尾部逆序扫描，避免高频轮询反复遍历全量历史日志。
- **大目录与共享盘预检防卡顿（`mskit.preflight`）**：目录可读性探测改用 `os.scandir()` 替代 `os.listdir()`，只探测首项可读性而不再把大目录或网络共享盘的文件清单全部读入内存。

### 修复与加固

- **单实例防路径穿越与句柄清理（`mskit.single_instance`）**：`app_id` 新增非法字符校验，拒绝包含 `/`、`\`、空字符（`\x00`）或 `..` 的输入并立刻抛出 `ValueError`；修复 POSIX 平台锁文件句柄未及时释放导致的 `ResourceWarning`。
- **桌面目录查询容错兜底（`mskit.paths`）**：修复 Windows 下 `desktop_dir()` 在系统 DLL 加载或调用失败时未兜底导致崩溃的问题，异常时安全返回 `None`。
- **未捕获异常兜底加固（`mskit.crash`）**：同步明确放行 `KeyboardInterrupt` 与 `SystemExit`；当异常对象自身 `__str__` 报错时安全降级为 `<异常类名>`，避免兜底钩子引发二次崩溃。
- **原子写默认 LF 行尾与异常边界修正（`mskit.files`）**：`atomic_output()` 与 `atomic_write_text()` 新增 `newline` 参数并默认使用 LF（`"\n"`）保证跨平台行尾一致；仅在临时文件创建或 `os.replace` 替换阶段遇独占占用或 `PermissionError` 时转抛 `FileBusyError`，用户代码块自身抛出的 `PermissionError` 原样透传。
- **配置存储线程安全与 BOM 兼容（`mskit.config`、`mskit.runlog`、`mskit.actionlog`）**：`ConfigStore` 内置 `RLock` 保障 `load()` / `save()` / `update()` / `reset()` 并发安全，读取改用 `utf-8-sig` 兼容带 UTF-8 BOM 的配置文件；`read_log_file()` 与 `read_action_log_file()` 亦同步兼容 UTF-8 BOM。
- **环境预检防 DNS 卡死与异常输入兜底（`mskit.preflight`）**：`check_tcp_reachable()` 改为在守护线程内执行探测以防止阻塞式 DNS 解析卡死，补充空主机名、端口范围（1–65535）、非整数/小数/`inf`/`nan` 端口及非有限超时值校验；`check_path_accessible()` 安全拒绝空路径而不崩溃，`run_preflight()` 对非 `PreflightItem` 返回值安全兜底。
- **操作日志空字段与前端报错消息修复（`mskit.actionlog`）**：修复可选空字段被误写入字面量 `"None"` 的问题；修复 `record_frontend_error()` 中实际报错消息可能被 `detail` 里同名键覆盖的问题；对异常对象 `__str__` 报错做容错降级。
- **诊断包脱敏、时间线与归档写入加固（`mskit.diag`）**：修复带 UTF-8 BOM 的运行日志生成时间线时丢失首行、单行超限截断后产生空占位及日志文件名日期校验问题；强化脱敏递归对数字敏感词、`NaN`/`Infinity`、循环引用及深层嵌套的处理，`summary.json` 禁用非标准 NaN 序列化，zip 原子写补充 `fsync()`。

## [0.3.0] - 2026-12-11

### 新增能力

- **文件原子写、占用检测与一键打开（`mskit.files`）**：新增 `FileBusyError`、`atomic_output()`、`atomic_write_bytes()`、`atomic_write_text()`、`atomic_write_json()`、`is_file_locked()` 与 `open_path()`；写文件统一走同目录临时文件 `fsync` + `os.replace` 原子替换，遇 Excel 等独占占用自动转中文人话提示，无头/定时/测试环境自动静默不弹窗。
- **容错 JSON 配置存储（`mskit.config`）**：新增 `ConfigStore`，默认落盘在 `MSLAUNCHPAD_DATA_DIR/config.json`，支持与默认值递归深合并、损坏文件自动备份为 `.corrupt-<时间戳>` 并回退默认值，以及 `load()` / `save()` / `update()` / `reset()` 一键恢复默认配置。
- **防卡死环境预检（`mskit.preflight`）**：新增 `PreflightItem`、`PreflightReport`、`check_path_accessible()`（守护线程短超时防 UNC 共享盘卡死）、`check_tcp_reachable()` 与 `run_preflight()`。
- **长任务协作取消令牌（`mskit.cancel`）**：新增线程安全的 `CancelToken` 与 `TaskCancelled`，支持幂等取消、检查点中断与回调异常隔离。

## [0.2.0] - 2026-12-10

### 行为变更

- **`export_diagnostic_zip()` 默认落点变更（`mskit.diag`）**：未显式传入 `output_path` 时的默认落点由 `data_dir() / "diag"` 变更为用户桌面（桌面不可用或不可写时仍自动降级回 `data_dir() / "diag"`；显式传入 `output_path` 时行为不变）。

### 新增能力

- **真实桌面目录解析（`mskit.paths`）**：新增 `desktop_dir()`，Windows 优先调用 `SHGetKnownFolderPath(FOLDERID_Desktop)` 兼容 OneDrive 重定向桌面，macOS/Linux 返回 `~/Desktop`，目录不可用时返回 `None` 且绝不抛异常。
- **诊断包默认落桌面与高亮定位（`mskit.diag`）**：
  - 新增 `default_diagnostic_zip_path()`，默认将诊断包落到用户桌面（同秒重名自动追加 `-2`、`-3` 防覆盖），桌面不可用或不可写时自动降级到 `data_dir() / "diag"`。
  - 新增 `reveal_in_file_manager()` 与 `export_diagnostic_zip(..., reveal=True)`，导出后可在系统文件管理器中高亮选中诊断包（无头/定时/测试环境自动拦截不弹窗），`DiagnosticResult` 新增 `revealed` 字段。
- **用户操作日志底座（`mskit.actionlog`）**：新增 `ActionLog`、`cleanup_old_action_logs()` 与 `read_action_log_file()`，按天写入 `actions-YYYY-MM-DD.jsonl`，线程安全、写盘失败静默降级、落盘前自动脱敏与裁剪过长文本，并自动清理超期（默认 30 天）旧文件。
- **诊断包自动收录操作日志与可读时间线（`mskit.diag`）**：`export_diagnostic_zip()` 新增 `action_log_dir` 参数（默认复用 `log_dir`），自动脱敏打包 `actions/actions-YYYY-MM-DD.jsonl`，并在压缩包根目录生成按时间正序合并操作记录与运行日志告警/失败条目的 `timeline.txt`（最多保留最近 200 条）；`summary.json` 新增 `action_files` 字段。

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
