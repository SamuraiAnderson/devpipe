# RedPyMake

[![CI](https://github.com/SamuraiAnderson/devpipe/actions/workflows/ci.yml/badge.svg)](https://github.com/SamuraiAnderson/devpipe/actions/workflows/ci.yml)

统一的 `Session` 接口，跨 local / ssh / adb / serial / wsl 执行命令、传输文件、收集日志。
Python 3.10+，核心零依赖。

## 安装

```bash
pip install -e .            # 核心
pip install -e ".[ssh]"     # paramiko
pip install -e ".[serial]"  # pyserial
pip install -e ".[tftp]"    # 只读 TFTP 文件分发（tftpy）
pip install -e ".[web]"     # fastapi + uvicorn
pip install -e ".[dev]"     # pytest 与可选平台依赖
```

push / PR 到 `main` 时 [GitHub Actions](https://github.com/SamuraiAnderson/devpipe/actions) 会跑默认单测（不含 integration / e2e）。本地同样：

```bash
pytest                      # 默认单测
pytest --cov=redpymake      # 覆盖率门槛 80%
pytest -m integration       # 真实设备；需 RPM_TEST_* 环境变量
pytest -m e2e               # 浏览器；需 pip install -e ".[e2e]" 且 playwright install chromium
```

## 工厂

| 工厂 | 依赖 |
| --- | --- |
| `rpm.local()` | — |
| `rpm.ssh(host, *, user=None, port=22, password=None, key_filename=None)` | `[ssh]` |
| `rpm.adb(serial=None, *, adb_path=None)` | `adb` 在 PATH |
| `rpm.serial(port, *, baudrate=115200)` | `[serial]` |
| `rpm.wsl(distribution=None, *, user=None)` | Windows |

返回同一 `Session` 接口，`run` / `at` / `path` / `push` / `pull` / `wait` / `logs` 通用。

## 用法

```python
import redpymake as rpm

with rpm.ssh("192.168.1.10", user="root") as remote:
    print(remote.run("uname", "-a").stdout)
    print(remote.at("/tmp").run("pwd").stdout.strip())
```

### 经 SSH 连接设备

链式调用返回终点会话，命令、工作目录、路径和日志都属于终点：

```python
with rpm.ssh("lab-linux", user="tester").adb("DEVICE_SN") as android:
    print(android.run("getprop", "ro.product.model").stdout)
    android.push("firmware.bin", "/data/local/tmp/firmware.bin", timeout=60)

with rpm.ssh("lab-windows").wsl("Ubuntu") as linux:
    linux.at("/home/test/project").run("make", timeout=120)

with rpm.ssh("lab-linux").serial("/dev/ttyUSB0", newline="\r") as uart:
    uart.run("version").wait("OK", timeout=5)
    uart.run(b"\x00\xff")  # bytes 原样写入，不追加 newline
```

SSH 自动检测 POSIX / Windows，也可传 `platform="posix"` 或 `"windows"`。
远端需具备相应工具：ADB、Windows 的 WSL，或 Python 3.10+ 和 pyserial。
串口可用 `python_path` 指定远端解释器；本机只需 `[ssh]`，无需本机 pyserial。
Windows 后端使用 Windows PowerShell 与 .NET，需要允许执行命令和 `Add-Type`。

远端无需安装 RedPyMake。串口桥接源码从标准输入发送，关闭或客户端租约到期后释放端口；
文件传输使用远端登录用户的临时目录并在完成后清理，清理失败会报错。
UART 不分配 PTY，保留字节及顺序；读取块边界、字节间隔和电气信号不属于透传保证。
UART `run()` 写出后立即返回，不等设备执行完；`rc` 恒为 0，不代表命令成功。
要等命令结束，用 `run().wait(...)` 等它的输出，或在 POSIX shell 里用 `with_completion("posix")`（见下文「容易踩的坑」）。
不会在断线后自动重连并重发命令。

一条独占链关闭终点就会关闭 SSH。多个设备共享宿主时使用外层作用域：

```python
with rpm.ssh("lab-linux") as host:
    with host.adb("DEVICE_SN") as android, host.serial("/dev/ttyUSB0") as uart:
        android.run("echo", "ready")
```

Workspace 会按宿主和设备身份复用链式会话，退出 Workspace 时统一释放。
首版支持 SSH → ADB / serial / WSL；其他嵌套组合会明确报 `UnsupportedOperationError`。

### 命令执行

```python
res = remote.run("make", "-j8")               # 非零抛 CommandError
res = remote.run("test", "-f", "x", check=False)   # 手动判断 res.ok
remote.run("cat a | grep b", shell=True)      # shell=True 时不接受额外 argv
```

### 传输

```python
here = rpm.local()
remote.push(here.path("dist/app"), remote.path("/opt/app"))
remote.pull(remote.path("/var/log/x.log"), here.path("logs/x.log"))
```

设备只提供串口 shell 和 TFTP 客户端时，可启动独立的文件分发服务：

```python
with rpm.tftpd("dist", host="192.168.1.10") as server:
    # 192.168.1.10 是设备可访问的本机接口；在设备上执行下载命令。
    server.wait("firmware.bin", timeout=30)  # 等到最后一个 ACK
```

`[tftp]` 按需加载，核心仍无第三方依赖。服务只接受下载，退出时释放端口和线程；
传输失败通过 `TransferError` 报出。请使用专门的分发目录，TFTP 本身不提供认证。
设备侧命令、状态和 SHA-256 校验见[串口 + TFTP 示例](examples/serial_session/tftp_download.py)。

### 等日志

```python
import re

with rpm.serial("COM3", baudrate=115200) as uart:
    uart.run("reboot\r").wait("U-Boot", timeout=10).wait(
        re.compile(r"login:\s*$"), timeout=60
    )
    uart.wait(["READY", "FAILED"], timeout=5)
    uart.run(b"\x01").wait(b"\x06", timeout=1)
```

`run(...).wait(...)` 用 run 前保存的游标搜索，不会漏掉命令期间产生的匹配。`.wait().wait()` 从上一命中之后继续。`wait(["A", "B"])` 为 OR（谁先出现谁赢）。

### 过时判断

```python
build = remote.at("/workspace")
target = build.path("build/app")
sources = [build.path("src/main.c"), build.path("src/utils.c")]

if rpm.stale(target, depends_on=sources, name="build_app"):
    build.run("cmake", "--build", "build", "-j8")
```

### 脚本对象

```python
import logging

with rpm.script("nightly", dump_on_error="logs/"):
    logging.getLogger("build").info("start")
    here = rpm.local()
    remote = rpm.ssh("10.0.0.1")
    remote.run("make", "-j8")
```

作用域内的会话自动登记；异常时把业务 `logging` + 每个会话的输出打包写入 `logs/nightly-<ts>/`；原异常照抛。

### CLI 与 Web UI

命名为 `rpm_*.py` 的脚本可被发现：

```bash
redpymake discover examples/
redpymake run rpm_build.py --sink run.ndjson
redpymake report run.ndjson -o run.html
redpymake serve examples/wsl_session         # 127.0.0.1:8765
redpymake targets                            # 列出 pyproject + 本机覆盖，不建连
redpymake exec @board ls /workspace          # 选项写在目标名前面
redpymake cp dist/app.bin @board:/tmp/app.bin # 上传文件
redpymake cp @board:/var/log/app.log ./app.log # 下载文件
redpymake cp @board:/tmp/app.bin @backup:/tmp/app.bin # 目标之间复制
```

目标声明在 `[tool.redpymake.targets.<name>]`，本机地址放 `.redpymake/targets.toml`（已 gitignore）。脚本里用 `rpm.target("board")` 拿到同一个目标。

`cp SOURCE DEST` 也支持本机文件复制；目标是已有目录时保留源文件名。
默认覆盖，`-n` / `--no-clobber` 跳过已有文件，`--timeout 30` 设置底层传输超时。
`--root DIR` 指定目标配置的查找起点，本机相对路径仍基于当前目录。
一次复制一个文件，不递归复制目录；命名目标路径必须写成 `@名称:路径`，
本机以 `@` 开头的文件名写成 `./@file`，以 `-` 开头的路径放在 `--` 后。

`redpymake serve` 背后是 `rpm.workspace(...)`，同一目标在多次 run 之间复用连接。

## 示例

- [`examples/quickstart/`](examples/quickstart/README.md) — 最小 SSH 示例
- [`examples/wsl_session/`](examples/wsl_session/README.md) — 传输 / stale / wait / script / 长流水线
- [`background_probe.py`](examples/wsl_session/background_probe.py) — WSL launcher 与后台任务存活复现
- [`tftp_download.py`](examples/serial_session/tftp_download.py) — BusyBox 串口 shell 下载并校验文件

## 接口分层

| 层次 | 主要接口 | 说明 |
| --- | --- | --- |
| 一级：核心执行 | `session.at`, `session.run`, `session.path` | 会话、工作目录、命令、路径 |
| 二级 A：文件传输 | `session.push`, `session.pull`, `rpm.copy`, `rpm.tftpd` | `push` / `pull` 有方向；`tftpd` 是独立的可选服务 |
| 二级 B：日志与等待 | `session.logs`, `session.wait`, `run(...).wait` | 自动收集、订阅、tag、等待 |
| 二级 C：过时判断 | `rpm.stale(target, depends_on=...)` | 增量优化辅助 |
| 二级 D：脚本对象 | `rpm.script(...)` | 多会话日志合流、异常自动落盘 |
| 二级 E：脚本发现与实时日志 | `rpm.discover(...)`, `rpm.target(...)`、live sink | 脚本发现、命名目标、实时日志输出 |
| 二级 F：Workspace 与 Web UI | `rpm.workspace(...)`、`redpymake serve` | 连接复用、脚本队列、Web UI |
| 二级 G：会话组合与连接路由 | `rpm.ssh(...).adb(...)` / `.serial(...)` / `.wsl(...)` | 构造终点会话、管理上游依赖与生命周期 |

功能分级与连接跳数、开发优先级分别定义；当前规格未定义三级功能。

所有异常继承 `RedPyMakeError`，不会漏出 paramiko 原生异常或裸 `RuntimeError`。

## 容易踩的坑

- `run()` 默认 `check=True`：非零退出立即抛 `CommandError`；`check=False` 才返回结果让调用者判断。
- `at()` 返回**新的视图**并共享同一连接与日志，不修改原会话；只想覆盖一次用 `run(cwd=...)`。
- `session.wait(pattern)` 默认从"下一条"开始扫，匹配不到调用之前的历史；覆盖命令执行期间的输出用 `run(...).wait(pattern)`。顺序再用 `.wait()` 链；OR 用 `wait(["A", "B"])`。
- 串口 `run("reboot")` 默认**不**追加 `\r\n`；需要行结束符请写 `run("reboot\r")`。二进制用 `run(bytes)` / `wait(bytes)`。
- 串口 `run()` 默认**写出即返回**，不等设备上的命令跑完，`rc` 恒为 0。等输出用 `run(cmd).wait(pattern, timeout=...)`，`timeout` 要大于命令耗时（默认 30 秒）。设备在 POSIX shell（BusyBox、bash 等）里时，可以用 `shell = uart.with_completion("posix")`，此后 `shell.run()` 会等到命令结束并返回设备的真实 `$?`；不确定时先 `uart.probe_posix()`。`reboot`、登录输入等不会结束的写入用 `run(..., completion=None)`。示例见 [`shell_completion.py`](examples/serial_session/shell_completion.py)。
- 会话关闭后仍可读取已收集的日志，但会拒绝新的 `run` / `push` / `wait`。
- `rpm.wsl()` 只校验 `wsl.exe` 存在，发行版没装会延迟到首次 `run()` 时以 `CommandError` 报出来。
- POSIX 会话的 `run(..., shell=True, cwd=..., env=...)` 对整段脚本设置目录和环境；目录切换失败时，`;` / `||` / `&` 后的命令也不会执行。
- WSL 的 `cmd &` 返回 0 只说明 shell 成功返回，不能证明后台任务就绪或完成。`nohup` / `setsid` / 固定 `sleep` 不构成存活保证；有限任务请显式 `wait "$pid"`，详见 [WSL 坑列表与复现](examples/wsl_session/README.md#wsl-后台进程复现)。
- `run(encoding=...)` 描述命令输出的字节编码，与终端代码页不同。默认 WSL 调用请求 UTF-8 启动器诊断（WSL 0.64+）；CLI 在 GBK 流中保留中文、转义无法表示的字符，异常字段与日志保留原 Unicode。

## 完整规格

[`doc/core-lib-requirements.md`](doc/core-lib-requirements.md)

## 给 LLM / Agent

- [`AGENTS.md`](AGENTS.md) — 硬约束、五条反直觉语义、改码流程
- [`doc/api-cheatsheet.md`](doc/api-cheatsheet.md) — 常用公开符号的真实签名与字段表，一页
- [`llms.txt`](llms.txt) — 文档索引，按 [llmstxt.org](https://llmstxt.org/) 约定
