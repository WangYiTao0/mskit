# mskit

`mskit` 是 **MS-Launchpad 小程序纯后端运行底座**，只依赖 Python 3.11+ 标准库（`dependencies = []`），严禁依赖 `pywebview` 或 `msui`。无论是图形界面小程序、无头定时任务还是 CLI 工具，都可以直接引入。

## 设计原则

- **零第三方依赖**：纯 Python 标准库，无 GUI 运行时负担，CLI 与定时无头模式可直接导入。
- **不把业务程序挡死**：目录创建失败、单实例加锁异常、旧日志清理失败、异常回调出错均降级处理，绝不因底座问题让正常业务崩溃。
- **与 `msui` 行为对齐**：`single_instance` 与 `runlog` 保持与 `msui` 一致的锁命名、日志落盘格式与公开接口，便于平滑兼容与共用。
- **对外输出说人话与脱敏**：异常提示给业务用户看中文人话，诊断包自动脱敏本机路径、用户名与敏感词。

## 安装方式

在小程序的 `requirements.txt` 中钉死版本 wheel URL（无需凭据）：

```text
mskit @ https://github.com/WangYiTao0/mskit/releases/download/v0.3.0/mskit-0.3.0-py3-none-any.whl
```

本地开发：

```bash
uv run pytest
uv run ruff check .
```

## 模块一览与用法

### 1. 数据、桌面与日志目录（`mskit.paths`）

优先读取 MS-Launchpad 传入的 `MSLAUNCHPAD_DATA_DIR`（空串或纯空白视作未设置）；读不到时回退到 `fallback`，未传 `fallback` 时冻结态退回 `exe` 所在目录、源码态退回当前工作目录。另提供 `desktop_dir()` 解析当前用户的真实桌面目录（Windows 优先走 `SHGetKnownFolderPath` 兼容 OneDrive 重定向桌面，不可用时返回 `None`）。

```python
from pathlib import Path
from mskit import data_dir, desktop_dir, logs_dir

app_data = data_dir(fallback=Path(__file__).resolve().parent, ensure=True)
app_logs = logs_dir(base_dir=app_data, ensure=True)
user_desktop = desktop_dir()
```

### 2. 跨平台单实例守卫（`mskit.single_instance`）

Windows 用命名 mutex（`Local\msui-<app_id>`），POSIX 用 `flock` 锁文件，进程退出即自动释放，无残留死锁。空或纯空白 `app_id`，以及包含路径分隔符（`/`、`\`）、空字符（`\x00`）或 `..` 的 `app_id` 会立刻报 `ValueError`（防路径穿越与非法系统锁名）；加锁本身遇权限等系统故障时朝「放行」降级。

```python
import sys
from mskit import single_instance

if not single_instance.acquire("my-tool"):
    single_instance.raise_existing_window("我的工具")
    sys.exit(4)
```

### 3. 运行日志、按天落盘与自动清理（`mskit.runlog`）

支持线程安全记录、按「一次运行」分组、按序号增量读取（`since()`）、标准 `logging` 接入（`RunLogHandler`）、按天写 `<log_dir>/YYYY-MM-DD.log`，以及初始化和跨天轮转时自动清理超过 `retention_days` 天的旧日志。

```python
import logging
from mskit import RunLog, RunLogHandler, cleanup_old_logs, logs_dir

runlog = RunLog(log_dir=logs_dir(ensure=True), retention_days=30)
logging.getLogger("my_tool").addHandler(RunLogHandler(runlog))

runlog.start_run("每日同步")
runlog.info("已读取 12 条记录")
runlog.end_run("ok", "同步完成，共 12 条")

# 也可手动清理超过 30 天的旧日志文件（仅删 YYYY-MM-DD.log）
removed = cleanup_old_logs(logs_dir(), retention_days=30)
```

### 4. 用户操作日志（`mskit.actionlog`）

按天写入 `<log_dir>/actions-YYYY-MM-DD.jsonl`（UTF-8 JSON Lines），记录 GUI 点击、桥接调用、前端报错、生命周期与 CLI 动作；线程安全、写盘失败静默降级、落盘前自动脱敏与裁剪过长文本，并自动清理超过 `retention_days`（默认 30）天的旧操作日志。

```python
from mskit import ActionLog, cleanup_old_action_logs, logs_dir

action_log = ActionLog(
    log_dir=logs_dir(ensure=True),
    retention_days=30,
    extra_secrets=["内部工号或密钥"],
)
action_log.record("export_report", source="ui", target="btn-export", status="ok", duration_ms=120)
action_log.record_frontend_error("表格渲染失败", target="DataGrid", detail={"row": 42})

recent_actions = action_log.recent(limit=20)
removed = cleanup_old_action_logs(logs_dir(), retention_days=30)
```

### 5. 一键导出脱敏诊断包（`mskit.diag`）

自动脱敏当前系统用户名、常见用户主目录路径及调用方指定的 `extra_secrets`，将环境摘要 `summary.json`、可读时间线 `timeline.txt`（合并操作日志与运行日志告警/失败条目，按时间正序最多保留最近 200 条）、最近 `max_days` 天的运行日志与操作日志（受 `max_bytes` 上限保护，优先保留最新内容）打成一个 zip 包。

- 未传 `output_path` 时优先读取环境变量 `MSKIT_DIAG_DIR`（常量 `DIAG_DIR_ENV`，空串或纯空白视作未设置，便于测试与 CI 隔离避免污染真实桌面）；未设置时默认落到用户桌面（`<app_id>-diag-YYYYMMDD-HHMMSS.zip`，同秒重名自动加 `-2`、`-3` 防覆盖），桌面不可用或不可写时自动降级到 `data_dir() / "diag"`；
- 传入 `reveal=True` 可在导出后自动打开系统文件管理器并高亮选中该诊断包（无头、定时任务或 pytest 环境自动静默不弹窗）。

```python
from mskit import export_diagnostic_zip, logs_dir

result = export_diagnostic_zip(
    app_id="my-tool",
    app_version="1.2.0",
    log_dir=logs_dir(),
    max_days=7,
    max_bytes=5 * 1024 * 1024,
    extra_info={"mode": "gui"},
    extra_secrets=["内部工号或密钥"],
    reveal=True,
)
print(result.to_dict())
```

### 6. 未捕获异常兜底（`mskit.crash`）

接管 `sys.excepthook` 与 `threading.excepthook`（放行 `KeyboardInterrupt` 与 `SystemExit`），将未捕获异常自动记入 `RunLog` 并生成面向用户的中文人话提示 `CrashReport`，通过 `on_error` 通知界面或日志回调；异常对象自身格式化或回调出错也不会引发二次崩溃。

```python
from mskit import CrashReport, RunLog, install_exception_hooks, logs_dir

runlog = RunLog(log_dir=logs_dir(ensure=True))

def notify_user(report: CrashReport) -> None:
    print(report.user_message)

hooks = install_exception_hooks(runlog, on_error=notify_user, app_name="我的工具")
# 需要恢复原钩子时调用：
# hooks.uninstall()
```

### 7. 文件原子写、占用检测与一键打开（`mskit.files`）

先写入目标同目录的唯一临时文件并执行 `flush()` + `os.fsync()`，正常完成后再 `os.replace` 原子替换目标；文本模式（`atomic_output()` / `atomic_write_text()`）默认使用 LF（`newline="\n"`）行尾以保证跨平台一致；中途出错自动清理临时文件，仅在临时文件创建或替换阶段遇到 Excel 等独占占用或 `PermissionError` 时自动转抛中文人话异常 `FileBusyError`（用户代码块自身抛出的 `PermissionError` 原样透传）。另提供 `is_file_locked()` 检测占用与 `open_path()` 跨平台打开文件或目录（无头、定时任务及 pytest 环境自动静默返回 `False`）。

```python
from pathlib import Path
from mskit import FileBusyError, atomic_output, atomic_write_json, is_file_locked, open_path

out = Path("report.csv")
if is_file_locked(out):
    print("文件正被占用，请先关闭后再导出")

try:
    with atomic_output(out, mode="w", encoding="utf-8") as fh:
        fh.write("col1,col2\n1,2\n")
except FileBusyError as exc:
    print(exc.user_message)

atomic_write_json("summary.json", {"total": 12})
open_path(out)
```

### 8. 容错 JSON 配置存储（`mskit.config`）

默认落盘在 `data_dir(fallback=app_fallback_dir, ensure=True) / filename`。内置可重入锁（`RLock`）保障 `load()` / `save()` / `update()` / `reset()` 线程安全；`load()` 使用 `utf-8-sig` 读取（兼容带 UTF-8 BOM 的配置文件）并与 `defaults` 递归深合并（缺键补默认值、不丢用户已有值）；若 JSON 损坏或顶层非字典，自动备份为 `<stem>.corrupt-<时间戳><suffix>` 并返回默认值；`save()`、`update()`、`reset()` 全部走原子写盘。

```python
from mskit import ConfigStore

store = ConfigStore(
    defaults={"theme": "light", "export": {"auto_open": True, "indent": 2}},
    filename="settings.json",
)
cfg = store.load()
cfg = store.update({"export": {"auto_open": False}})
cfg = store.reset()
```

### 9. 防卡死环境预检（`mskit.preflight`）

`check_path_accessible()` 在守护线程中探测目录/文件可读或可写性，超过 `timeout_sec` 立即返回 `ok=False` 与中文提示（防止 Windows UNC 共享盘断网时卡死）；`check_tcp_reachable()` 同样在守护线程中执行短超时 TCP 连通性探针（防止阻塞式 DNS 解析或建连卡死，并校验主机名与 1–65535 端口范围）；`run_preflight()` 顺序汇总全部检查项，单项抛异常或返回非法结果均安全兜底不崩溃。

```python
from mskit import check_path_accessible, check_tcp_reachable, run_preflight

report = run_preflight([
    lambda: check_path_accessible(r"\\fileserver\share\reports", name="共享目录", writable=True, timeout_sec=3.0),
    lambda: check_tcp_reachable("db.internal", 5432, name="内网数据库", timeout_sec=2.0),
])
print(report.to_dict())
```

### 10. 线程安全任务取消令牌（`mskit.cancel`）

为耗时批量导出、拉取、转换任务提供协作式取消能力：`cancel(reason=...)` 幂等触发取消并通知回调，`raise_if_cancelled()` 抛出携带中文 `reason` 的 `TaskCancelled`，已取消后注册的 `on_cancel(callback)` 会立即触发且回调异常不会向外扩散。

```python
from mskit import CancelToken, TaskCancelled

token = CancelToken()
token.on_cancel(lambda: print("收到取消信号，准备清理资源"))

try:
    for item in range(100):
        token.raise_if_cancelled()
        if item == 10:
            token.cancel("用户点击了取消按钮")
except TaskCancelled as exc:
    print(exc.reason)
```

## 版本发布规则

- 版本号单一真源位于 `pyproject.toml`。
- 推送 `v<版本号>` tag 后，GitHub Actions 自动校验 tag 与 `pyproject.toml` 一致、执行 `ruff` 与 `pytest`、构建纯 Python wheel 并发布到本仓 Release。
