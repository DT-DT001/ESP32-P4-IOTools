"""Serial JSON Lines framing and the nonblocking Qt transport."""

import json
from collections import deque
from dataclasses import dataclass, field
from time import monotonic_ns
from typing import Callable

from PySide6.QtCore import QIODevice, QObject, QTimer, Signal
from PySide6.QtSerialPort import QSerialPort


class Wire:
    limit = 16_383

    def __init__(self):
        self._line = bytearray()
        self._discard = False

    @classmethod
    def encode(cls, request_id, cmd, **fields):
        request = {**fields, "id": request_id, "cmd": cmd}
        line = json.dumps(request, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
        if len(line) > cls.limit:
            raise ValueError(f"请求超过 {cls.limit} 字节")
        return line + b"\n"

    def feed(self, data):
        messages = []
        segments = bytes(data).split(b"\n")
        for index, segment in enumerate(segments):
            if not self._discard:
                if len(self._line) + len(segment) <= self.limit:
                    self._line.extend(segment)
                else:
                    self._discard = True
            if index == len(segments) - 1:
                break
            if not self._discard and self._line.lstrip().startswith(b"{"):
                try:
                    parsed = json.loads(self._line)
                except (ValueError, RecursionError):
                    parsed = None
                if isinstance(parsed, dict) and type(parsed.get("id")) is int and type(parsed.get("ok")) is bool:
                    messages.append(parsed)
            self._line.clear()
            self._discard = False
        return messages


@dataclass
class Request:
    id: int
    command: str
    line: bytes
    callback: Callable[[dict], None] | None
    timeout_ms: int
    background: bool = False
    queued_ns: int = field(default_factory=monotonic_ns)
    sent_ns: int | None = None


class SerialLink(QObject):
    openedChanged = Signal(bool)
    requestFinished = Signal(str, dict)
    notice = Signal(str)
    transaction = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.port = QSerialPort(self)
        self.port.readyRead.connect(self._receive)
        self.port.errorOccurred.connect(self._port_error)
        self._wire = Wire()
        self._last_id = 0
        self._queue = deque()
        self._pending = None
        self._closing = False
        self.max_request_bytes = 8192
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(self._expire)

    def is_open(self):
        return self.port.isOpen()

    def is_idle(self):
        return self._pending is None and not self._queue

    def open(self, port_name):
        if self.is_open():
            return self.port.portName() == port_name
        self.port.setPortName(port_name)
        self.port.setBaudRate(115200)
        self.port.setDataBits(QSerialPort.DataBits.Data8)
        self.port.setParity(QSerialPort.Parity.NoParity)
        self.port.setStopBits(QSerialPort.StopBits.OneStop)
        self.port.setFlowControl(QSerialPort.FlowControl.NoFlowControl)
        self._wire = Wire()
        self.max_request_bytes = 8192
        if not self.port.open(QIODevice.OpenModeFlag.ReadWrite):
            self.notice.emit(self.port.errorString())
            return False
        self.openedChanged.emit(True)
        return True

    def close(self, reason="串口已断开"):
        if self._closing:
            return
        self._closing = True
        was_open = self.is_open()
        self._timeout.stop()
        if was_open:
            self.port.close()
        pending, self._pending = self._pending, None
        queue, self._queue = self._queue, deque()
        if pending:
            queue.appendleft(pending)
        for request in queue:
            self._finish(request, self._failure(request.id, "disconnected", reason))
        self._closing = False
        if was_open:
            self.openedChanged.emit(False)

    def command(self, cmd, callback=None, timeout_ms=3500, *, background=False, **fields):
        self._last_id = self._last_id % 2_000_000_000 + 1
        request_id = self._last_id
        if not self.is_open() or self._closing:
            self._local_error(request_id, cmd, callback, "disconnected", "串口未连接")
            return None
        if len(self._queue) >= 64:
            self._local_error(request_id, cmd, callback, "busy", "命令队列已满")
            return None
        try:
            line = Wire.encode(request_id, cmd, **fields)
            if len(line) - 1 > self.max_request_bytes:
                raise ValueError(f"设备每条请求最多接收 {self.max_request_bytes} 字节")
        except (TypeError, ValueError) as error:
            self._local_error(request_id, cmd, callback, "invalid_request", str(error))
            return None
        request = Request(request_id, cmd, line, callback, max(1, timeout_ms), background)
        if background:
            self._queue.append(request)
        else:
            position = next((i for i, queued in enumerate(self._queue) if queued.background), len(self._queue))
            self._queue.insert(position, request)
        self._send_next()
        return request_id

    @staticmethod
    def _failure(request_id, code, message):
        return {"id": request_id, "ok": False, "code": code, "error": message}

    def _local_error(self, request_id, cmd, callback, code, message):
        request = Request(request_id, cmd, b"", callback, 0)
        QTimer.singleShot(0, self, lambda: self._finish(request, self._failure(request_id, code, message)))

    def _finish(self, request, reply):
        completed = monotonic_ns()
        self.transaction.emit({
            "request": json.loads(request.line) if request.line else {"id": request.id, "cmd": request.command},
            "reply": reply,
            "background": request.background,
            "queue_ms": round(((request.sent_ns or completed) - request.queued_ns) / 1_000_000, 2),
            "response_ms": round((completed - request.sent_ns) / 1_000_000, 2) if request.sent_ns else None,
        })
        self.requestFinished.emit(request.command, reply)
        if request.callback:
            request.callback(reply)

    def _send_next(self):
        if self._pending or not self._queue or not self.is_open():
            return
        request = self._queue.popleft()
        self._pending = request
        request.sent_ns = monotonic_ns()
        accepted = self.port.write(request.line)
        if self._pending is not request:
            return
        if accepted != len(request.line):
            self.notice.emit("串口写入失败")
            self.close("串口未能完整写入命令")
            return
        self._timeout.start(request.timeout_ms)

    def _receive(self):
        for reply in self._wire.feed(self.port.readAll()):
            request = self._pending
            if request is None or reply["id"] != request.id:
                continue
            self._timeout.stop()
            self._pending = None
            self._finish(request, reply)
            self._send_next()

    def _expire(self):
        request, self._pending = self._pending, None
        if request:
            self._finish(request, self._failure(request.id, "host_timeout", "等待设备响应超时"))
        self._send_next()

    def _port_error(self, error):
        if not self._closing and error in (
            QSerialPort.SerialPortError.ResourceError,
            QSerialPort.SerialPortError.ReadError,
            QSerialPort.SerialPortError.WriteError,
            QSerialPort.SerialPortError.DeviceNotFoundError,
        ) and self.is_open():
            reason = self.port.errorString()
            self.notice.emit(reason)
            self.close(reason)
