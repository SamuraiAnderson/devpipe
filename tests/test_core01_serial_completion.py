"""CORE-01 串口结束标记模式与 POSIX 探测（doc/core-lib-requirements.md § CORE-01 串口说明）。

规格映射：
    §CORE-01/serial/completion/default-off   → test_default_run_returns_after_write
    §CORE-01/serial/completion/blocks        → test_completion_run_waits_for_device_command
    §CORE-01/serial/completion/rc            → test_completion_returns_device_exit_code
    §CORE-01/serial/completion/check         → test_completion_check_true_raises_on_nonzero
    §CORE-01/serial/completion/stdout        → test_completion_stdout_excludes_echo_and_marker
    §CORE-01/serial/completion/view          → test_with_completion_returns_view_without_mutating
    §CORE-01/serial/completion/override      → test_run_completion_overrides_view_setting
    §CORE-01/serial/completion/at-inherits   → test_at_view_inherits_completion
    §CORE-01/serial/completion/terminator    → test_completion_marker_line_terminator
    §CORE-01/serial/completion/no-terminator → test_completion_without_terminator_writes_nothing
    §CORE-01/serial/completion/bytes         → test_completion_leaves_bytes_untouched
    §CORE-01/serial/completion/timeout       → test_completion_timeout_reports_unknown_outcome
    §CORE-01/serial/completion/wait-origin   → test_completion_advances_wait_origin_past_marker
    §CORE-01/serial/completion/invalid-mode  → test_completion_rejects_unknown_mode
    §CORE-01/serial/completion/log-field     → test_completion_recorded_in_command_start
    §CORE-01/serial/probe/posix              → test_probe_posix_true_on_posix_shell
    §CORE-01/serial/probe/no-answer          → test_probe_posix_false_when_nothing_answers
    §CORE-01/serial/probe/not-posix          → test_probe_posix_false_without_arithmetic
    §CORE-01/serial/probe/newline            → test_probe_posix_requires_line_terminator
"""

from __future__ import annotations

import re
import time

import pytest

from redpymake.exceptions import (
    CommandError,
    CommandTimeoutError,
    LogWaitTimeoutError,
)

from ._helpers.fake_shell import FakeShell
from ._helpers.serial_stub import open_stub_serial

_MARKER_LINE = rb"echo __RPM_DONE_[0-9a-f]+_\$\?__"


def _command_starts(sess):
    return [r for r in sess.logs.records() if r.event == "command_start"]


# ------------------------------------------------------------ 默认关闭


def test_default_run_returns_after_write(monkeypatch):
    """§CORE-01/serial/completion/default-off：默认 run() 写出即返回，不追加结束标记，rc 恒为 0。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        res = uart.run("sleep 1.5\r")
        assert res.rc == 0
        assert res.duration < 1.5
        assert bytes(port.written) == b"sleep 1.5\r"


# ------------------------------------------------------------ 结束标记模式


def test_completion_run_waits_for_device_command(monkeypatch):
    """§CORE-01/serial/completion/blocks：posix 模式写出命令和独立的标记行，并阻塞到设备命令结束。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        shell = uart.with_completion("posix")
        started = time.monotonic()
        res = shell.run("sleep 0.6\r", timeout=5)
        assert time.monotonic() - started >= 0.6
        assert res.rc == 0
        assert re.fullmatch(rb"sleep 0\.6\r" + _MARKER_LINE + rb"\r", bytes(port.written))


def test_completion_returns_device_exit_code(monkeypatch):
    """§CORE-01/serial/completion/rc：returncode 取设备 shell 的 $?。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        shell = uart.with_completion("posix")
        assert shell.run("true\r", timeout=5).rc == 0
        assert shell.run("sleep 0.2\r").rc == 0  # timeout=None：不设上限
        assert shell.run("(exit 3)\r", check=False, timeout=5).rc == 3
        missing = shell.run("nosuch\r", check=False, timeout=5)
        assert missing.rc == 127
        assert not missing.ok


def test_completion_check_true_raises_on_nonzero(monkeypatch):
    """§CORE-01/serial/completion/check：check=True（默认）时设备非零退出码抛 CommandError。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        with pytest.raises(CommandError) as ei:
            uart.with_completion("posix").run("false\r", timeout=5)
        assert ei.value.returncode == 1
        assert not isinstance(ei.value, CommandTimeoutError)


def test_completion_stdout_excludes_echo_and_marker(monkeypatch):
    """§CORE-01/serial/completion/stdout：stdout 去掉命令回显、标记命令回显和标记行。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        shell = uart.with_completion("posix")
        assert shell.run("echo hello\r", timeout=5).stdout == "hello"
        assert shell.run("echo one; echo two\r", timeout=5).stdout == "one\ntwo"


def test_with_completion_returns_view_without_mutating(monkeypatch):
    """§CORE-01/serial/completion/view：with_completion() 返回共享连接的新视图，原会话保持默认模式。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        shell = uart.with_completion("posix")
        assert shell.is_view
        assert shell.root is uart
        assert shell.session_id == uart.session_id

        uart.run("true\r")
        assert bytes(port.written) == b"true\r"

        port.written.clear()
        shell.with_completion(None).run("true\r")
        assert bytes(port.written) == b"true\r"


def test_run_completion_overrides_view_setting(monkeypatch):
    """§CORE-01/serial/completion/override：run(completion=...) 按次覆盖视图设置。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        assert uart.run("false\r", completion="posix", check=False, timeout=5).rc == 1
        assert re.search(_MARKER_LINE, bytes(port.written))

        port.written.clear()
        shell = uart.with_completion("posix")
        res = shell.run("reboot\r", completion=None)
        assert res.rc == 0
        assert bytes(port.written) == b"reboot\r"


def test_at_view_inherits_completion(monkeypatch):
    """§CORE-01/serial/completion/at-inherits：从结束标记视图派生的 at() 视图继承该模式。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        view = uart.with_completion("posix").at("/tmp")
        assert view.run("(exit 5)\r", check=False, timeout=5).rc == 5


def test_completion_marker_line_terminator(monkeypatch):
    """§CORE-01/serial/completion/terminator：标记行用构造 newline；为空时沿用命令末尾的行结束符。"""
    with open_stub_serial(monkeypatch, newline="\r") as (uart, port):
        port.attach_shell()
        uart.with_completion("posix").run("true", timeout=5)
        assert re.fullmatch(rb"true\r" + _MARKER_LINE + rb"\r", bytes(port.written))
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        uart.with_completion("posix").run("true\n", timeout=5)
        assert re.fullmatch(rb"true\n" + _MARKER_LINE + rb"\n", bytes(port.written))


def test_completion_without_terminator_writes_nothing(monkeypatch):
    """§CORE-01/serial/completion/no-terminator：没有任何行结束符时抛 ValueError，不写出字节。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        with pytest.raises(ValueError, match="line terminator"):
            uart.with_completion("posix").run("true")
        assert bytes(port.written) == b""


def test_completion_leaves_bytes_untouched(monkeypatch):
    """§CORE-01/serial/completion/bytes：run(bytes) 忽略视图设置；显式 completion='posix' 抛 TypeError。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        shell = uart.with_completion("posix")
        assert shell.run(b"\x01\x02").rc == 0
        assert bytes(port.written) == b"\x01\x02"
        with pytest.raises(TypeError):
            uart.run(b"\x01", completion="posix")
        assert bytes(port.written) == b"\x01\x02"


def test_completion_timeout_reports_unknown_outcome(monkeypatch):
    """§CORE-01/serial/completion/timeout：等不到标记抛 CommandTimeoutError，注明命令可能仍在运行。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        started = time.monotonic()
        with pytest.raises(CommandTimeoutError) as ei:
            uart.with_completion("posix").run("echo partial; sleep 3\r", timeout=0.6)
        assert time.monotonic() - started < 2.5
        assert ei.value.timeout == 0.6
        assert "still be running" in str(ei.value)
        assert ei.value.stdout == "partial"


def test_completion_advances_wait_origin_past_marker(monkeypatch):
    """§CORE-01/serial/completion/wait-origin：完成后独立 wait() 从标记行之后开始，不重复命中命令输出。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        res = uart.with_completion("posix").run("echo first\r", timeout=5)
        with pytest.raises(LogWaitTimeoutError):
            uart.wait("first", timeout=0.3)
        assert res.wait("first", timeout=1).text == "first"


def test_completion_rejects_unknown_mode(monkeypatch):
    """§CORE-01/serial/completion/invalid-mode：未知模式抛 ValueError，不写出字节。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        with pytest.raises(ValueError):
            uart.with_completion("bash")
        with pytest.raises(ValueError):
            uart.run("true\r", completion="bash")
        assert bytes(port.written) == b""


def test_completion_recorded_in_command_start(monkeypatch):
    """§CORE-01/serial/completion/log-field：command_start 日志 fields 记录 completion。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        uart.run("true\r")
        uart.with_completion("posix").run("true\r", timeout=5)
        starts = _command_starts(uart)
        assert [r.fields["completion"] for r in starts] == [None, "posix"]


# ------------------------------------------------------------ POSIX 探测


def test_probe_posix_true_on_posix_shell(monkeypatch):
    """§CORE-01/serial/probe/posix：POSIX shell 展开 $? 与 $((6*7))，probe_posix() 返回 True。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.attach_shell()
        assert uart.probe_posix(timeout=2, newline="\r") is True
        assert bytes(port.written).endswith(b"__\r")
    with open_stub_serial(monkeypatch, newline="\r") as (uart, port):
        port.attach_shell()
        assert uart.probe_posix(timeout=2) is True


def test_probe_posix_false_when_nothing_answers(monkeypatch):
    """§CORE-01/serial/probe/no-answer：只有回显、没有 shell 应答时超时返回 False。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.echo = True
        assert uart.probe_posix(timeout=0.5, newline="\r") is False


class _NoArithmeticShell(FakeShell):
    def _exec(self, command):
        if command.startswith("echo "):
            self._say(command[5:].replace("$?", str(self._rc)))
            self._rc = 0
            return
        super()._exec(command)


def test_probe_posix_false_without_arithmetic(monkeypatch):
    """§CORE-01/serial/probe/not-posix：同一 token 的应答取值不符合 POSIX 时立即返回 False。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        port.shell = _NoArithmeticShell(port.feed)
        started = time.monotonic()
        assert uart.probe_posix(timeout=5, newline="\r") is False
        assert time.monotonic() - started < 2


def test_probe_posix_requires_line_terminator(monkeypatch):
    """§CORE-01/serial/probe/newline：参数与构造 newline 都为空时抛 ValueError，不写出字节。"""
    with open_stub_serial(monkeypatch) as (uart, port):
        with pytest.raises(ValueError, match="line terminator"):
            uart.probe_posix()
        assert bytes(port.written) == b""
