"""``SerialSession``：串口会话 (CORE-01)。

依赖：``pyserial``（optional extra ``[serial]``）。

串口没有严格的"命令/退出码"概念；``run()`` 将文本按 encoding 编码写出
（构造参数 ``newline`` 默认空，不再自动加 ``\\r\\n``），``run(bytes)`` 原样写入。
默认写出即返回：``returncode`` 记为 ``0``；短窗口内读到的文本作为 ``stdout``
便利值。日志持续流入时，库分不出哪些行是某条命令的回复。调用方用
``wait(pattern)`` 等待自己认得出的内容，或在确认对端是 POSIX shell 后用
``with_completion("posix")`` 让 ``run()`` 等到设备上的结束标记。

不支持 ``push`` / ``pull`` / ``copy`` / ``_resource_*`` —— 全部抛
``UnsupportedOperationError``。
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from typing import Any, Mapping, Pattern, Sequence

from ._logs import (
    LogCursor,
    LogMatch,
    _earliest_bytes_match,
    normalize_wait_patterns,
)
from ._path import ResourceStat
from ._session import Session
from ._command import CommandResult
from .exceptions import (
    CommandTimeoutError,
    LogWaitTimeoutError,
    SessionClosedError,
    SessionConnectionError,
    SessionError,
    RedPyMakeError,
    UnsupportedOperationError,
)

_RX_CAPACITY = 1024 * 1024


def _consume_serial_text(buf: bytes, *, encoding: str) -> tuple[list[str], bytes]:
    """取出已经完整的文本行，留下尚未结束的尾巴。

    ``\\n`` 与单独的 ``\\r`` 都换行；``\\r\\n`` 只算一次。单独 ``\\r`` 切出的空片段
    （行首回车、进度条覆写）不产生空记录；``\\n`` 切出的空行保留。
    """
    lines: list[str] = []
    while True:
        newline_at = buf.find(b"\n")
        cr_at = buf.find(b"\r")
        if newline_at < 0 and cr_at < 0:
            break
        if cr_at < 0 or (newline_at >= 0 and newline_at < cr_at):
            piece, buf = buf[:newline_at], buf[newline_at + 1 :]
            lines.append(piece.decode(encoding, errors="replace").rstrip("\r"))
            continue
        piece, buf = buf[:cr_at], buf[cr_at + 1 :]
        if buf.startswith(b"\n"):
            buf = buf[1:]
            lines.append(piece.decode(encoding, errors="replace"))
        elif piece:
            lines.append(piece.decode(encoding, errors="replace"))
    return lines, buf


def _serial_echo_text(payload: bytes, encoding: str) -> str:
    """写出的命令文本，去掉末尾连续的 CR/LF，用来识别整行回显。"""
    return payload.decode(encoding, errors="replace").rstrip("\r\n")


def _flush_incomplete(buf: bytes, *, encoding: str) -> str | None:
    """空闲冲刷：无终止符的尾巴（提示符、半行进度）。行首 ``\\r`` 剥掉。"""
    if buf.startswith(b"\r"):
        buf = buf[1:]
    if not buf:
        return None
    text = buf.decode(encoding, errors="replace").rstrip("\r")
    return text or None


def _serial_text_line(argv: Sequence[str | bytes], *, shell: bool) -> str:
    if not all(isinstance(a, str) for a in argv):
        raise TypeError("serial text run() requires str arguments")
    return argv[0] if shell else " ".join(argv)  # type: ignore[return-value, arg-type]


def _remaining(deadline: float | None, *, unbounded: float | None = None) -> float | None:
    if deadline is None:
        return unbounded
    return max(deadline - time.monotonic(), 0.0)


def _probe_posix(session: Session, *, timeout: float, newline: str | None) -> bool:
    """CORE-01 串口说明「POSIX shell 探测」。"""
    root = session.root
    terminator = newline if newline is not None else root._newline  # type: ignore[attr-defined]
    if not terminator:
        raise ValueError(
            "probe_posix() needs a line terminator: pass newline='\\r' or construct "
            "the session with newline=..."
        )
    token = secrets.token_hex(4)
    probe = f"false; echo __RPM_PROBE_{token}_$?_$((6*7))__{terminator}"
    answer = re.compile(rf"__RPM_PROBE_{token}_(\d+)_(\S*?)__")
    result = session.run(
        probe.encode(root._encoding),  # type: ignore[attr-defined]
        completion=None,
    )
    try:
        match = result.wait(answer, timeout=timeout, channel="serial")
    except LogWaitTimeoutError:
        return False
    found = answer.search(match.record.message) if match.record is not None else None
    return found is not None and found.groups() == ("1", "42")

class _RxRing:
    """容量受限的原始 RX 环形缓冲，偏移单调递增。"""

    def __init__(self, capacity: int = _RX_CAPACITY) -> None:
        self._capacity = capacity
        self._buf = bytearray()
        self._dropped = 0
        self._total = 0
        self._cond = threading.Condition()
        self._closed = False

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    @property
    def closed(self) -> bool:
        return self._closed

    def append(self, data: bytes) -> None:
        if not data:
            return
        with self._cond:
            if self._closed:
                return
            self._buf.extend(data)
            self._total += len(data)
            extra = len(self._buf) - self._capacity
            if extra > 0:
                del self._buf[:extra]
                self._dropped += extra
            self._cond.notify_all()

    def cursor(self) -> int:
        with self._cond:
            return self._total

    def _window_unlocked(self, start: int) -> tuple[int, bytes]:
        actual = max(start, self._dropped)
        skip = actual - self._dropped
        return actual, bytes(self._buf[skip:])


class _StreamCursor:
    """SerialSession 内部的消费进度跟踪器（文本序号 + 字节偏移），线程安全。"""

    def __init__(self, session_id: str) -> None:
        self._session_id = session_id
        self._lock = threading.Lock()
        self._rx_offset: int = 0
        self._log_seq: int = 0

    @property
    def rx_offset(self) -> int:
        with self._lock:
            return self._rx_offset

    @property
    def log_cursor(self) -> LogCursor:
        with self._lock:
            return LogCursor(self._session_id, self._log_seq)

    def advance_rx(self, end_offset: int) -> None:
        with self._lock:
            if end_offset > self._rx_offset:
                self._rx_offset = end_offset

    def advance_log(self, next_seq: int) -> None:
        with self._lock:
            if next_seq > self._log_seq:
                self._log_seq = next_seq

    def advance_to_command(self, rx_offset: int | None, log_seq: int) -> None:
        with self._lock:
            if rx_offset is not None and rx_offset > self._rx_offset:
                self._rx_offset = rx_offset
            if log_seq > self._log_seq:
                self._log_seq = log_seq


def _require_pyserial():
    try:
        import serial  # type: ignore

        return serial
    except ImportError as exc:
        raise UnsupportedOperationError(
            "serial support requires the 'pyserial' package; "
            "install with `pip install redpymake[serial]`"
        ) from exc


class SerialSession(Session):
    """基于 pyserial 的串口会话。"""

    _is_local = False

    def __init__(
        self,
        port: str,
        *,
        baudrate: int = 115200,
        newline: str = "",
        encoding: str = "utf-8",
        python_path: str | None = None,
        connect_timeout: float = 15.0,
        _host: Any = None,
    ) -> None:
        pyserial = _require_pyserial() if _host is None else None
        self._host = _host
        label = f"serial:{port}@{baudrate}"
        super().__init__(session_kind="serial", session_label=label, default_cwd=None)
        # 第一次 wait 从会话起点读，避免漏掉 run 之前到达的开机日志。
        self._wait_origin_seq = 0
        self.path_style = "posix"
        self._rx = _RxRing()
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._reader = None
        try:
            if _host is None:
                self._port = pyserial.Serial(port=port, baudrate=baudrate, timeout=0.05)
            else:
                from ._serial_stream import _RemoteSerialPort
                self._port = _RemoteSerialPort(_host, self, port=port, baudrate=baudrate,
                    python_path=python_path, connect_timeout=connect_timeout)
        except Exception as exc:
            self._closed = True
            self._rx.close()
            self._log_buffer.close()
            raise SessionConnectionError(
                f"failed to open serial port {port}: {exc}",
                session=self,
                cause=exc,
            ) from exc
        self._newline = newline
        self._encoding = encoding
        self._echo_lock = threading.Lock()
        self._echo_expect: str | None = None
        self._cursor = _StreamCursor(self.session_id)
        self._reader = threading.Thread(
            target=self._reader_loop, name=f"serial-reader-{port}", daemon=True
        )
        self._reader.start()
        self._log_buffer.append(
            event="session_open",
            level="INFO",
            stream="system",
            message=f"serial session ready ({label})",
        )

    def _rx_cursor(self) -> int | None:
        return self._rx.cursor()

    def _arm_echo_line(self, text: str) -> None:
        with self._echo_lock:
            self._echo_expect = text or None

    def _take_echo_mark(self, text: str) -> dict[str, bool] | None:
        """第一条以命令原文结尾的整行记为回显，随后清除期待。"""
        stripped = text.rstrip()
        with self._echo_lock:
            expect = self._echo_expect
            if expect and stripped.endswith(expect):
                self._echo_expect = None
                return {"wire_echo": True}
        return None

    def _emit_serial_line(self, text: str) -> None:
        self._log_buffer.append(
            event="command_output",
            level="INFO",
            stream="serial",
            message=text,
            fields=self._take_echo_mark(text),
        )

    def _reader_loop(self) -> None:
        buf = b""
        while not self._stop.is_set():
            try:
                if self._host is not None:
                    kind, data = self._port.read_event()
                    if kind == "tick":
                        continue
                else:
                    data = self._port.read(1)
                if not data:
                    if buf:
                        lines, rest = _consume_serial_text(buf, encoding=self._encoding)
                        for text in lines:
                            self._emit_serial_line(text)
                        flushed = _flush_incomplete(rest, encoding=self._encoding)
                        if flushed:
                            self._emit_serial_line(flushed)
                        buf = b""
                    continue
                in_waiting = getattr(self._port, "in_waiting", 0)
                if in_waiting:
                    data += self._port.read(in_waiting)
                self._rx.append(data)
                buf += data
                lines, buf = _consume_serial_text(buf, encoding=self._encoding)
                for text in lines:
                    self._emit_serial_line(text)
            except Exception as exc:
                if not self._stop.is_set():
                    self._fail(exc)
                break
        if buf:
            try:
                lines, rest = _consume_serial_text(buf, encoding=self._encoding)
                for text in lines:
                    self._emit_serial_line(text)
                flushed = _flush_incomplete(rest, encoding=self._encoding)
                if flushed:
                    self._emit_serial_line(flushed)
            except Exception as exc:
                if not self._stop.is_set():
                    self._fail(exc)

    def _wait_bytes(
        self,
        patterns: Sequence[Any],
        timeout: float,
        *,
        command_result: CommandResult | None,
        start_offset: int | None,
        original_pattern: Any,
    ) -> LogMatch:
        start = start_offset if start_offset is not None else self._rx.cursor()
        deadline = time.monotonic() + max(timeout, 0.0)
        t0 = time.monotonic()
        haystack = b""
        with self._rx._cond:
            while True:
                self._check_alive()
                if start < self._rx._dropped:
                    raise SessionError("UART buffer overrun: requested bytes were overwritten", session=self)
                _actual, haystack = self._rx._window_unlocked(start)
                found = _earliest_bytes_match(patterns, haystack)
                if found is not None:
                    pat, index, matched, pos, rx = found
                    abs_end = _actual + pos + len(matched)
                    return LogMatch(
                        pattern=pat,
                        record=None,
                        text=matched,
                        elapsed=time.monotonic() - t0,
                        index=index,
                        command_result=command_result,
                        session=self,
                        re_match=rx,
                        _rx_end=abs_end,
                    )
                if self._rx._closed or self.closed:
                    raise SessionClosedError(
                        f"session '{self.session_id}' closed while waiting for pattern",
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._rx._cond.wait(timeout=remaining)

        raise LogWaitTimeoutError(
            f"timeout after {timeout}s waiting for pattern {original_pattern!r}",
            pattern=original_pattern,
            timeout=timeout,
            records=(),
            output="",
            command_result=command_result,
            data=haystack,
        )

    def wait(
        self,
        pattern: str | bytes | Pattern[str] | Pattern[bytes] | Sequence[Any],
        timeout: float = 30,
        *,
        channel: str | None = None,
        since: LogCursor | None = None,
        command_result: CommandResult | None = None,
        multiline: bool = False,
        rx_since: int | None = None,
        skip_echo: bool = True,
    ) -> LogMatch:
        self._check_alive()
        root = getattr(self, "root", self)
        cursor: _StreamCursor | None = getattr(root, "_cursor", None)
        _pats, is_bytes = normalize_wait_patterns(pattern)
        if is_bytes:
            start_off = (
                rx_since
                if rx_since is not None
                else (cursor.rx_offset if cursor is not None else None)
            )
            match = super().wait(
                pattern,
                timeout=timeout,
                channel=channel,
                since=since,
                command_result=command_result,
                multiline=multiline,
                rx_since=start_off,
                skip_echo=skip_echo,
            )
            if cursor is not None and match._rx_end is not None:
                cursor.advance_rx(match._rx_end)
            return match
        else:
            match = super().wait(
                pattern,
                timeout=timeout,
                channel=channel,
                since=since,
                command_result=command_result,
                multiline=multiline,
                rx_since=rx_since,
                skip_echo=skip_echo,
            )
            return match

    def _warn_ignored_context(
        self, cwd: str | None, env: Mapping[str, str] | None, operation_id: str
    ) -> None:
        if env or cwd:
            self._log_buffer.append(
                event="system",
                level="WARNING",
                stream="system",
                message="serial session ignores env/cwd on run()",
                operation_id=operation_id,
            )

    def _write_command(self, payload: bytes, echo_text: str, *, timeout: float | None) -> LogCursor:
        """登记回显、推进游标并写出；返回写出前的日志游标。"""
        # 写出前登记，回显在 write() 期间到达也能标上。
        self._arm_echo_line(echo_text)
        cursor_before = self._log_buffer.cursor()
        rx_before = self._rx_cursor()
        self._cursor.advance_to_command(rx_before, cursor_before.sequence)
        self._note_wait_origin(cursor_before.sequence)
        try:
            with self._write_lock:
                if self._host is not None:
                    self._port.write(payload, timeout=timeout)
                else:
                    offset = 0
                    while offset < len(payload):
                        count = self._port.write(payload[offset:])
                        if not count:
                            raise OSError("serial write made no progress")
                        offset += count
                    self._port.flush()
        except RedPyMakeError:
            self._arm_echo_line("")
            raise
        except Exception as exc:
            self._arm_echo_line("")
            raise SessionConnectionError(
                f"serial write failed: {exc}", session=self, cause=exc
            ) from exc
        return cursor_before

    def _execute_command(
        self,
        argv: Sequence[str | bytes],
        *,
        shell: bool,
        cwd: str | None,
        env: Mapping[str, str] | None,
        timeout: float | None,
        encoding: str,
        operation_id: str,
    ) -> tuple[int, str, str]:
        self._warn_ignored_context(cwd, env, operation_id)
        if len(argv) == 1 and isinstance(argv[0], bytes):
            payload = argv[0]
            echo_text = ""
        else:
            line = _serial_text_line(argv, shell=shell)
            payload = line.encode(encoding) + self._newline.encode(encoding)
            echo_text = _serial_echo_text(payload, encoding)
        cursor_before = self._write_command(payload, echo_text, timeout=timeout)

        window = min(0.5, timeout) if timeout is not None else 0.2
        time.sleep(window)
        recent = self._log_buffer.records(since=cursor_before, channel="serial")
        stdout = "\n".join(r.message for r in recent if r.event == "command_output")
        return 0, stdout, ""

    def _execute_with_completion(
        self,
        argv: Sequence[str | bytes],
        *,
        shell: bool,
        cwd: str | None,
        env: Mapping[str, str] | None,
        timeout: float | None,
        encoding: str,
        operation_id: str,
    ) -> tuple[int, str, str]:
        self._warn_ignored_context(cwd, env, operation_id)
        deadline = None if timeout is None else time.monotonic() + timeout
        line = _serial_text_line(argv, shell=shell) + self._newline
        terminator = self._newline or line[len(line.rstrip("\r\n")):]
        if not terminator:
            raise ValueError(
                "completion='posix' needs a line terminator: end the command with "
                "'\\r' or '\\n', or construct the session with newline=..."
            )
        token = secrets.token_hex(4)
        marker_command = f"echo __RPM_DONE_{token}_$?__"
        marker = re.compile(rf"__RPM_DONE_{token}_(\d+)__")
        payload = (line + marker_command + terminator).encode(encoding)
        cursor_before = self._write_command(
            payload, line.rstrip("\r\n"), timeout=_remaining(deadline)
        )
        try:
            match = self.wait(
                marker,
                timeout=_remaining(deadline, unbounded=threading.TIMEOUT_MAX),
                channel="serial",
                since=cursor_before,
                skip_echo=False,
            )
        except LogWaitTimeoutError as exc:
            raise CommandTimeoutError(
                f"serial command did not report completion within {timeout}s; "
                "it may still be running on the device",
                session=self,
                command=argv,  # type: ignore[arg-type]
                timeout=timeout,
                stdout=self._completion_stdout(cursor_before, None, marker_command),
            ) from exc
        found = marker.search(match.record.message) if match.record is not None else None
        if found is None:
            raise SessionError("completion marker matched without a readable record", session=self)
        stdout = self._completion_stdout(cursor_before, match.record.sequence, marker_command)
        return int(found.group(1)), stdout, ""

    def _completion_stdout(
        self, since: LogCursor, end_sequence: int | None, marker_command: str
    ) -> str:
        lines: list[str] = []
        for record in self._log_buffer.records(since=since, channel="serial"):
            if end_sequence is not None and record.sequence >= end_sequence:
                break
            if record.event != "command_output" or record.fields.get("wire_echo"):
                continue
            if record.message.rstrip().endswith(marker_command):
                continue
            lines.append(record.message)
        return "\n".join(lines)
    def _resource_exists(self, path: str) -> bool:
        raise UnsupportedOperationError("serial sessions do not expose filesystem")

    def _resource_is_file(self, path: str) -> bool:
        raise UnsupportedOperationError("serial sessions do not expose filesystem")

    def _resource_is_dir(self, path: str) -> bool:
        raise UnsupportedOperationError("serial sessions do not expose filesystem")

    def _resource_stat(self, path: str) -> ResourceStat:
        raise UnsupportedOperationError("serial sessions do not expose filesystem")

    def _resource_remove(self, path: str, *, missing_ok: bool = False) -> None:
        raise UnsupportedOperationError("serial sessions do not expose filesystem")

    def _resource_mkdir(self, path: str, *, parents: bool = False, exist_ok: bool = False) -> None:
        raise UnsupportedOperationError("serial sessions do not expose filesystem")

    def _close_impl(self) -> None:
        self._stop.set()
        self._rx.close()
        failure = None
        try:
            if hasattr(self._port, "cancel_read"):
                self._port.cancel_read()
        except Exception as exc:
            failure = exc
        try:
            self._port.close()
        except Exception as exc:
            raise SessionConnectionError(f"serial close failed: {exc}", session=self, cause=exc) from exc
        finally:
            if self._reader is not None and self._reader is not threading.current_thread():
                self._reader.join(timeout=2)
        if failure is not None:
            raise SessionConnectionError(f"serial cancellation failed: {failure}",
                                         session=self, cause=failure) from failure


__all__ = ["SerialSession"]
