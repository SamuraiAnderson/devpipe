# 串口：自己认日志里的那一行

[`shell_wait.py`](shell_wait.py) 演示调用方自己写模式，再用 `run()` 写出、`wait()` 等待。

库不把「提示符之前的日志」定义成命令回复。串口上常有无关日志一直流入，哪些行有意义只有脚本知道。

## 跑之前改两行

```python
PORT = "COM3"
PROMPT = re.compile(r"...")  # 改成你在终端里真实看到、并且认得出的那一行
```

然后：

```bash
pip install -e ".[serial]"
python examples/serial_session/shell_wait.py
```

## `r"/ #"` 为什么会漏

有的 shell 提示符带当前目录：在 `/` 时是 `/ #`，`cd /home` 之后变成 `/home #`。

`r"/ #"` 要求斜杠紧挨着空格。`/home #` 里没有这个子串，所以 cwd 一变就再也等不到。示例里的正则允许路径出现在 `#` / `$` 前面。它只适合这一类提示符；U-Boot 的 `=>`、启动日志里的某一行，都要换成你自己认得出的模式。

## 等命令跑完：[`shell_completion.py`](shell_completion.py)

默认的 `uart.run()` 写出就返回，`rc` 恒为 0。像 `for i in 1 2 3 4 5 6; do sleep 10; done` 这样的命令，`run()` 返回时它还在设备上跑。

设备停在 POSIX shell（BusyBox ash/hush、bash、dash、mksh）时，用 `with_completion("posix")` 拿一个新视图。它的 `run()` 会在命令后另写一行 `echo __RPM_DONE_<id>_$?__`，等这行输出回来才返回：

```python
shell = uart.with_completion("posix")
shell.run("for i in 1 2 3 4 5 6; do sleep 10; done", timeout=90)  # 真正跑完才返回
rc = shell.run("test -f /tmp/x", check=False, timeout=10).rc       # 设备上的 $?
uart.run("reboot", completion=None)                                # 不会结束的写入
```

- 不确定是不是 POSIX shell，先 `uart.probe_posix()`。它会向设备写一行命令，只在确认停在提示符时调用。
- `reboot`、登录名和密码、`cat` 这类读标准输入的程序、U-Boot，都不会产生结束标记，用 `completion=None`，再自己 `wait()`。
- 超时抛 `CommandTimeoutError`，命令可能还在设备上跑；库不发 Ctrl-C，也不重发。
