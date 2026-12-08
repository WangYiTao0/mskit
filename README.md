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
mskit @ https://github.com/WangYiTao0/mskit/releases/download/v0.1.0/mskit-0.1.0-py3-none-any.whl
```

本地开发：

```bash
uv run pytest
uv run ruff check .
```

## 模块一览与用法

### 1. 数据与日志目录（`mskit.paths`）

优先读取 MS-Launchpad 传入的 `MSLAUNCHPAD_DATA_DIR`（空串或纯空白视作未设置）；读不到时回退到 `fallback`，未传 `fallback` 时冻结态退回 `exe` 所在目录、源码态退回当前工作目录。

```python
from pathlib import Path
from mskit import data_dir, logs_dir

app_data = data_dir(fallback=Path(__file__).resolve().parent, ensure=True)
app_logs = logs_dir(base_dir=app_data, ensure=True)
```

### 2. 跨平台单实例守卫（`mskit.single_instance`）

Windows 用命名 mutex（`Local\msui-<app_id>`），POSIX 用 `flock` 锁文件，进程退出即自动释放，无残留死锁。空 `app_id` 会立刻报 `ValueError`；加锁本身遇权限等系统故障时朝「放行」降级。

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

### 4. 一键导出脱敏诊断包（`mskit.diag`）

自动脱敏当前系统用户名、常见用户主目录路径（`C:\Users\...`、`C:/Users/...`、`/Users/...`、`/home/...`）及调用方指定的 `extra_secrets`，将环境摘要 `summary.json` 与最近 `max_days` 天的日志（受 `max_bytes` 上限保护，优先保留最新内容）打成一个 zip 包。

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
)
print(result.to_dict())
```

### 5. 未捕获异常兜底（`mskit.crash`）

接管 `sys.excepthook` 与 `threading.excepthook`（放行 `KeyboardInterrupt`），将未捕获异常自动记入 `RunLog` 并生成面向用户的中文人话提示 `CrashReport`，通过 `on_error` 通知界面或日志回调；回调自身出错也不会引发二次崩溃。

```python
from mskit import CrashReport, RunLog, install_exception_hooks, logs_dir

runlog = RunLog(log_dir=logs_dir(ensure=True))

def notify_user(report: CrashReport) -> None:
    print(report.user_message)

hooks = install_exception_hooks(runlog, on_error=notify_user, app_name="我的工具")
# 需要恢复原钩子时调用：
# hooks.uninstall()
```

## 版本发布规则

- 版本号单一真源位于 `pyproject.toml`。
- 推送 `v<版本号>` tag 后，GitHub Actions 自动校验 tag 与 `pyproject.toml` 一致、执行 `ruff` 与 `pytest`、构建纯 Python wheel 并发布到本仓 Release。
