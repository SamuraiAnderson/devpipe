"""串口 POSIX shell 里等命令真正跑完，并拿到设备上的 $?。

默认的 uart.run() 写出就返回，rc 恒为 0，设备上的命令可能还在跑。
确认设备停在 POSIX shell（BusyBox ash/hush、bash 等）之后，用
with_completion("posix") 得到一个新视图：它的 run() 会在命令后追加一行
结束标记，等标记回来再返回，rc 是设备上的真实退出码。

改 PORT，并确认设备已经登录到 shell：

    pip install -e ".[serial]"
    python examples/serial_session/shell_completion.py
"""

import redpymake as rpm

PORT = "COM3"

with rpm.serial(PORT, baudrate=115200, newline="\r") as uart:
    # 探测会写一行命令到设备上；只在确认停在 shell 提示符时调用。
    if not uart.probe_posix(timeout=3):
        raise SystemExit("device is not at a POSIX shell; log in first")

    shell = uart.with_completion("posix")

    # 阻塞到 60 秒的循环真正结束；timeout 要覆盖命令耗时。
    shell.run("for i in 1 2 3 4 5 6; do sleep 10; done", timeout=90)

    res = shell.run("uname -a", timeout=10)
    print(res.stdout)

    rc = shell.run("test -f /etc/os-release", check=False, timeout=10).rc
    print("os-release present" if rc == 0 else f"missing (rc={rc})")

    # 不会结束的写入按次关闭结束标记，再自己等能认出的那一行。
    uart.run("reboot", completion=None).wait("login:", timeout=120)
