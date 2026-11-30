"""A tiny POSIX-like shell behind a tty, for serial tests.

Also prepended verbatim to the fake remote UART bridge (``chain_host``), so it
must stay a self-contained module: stdlib imports only, no ``__future__``.

Like a canonical-mode tty, input is echoed as soon as it arrives, even while a
previous command is still running; commands run one at a time on a worker.
Supported commands: ``true``, ``false``, ``(exit N)``, ``sleep S``, ``echo ...``
(expands ``$?`` and ``$((6*7))``), and ``cmd1; cmd2``. Anything else prints
``not found`` and sets ``$?`` to 127.
"""

import queue
import re
import threading
import time


class FakeShell:
    PROMPT = b"/ # "

    def __init__(self, emit, *, encoding="utf-8"):
        self._emit = emit
        self._encoding = encoding
        self._line = bytearray()
        self._rc = 0
        self._lines = queue.Queue()
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()

    def feed(self, data):
        echo = bytearray()
        for value in bytes(data):
            ch = bytes([value])
            if ch in (b"\r", b"\n"):
                echo += b"\r\n"
                self._lines.put(self._line.decode(self._encoding, errors="replace"))
                self._line = bytearray()
            else:
                echo += ch
                self._line += ch
        if echo:
            self._emit(bytes(echo))

    def close(self):
        self._lines.put(None)

    def _run(self):
        while True:
            line = self._lines.get()
            if line is None:
                return
            for command in line.split(";"):
                command = command.strip()
                if command:
                    self._exec(command)
            self._emit(self.PROMPT)

    def _say(self, text):
        self._emit(text.encode(self._encoding) + b"\r\n")

    def _exec(self, command):
        exit_match = re.fullmatch(r"\(exit (\d+)\)", command)
        if command == "true":
            self._rc = 0
        elif command == "false":
            self._rc = 1
        elif exit_match:
            self._rc = int(exit_match.group(1))
        elif command.startswith("sleep "):
            time.sleep(float(command[6:]))
            self._rc = 0
        elif command == "echo" or command.startswith("echo "):
            text = command[5:].replace("$?", str(self._rc)).replace("$((6*7))", "42")
            self._say(text)
            self._rc = 0
        else:
            self._say(f"sh: {command.split()[0]}: not found")
            self._rc = 127
