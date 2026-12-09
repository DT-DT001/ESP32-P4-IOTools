"""Desktop instrument console for the ESP32-P4 JSONL firmware."""

import json
import re
import sys
from collections import deque
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtSerialPort import QSerialPortInfo
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget, QTabWidget,
    QVBoxLayout, QWidget,
)

if __package__:
    from .adc_workspace import AdcWorkspace
    from .gpio_workspace import GpioWorkspace
    from .pwm_workspace import PwmWorkspace
    from .theme import STYLE
    from .transport import SerialLink
else:
    from adc_workspace import AdcWorkspace
    from gpio_workspace import GpioWorkspace
    from pwm_workspace import PwmWorkspace
    from theme import STYLE
    from transport import SerialLink


CAPS_FALLBACK = {
    "pins": list(range(55)), "reserved": [], "adc_pins": list(range(16, 24)) + list(range(49, 55)),
    "ledc_channels": list(range(8)), "mcpwm_channels": list(range(12)), "i2c_ports": [0, 1],
    "spi_hosts": [2, 3], "uart_ports": [1, 2, 3, 4, 5], "i2s_ports": [0, 1, 2],
}

TITLES = {
    "overview": "资源总览", "gpio": "数字 IO", "adc": "模拟采样", "pwm": "PWM 输出",
    "i2c": "I²C 总线", "spi": "SPI 总线", "uart": "UART 串口", "i2s": "I²S 音频",
}


def label(text="", style="", wrap=False):
    widget = QLabel(text)
    widget.setObjectName(style)
    widget.setWordWrap(wrap)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def button(text, action=None, variant=""):
    widget = QPushButton(text)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.setProperty("variant", variant)
    if action:
        widget.clicked.connect(lambda checked=False: action())
    return widget


def combo(entries, default=None):
    widget = QComboBox()
    refill(widget, entries, default)
    return widget


def refill(widget, entries, default=None):
    keep = widget.currentData() if widget.count() else default
    widget.blockSignals(True)
    widget.clear()
    for caption, value in entries:
        widget.addItem(str(caption), value)
    index = widget.findData(keep)
    widget.setCurrentIndex(max(0, index if index >= 0 else widget.findData(default)))
    widget.blockSignals(False)


def number(low, high, value, suffix=""):
    widget = QSpinBox()
    widget.setRange(low, high)
    widget.setValue(value)
    widget.setSuffix(suffix)
    widget.setGroupSeparatorShown(False)
    return widget


def checkbox(text, checked=False):
    widget = QCheckBox(text)
    widget.setChecked(checked)
    return widget


def form(fields):
    layout = QFormLayout()
    layout.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    layout.setHorizontalSpacing(16)
    layout.setVerticalSpacing(8)
    for caption, widget in fields:
        caption_widget = label(caption, "field")
        caption_widget.setBuddy(widget)
        widget.setAccessibleName(caption)
        layout.addRow(caption_widget, widget)
    return layout


def row(*widgets):
    layout = QHBoxLayout()
    layout.setSpacing(8)
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    return layout


def card(title, detail=None):
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(17, 15, 17, 16)
    layout.setSpacing(11)
    layout.addWidget(label(title, "cardTitle"))
    if detail:
        layout.addWidget(label(detail, "small", True))
    return frame, layout


def show_property(widget, key, value):
    widget.setProperty(key, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def set_fields(config, fields):
    for key, widget in fields.items():
        if key not in config:
            continue
        value = config[key]
        if isinstance(widget, QComboBox):
            index = widget.findData(value)
            if index >= 0:
                widget.setCurrentIndex(index)
        elif isinstance(widget, QCheckBox):
            widget.setChecked(bool(value))
        elif isinstance(widget, QLineEdit):
            widget.setText(str(value))
        elif isinstance(widget, QSpinBox) and isinstance(value, (int, float)):
            widget.setValue(round(value))
        elif isinstance(widget, QDoubleSpinBox) and isinstance(value, (int, float)):
            widget.setValue(value)


def read_int(field, maximum):
    entry = field.text().strip()
    try:
        value = int(entry, 16 if entry.lower().startswith("0x") else 10)
    except ValueError as error:
        raise ValueError(f"请输入十进制整数或 0x 开头的十六进制值（收到 {entry!r}）") from error
    if not 0 <= value <= maximum:
        raise ValueError(f"数值应在 0 到 0x{maximum:X} 之间")
    return value


def decode_payload(text):
    parts = re.split(r"[\s,]+", text.strip())
    if len(parts) == 1 and not parts[0].lower().startswith("0x"):
        return bytes.fromhex(parts[0])
    compact = []
    for part in parts:
        token = part[2:] if part.lower().startswith("0x") else part
        if part and (not token or len(token) % 2 or re.fullmatch(r"[0-9a-fA-F]+", token) is None):
            raise ValueError("HEX 数据请使用完整字节，例如 0A FF 或 0x0A, 0xFF")
        compact.append(token)
    return bytes.fromhex("".join(compact))


class Payload(QWidget):
    def __init__(self, placeholder="AB 01 FF"):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.format = combo([("HEX", "hex"), ("UTF-8", "utf8")])
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText(placeholder)
        self.editor.setFixedHeight(64)
        self.limit = 512
        self.count = label("0 / 512 B", "small")
        layout.addLayout(row(label("发送数据", "field"), None, self.format))
        layout.addWidget(self.editor)
        layout.addLayout(row(None, self.count))
        self.editor.textChanged.connect(self.preview)
        self.format.currentIndexChanged.connect(self.preview)

    def data(self):
        content = self.editor.toPlainText()
        return decode_payload(content) if self.format.currentData() == "hex" else content.encode("utf-8")

    def set_limit(self, maximum):
        self.limit = maximum
        self.preview()

    def preview(self):
        try:
            length = len(self.data())
            self.count.setText(f"{length} / {self.limit} B" + (" · 超出范围" if length > self.limit else ""))
        except ValueError:
            self.count.setText("HEX 输入不完整")

    def hex(self, maximum=None):
        maximum = self.limit if maximum is None else maximum
        try:
            data = self.data()
        except ValueError as error:
            raise ValueError("HEX 数据请使用完整字节，例如 0A FF 或 0x0A, 0xFF") from error
        if len(data) > maximum:
            raise ValueError(f"发送数据最多 {maximum} 字节")
        return data.hex()


class CompactTabs(QTabWidget):
    def __init__(self):
        super().__init__()
        self.currentChanged.connect(self.updateGeometry)

    def _hint(self, minimum):
        current = self.currentWidget()
        if current is None:
            return super().minimumSizeHint() if minimum else super().sizeHint()
        content = current.minimumSizeHint() if minimum else current.sizeHint()
        tabbar = self.tabBar().sizeHint()
        return QSize(max(content.width(), tabbar.width()) + 4, content.height() + tabbar.height() + 4)

    def sizeHint(self):
        return self._hint(False)

    def minimumSizeHint(self):
        return self._hint(True)


class Trend(QWidget):
    def __init__(self, capacity=120):
        super().__init__()
        self.setMinimumHeight(172)
        self.values = deque(maxlen=capacity)

    def clear(self):
        self.values.clear()
        self.update()

    def add(self, value):
        self.values.append(value)
        self.update()

    def load(self, values):
        self.values.clear()
        self.values.extend(values)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        field = QRectF(45, 14, max(1, self.width() - 63), max(1, self.height() - 44))
        maximum = max(4095, *self.values) if self.values else 4095
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#F4F8FA"))
        painter.drawRoundedRect(field, 6, 6)
        for fraction in (0, 0.25, 0.5, 0.75, 1):
            y = field.bottom() - fraction * field.height()
            painter.setPen(QPen(QColor("#DDE8EB"), 1))
            painter.drawLine(QPointF(field.left(), y), QPointF(field.right(), y))
            painter.setPen(QColor("#5D7785"))
            painter.drawText(QPointF(3, y + 4), str(round(fraction * maximum)))
        painter.setPen(QColor("#5D7785"))
        painter.drawText(QPointF(field.left(), self.height() - 7), "较早")
        painter.drawText(QPointF(field.right() - 25, self.height() - 7), "最新")
        if not self.values:
            painter.drawText(field, Qt.AlignmentFlag.AlignCenter, "等待采样")
            return
        path = QPainterPath()
        for index, value in enumerate(self.values):
            span = self.values.maxlen if self.values.maxlen == 120 else max(2, len(self.values))
            x = field.left() + field.width() * (span - len(self.values) + index) / (span - 1)
            y = field.bottom() - field.height() * value / maximum
            if index == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        painter.setPen(QPen(QColor("#168B7D"), 2))
        painter.drawPath(path)
        painter.setBrush(QColor("#168B7D"))
        painter.drawEllipse(path.currentPosition(), 3, 3)


class Page(QWidget):
    def __init__(self, window, key, intro):
        super().__init__()
        self.window = window
        self.key = key
        self.setObjectName("page")
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(26, 22, 26, 22)
        self.layout.setSpacing(14)
        self.layout.addWidget(label(TITLES[key], "heading"))
        self.layout.addWidget(label(intro, "muted", True))
        self.actions = []
        self.pin_fields = []
        self.poll_timer = QTimer(self)
        self.result = None

    def pairs(self, holder=None):
        holder = self.layout if holder is None else holder
        groups = QHBoxLayout()
        groups.setSpacing(14)
        sidebar, content = QVBoxLayout(), QVBoxLayout()
        sidebar.setSpacing(14)
        content.setSpacing(14)
        groups.addLayout(sidebar, 9)
        groups.addLayout(content, 11)
        holder.addLayout(groups)
        holder.addStretch()
        return sidebar, content

    def result_card(self, holder, title="设备响应"):
        box, group = card(title)
        self.result = QPlainTextEdit()
        self.result.setReadOnly(True)
        self.result.setPlaceholderText("在此查看设备返回的数据和状态。")
        self.result.setMinimumHeight(115)
        self.result.setMaximumHeight(180)
        group.addWidget(self.result)
        holder.addWidget(box)

    def action(self, caption, function, variant=""):
        widget = button(caption, function, variant)
        self.actions.append(widget)
        return widget

    def pin(self, default=10, kind="pins", optional=False):
        widget = QComboBox()
        widget.setMinimumContentsLength(10)
        self.pin_fields.append((widget, default, kind, optional))
        self.populate_pin(widget, default, kind, optional)
        return widget

    def populate_pin(self, widget, default, kind, optional):
        options = [("未分配", -1)] if optional else []
        owners = self.window.owners
        for pin in self.window.caps[kind]:
            owner = owners.get(str(pin))
            options.append((f"GPIO {pin} · {owner}" if owner else f"GPIO {pin}", pin))
        refill(widget, options, default)

    def refresh(self):
        for widget, default, kind, optional in self.pin_fields:
            self.populate_pin(widget, default, kind, optional)
        for widget in self.actions:
            widget.setEnabled(self.window.online)
        if not self.window.online:
            self.poll_timer.stop()

    def current_owner(self):
        return None

    def load_resource(self):
        config = self.window.resource_configs.get(self.current_owner())
        if config:
            self.apply_resource(config)

    def apply_resource(self, config):
        pass

    def call(self, command, fields=None, callback=None, *, quiet=False, mutation=False, timeout_ms=3500):
        if callable(fields):
            try:
                fields = fields()
            except (ValueError, TypeError) as error:
                self.window.status(str(error), error=True)
                if self.result:
                    self.result.setPlainText(str(error))
                return None

        def result(reply):
            if not quiet or not reply.get("ok"):
                self.show_reply(reply)
            if reply.get("ok") and callback:
                callback(reply)
            if mutation and reply.get("code") not in {"disconnected", "busy", "invalid_request"}:
                self.window.read_state()

        return self.window.send(command, result, timeout_ms=timeout_ms, quiet=quiet, background=quiet, **(fields or {}))

    def show_reply(self, reply):
        if not self.result:
            return
        if not reply.get("ok"):
            self.result.setPlainText(f"{reply.get('error', '命令失败')}\n{reply.get('code', '')}")
            return
        fields = {key: value for key, value in reply.items() if key not in {"id", "ok"}}
        if isinstance(fields.get("raw"), list):
            samples = fields.pop("raw")
            message = f"捕获 {len(samples)} 个样本"
            if samples:
                message += f"\n最小码 {min(samples)}  ·  最大码 {max(samples)}"
            if fields:
                message += "\n" + json.dumps(fields, ensure_ascii=False, indent=2)
        elif "data" in fields:
            data = bytes.fromhex(fields.pop("data"))
            message = f"接收 {len(data)} 字节"
            if data:
                message += f"\nHEX  {data.hex(' ').upper()}"
                try:
                    decoded = data.decode("utf-8")
                    if all(char.isprintable() or char in "\r\n\t" for char in decoded):
                        message += f"\n文本  {decoded}"
                except UnicodeError:
                    pass
            if fields:
                message += "\n" + json.dumps(fields, ensure_ascii=False, indent=2)
        elif "addresses" in fields:
            addresses = fields.pop("addresses")
            message = f"发现 {len(addresses)} 个响应地址\n" + "  ".join(f"0x{address:02X}" for address in addresses)
        else:
            message = json.dumps(fields, ensure_ascii=False, indent=2) if fields else "设备已确认。"
        self.result.setPlainText(message)

    def release(self, owner):
        return self.call("release", {"owner": owner}, mutation=True)

    def preflight(self, owner, pins):
        self.call("preflight", lambda: {"owner": owner, "pins": [pin for pin in pins() if pin is not None and pin >= 0],
                                        "allow_owned": True})

    def hideEvent(self, event):
        self.poll_timer.stop()
        super().hideEvent(event)


class ChannelPage(Page):
    def __init__(self, window, key, intro, detail_title):
        super().__init__(window, key, intro)
        self.workspace = None
        self.views = CompactTabs()
        self.detail_view = QWidget()
        self.detail_layout = QVBoxLayout(self.detail_view)
        self.detail_layout.setContentsMargins(0, 0, 0, 0)
        self.views.addTab(self.detail_view, detail_title)
        self.views.currentChanged.connect(self.sync_view)
        self.layout.addWidget(self.views, 1)

    def pairs(self, holder=None):
        return super().pairs(self.detail_layout if holder is None else holder)

    def set_workspace(self, workspace, title):
        self.workspace = workspace
        self.views.insertTab(0, workspace, title)
        self.show_workspace()

    def show_workspace(self):
        if self.workspace is not None:
            self.views.setCurrentWidget(self.workspace)

    def show_detail(self):
        self.views.setCurrentWidget(self.detail_view)

    def sync_view(self):
        if self.views.currentWidget() is not self.detail_view:
            poll = getattr(self, "poll", None)
            if poll is not None:
                poll.setChecked(False)

    def refresh(self):
        super().refresh()
        if self.workspace is not None:
            self.workspace.refresh()


class Overview(Page):
    def __init__(self, window):
        super().__init__(window, "overview", "查看 GPIO 能力、保护引脚和当前资源占用。点击可用引脚进入对应控制页。")
        top = QHBoxLayout()
        top.setSpacing(14)
        self.metrics = []
        for name in ("可用 GPIO", "已分配引脚", "保护引脚"):
            box, layout = card(name)
            value = label("—", "metric")
            layout.addWidget(value)
            self.metrics.append(value)
            top.addWidget(box)
        self.layout.addLayout(top)
        pin_box, layout = card("GPIO 分配图")
        legend = label("浅色  空闲       绿色  已分配       灰色  受保护       · ADC  支持模拟输入", "small", True)
        layout.addWidget(legend)
        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(6)
        self.pin_buttons = {}
        for pin in range(55):
            tile = button(f"{pin:02}", lambda checked=False, pin=pin: self.open_pin(pin), "pin")
            tile.setMinimumWidth(40)
            grid.addWidget(tile, pin // 11, pin % 11)
            self.pin_buttons[pin] = tile
        layout.addLayout(grid)
        self.layout.addWidget(pin_box)
        box, owners = card("外设所有者", "以外设为单位释放；释放后相关引脚可用于其他功能。")
        self.owner = QComboBox()
        self.owner.setMinimumWidth(160)
        self.release_button = self.action("释放所选资源", lambda: self.release(self.owner.currentData()))
        owners.addLayout(row(self.owner, self.release_button, None, self.action("刷新", self.window.read_state),
                             self.action("释放全部", self.reset, "danger")))
        self.layout.addWidget(box)
        diagnostics, info = card("设备诊断")
        self.device_summary = label("设备连接后显示固件版本和运行时间。", "small", True)
        self.diagnostics = label("", "muted", True)
        info.addWidget(self.device_summary)
        info.addWidget(self.diagnostics)
        info.addLayout(row(self.action("读取诊断", self.read_info), None))
        self.layout.addWidget(diagnostics)
        self.layout.addStretch()

    def reset(self):
        self.call("reset", mutation=True)

    def open_pin(self, pin):
        if not self.window.online or pin not in self.window.caps["pins"]:
            return
        owner = self.window.owners.get(str(pin), "gpio")
        prefix = owner.split(":", 1)[0]
        target = {"ledc": "pwm", "mcpwm": "pwm"}.get(prefix, prefix)
        if target not in self.window.pages:
            target = "gpio"
        self.window.navigate(target)
        page = self.window.pages[target]
        if target == "gpio":
            page.open_pin_detail(pin)
            return
        elif target == "pwm":
            page.open_channel_detail(owner)
            return
        elif target == "adc":
            page.open_pin_detail(pin)
            return
        page.select_owner(owner)
        page.load_resource()

    def read_info(self):
        def received(reply):
            self.window.device = {**self.window.device, **reply}
            self.window.update_identity()

        self.call("info", callback=received)

    def update_device(self):
        device = self.window.device
        if not device:
            self.device_summary.setText("设备连接后显示固件版本和运行时间。")
            self.diagnostics.clear()
            return
        elapsed = max(0, device.get("uptime_ms", 0) // 1000)
        elapsed_text = f"{elapsed // 3600} 小时 {(elapsed % 3600) // 60} 分钟 {elapsed % 60} 秒"
        facts = [f"运行 {elapsed_text}"]
        if "build" in device:
            facts.append(f"构建 {device['build']}")
        if "board_profile" in device:
            facts.append(f"板型 {device['board_profile']}")
        self.device_summary.setText("  ·  ".join(facts))
        counters = device.get("serial", {})
        if "free_heap" in device:
            details = f"可用内存 {device['free_heap']:,} B  ·  最低 {device.get('minimum_free_heap', 0):,} B"
            details += (f"\n串口接收 {counters.get('received', 0)}  ·  已接受 {counters.get('accepted', 0)}  ·  "
                        f"已拒绝 {counters.get('rejected', 0)}  ·  帧错误 {counters.get('framing_errors', 0)}")
            self.diagnostics.setText(details)

    def refresh(self):
        super().refresh()
        self.update_device()
        online, owners, caps = self.window.online, self.window.owners, self.window.caps
        values = (len(caps["pins"]), len(owners), len(caps["reserved"]))
        for widget, value in zip(self.metrics, values):
            widget.setText(str(value) if online else "—")
        for pin, widget in self.pin_buttons.items():
            owner = owners.get(str(pin))
            adc = online and pin in caps["adc_pins"]
            reserved = online and pin not in caps["pins"]
            show_property(widget, "pinState", "reserved" if reserved else "used" if owner else "free")
            widget.setText(f"{pin:02} · ADC" if adc else f"{pin:02}")
            reason = self.window.reserved_reasons.get(str(pin))
            status = reason or ("受保护" if reserved else owner or ("空闲" if online else "等待连接"))
            widget.setToolTip(f"GPIO {pin} · {status}")
            widget.setEnabled(online and not reserved)
        owner_map = {}
        for pin, owner in owners.items():
            owner_map.setdefault(owner, []).append(pin)
        refill(self.owner, [(f"{owner}（GPIO {', '.join(pins)}）", owner) for owner, pins in sorted(owner_map.items())])
        self.release_button.setEnabled(online and bool(owner_map))


class Digital(ChannelPage):
    def __init__(self, window):
        super().__init__(window, "gpio", "查看全板 GPIO，选中多路后可一起配置、读取或更新输出。", "单路详情")
        left, right = self.pairs()
        box, panel = card("引脚配置")
        self.gpio = self.pin(10)
        self.mode = combo([("数字输入", "in"), ("推挽输出", "out"), ("开漏输出", "od")])
        self.pull = combo([("无", "none"), ("上拉", "up"), ("下拉", "down")])
        self.level = combo([("低电平 (0)", 0), ("高电平 (1)", 1)])
        self.drive = combo([("0 · 最弱", 0), ("1", 1), ("2 · 默认", 2), ("3 · 最强", 3)], 2)
        panel.addLayout(form([("GPIO", self.gpio), ("模式", self.mode), ("内部上下拉", self.pull),
                              ("输出初始电平", self.level), ("驱动等级", self.drive)]))
        panel.addLayout(row(self.action("应用配置", self.configure, "primary"), self.action("释放 GPIO", self.free)))
        panel.addLayout(row(self.action("载入已保存配置", self.load_resource), None))
        left.addWidget(box)
        left.addStretch()
        self.ops = CompactTabs()
        box, panel = card("电平", "配置完成后可读回电平。输入连续读取使用同一个 GPIO。")
        self.metric = label("—", "metric")
        panel.addWidget(self.metric)
        panel.addLayout(row(self.action("读一次", self.read), None, self.action("置低", lambda: self.write(0)),
                            self.action("置高", lambda: self.write(1), "primary")))
        self.period = number(100, 10000, 500, " ms")
        self.poll = checkbox("连续读取")
        self.poll.toggled.connect(self.toggle_poll)
        self.period.valueChanged.connect(self.poll_timer.setInterval)
        self.poll_timer.timeout.connect(lambda: self.read(quiet=True))
        panel.addLayout(row(self.poll, None, self.period))
        self.ops.addTab(box, "电平")

        box, panel = card("脉冲计数", "使用硬件计数器测量边沿。先配置 GPIO，再启动计数。")
        self.edge = combo([("上升沿", "rising"), ("下降沿", "falling"), ("双边沿", "both"), ("停用", "none")])
        self.glitch = number(0, 12750, 0, " ns")
        panel.addLayout(form([("计数边沿", self.edge), ("毛刺过滤", self.glitch)]))
        panel.addLayout(row(self.action("应用计数配置", self.configure_counter, "primary"),
                            self.action("读取计数", self.read_counter), self.action("读后清零", lambda: self.read_counter(True))))
        self.counter_tab = self.ops.addTab(box, "边沿计数")

        right.addWidget(self.ops)
        self.result_card(right)
        right.addStretch()
        self.pending = False
        self.mode.currentIndexChanged.connect(self.sync_fields)
        self.gpio.currentIndexChanged.connect(self.gpio_changed)
        self.sync_fields()
        workspace = GpioWorkspace(self)
        workspace.open_detail.connect(self.open_pin_detail)
        self.set_workspace(workspace, "多路 IO")

    def open_pin_detail(self, pin):
        index = self.gpio.findData(pin)
        if index >= 0:
            self.gpio.setCurrentIndex(index)
            self.load_resource()
            self.show_detail()

    def select_owner(self, owner):
        self.load_resource()

    def current_owner(self):
        return f"gpio:{self.gpio.currentData()}"

    def apply_resource(self, config):
        settings = dict(mode="in", pull="none", level=0, drive=2) | config
        set_fields(settings, dict(mode=self.mode, pull=self.pull, level=self.level, drive=self.drive))
        set_fields(config.get("counter", {}), dict(edge=self.edge, filter_ns=self.glitch))

    def gpio_changed(self):
        self.metric.setText("—")
        self.load_resource()

    def hideEvent(self, event):
        self.poll.setChecked(False)
        super().hideEvent(event)

    def refresh(self):
        super().refresh()
        self.ops.setTabEnabled(self.counter_tab, bool(self.window.limits.get("gpio_edge_counter")))
        self.mode.model().item(self.mode.findData("od")).setEnabled(bool(self.window.limits.get("gpio_drive")))
        self.glitch.setMaximum(self.window.limits.get("gpio_counter_filter_max_ns", 12750))
        self.poll.setEnabled(self.window.online)
        if not self.window.online:
            self.poll.setChecked(False)

    def sync_fields(self):
        output = self.mode.currentData() in ("out", "od")
        self.level.setEnabled(output)
        self.drive.setEnabled(output)
        if self.mode.currentData() == "od":
            self.level.setItemText(1, "释放总线 (1)")
        else:
            self.level.setItemText(1, "高电平 (1)")

    def configure(self):
        pin = self.gpio.currentData()
        mode = self.mode.currentData()
        fields = dict(pin=pin, mode=mode, pull=self.pull.currentData(), level=self.level.currentData())
        if mode != "in":
            fields["drive"] = self.drive.currentData()
        self.call("gpio.config", fields, lambda reply: self.show_level(reply["level"]) if pin == self.gpio.currentData() else None,
                  mutation=True)

    def free(self):
        self.release(f"gpio:{self.gpio.currentData()}")

    def write(self, level):
        pin = self.gpio.currentData()
        self.call("gpio.write", dict(pin=pin, level=level),
                  lambda reply: self.show_level(reply["level"]) if pin == self.gpio.currentData() else None,
                  mutation=True)

    def show_level(self, level):
        self.metric.setText(f"{level}  {'HIGH' if level else 'LOW'}")

    def read(self, *, quiet=False):
        if not self.pending and (not quiet or self.window.link.is_idle()):
            self.pending = True
            pin = self.gpio.currentData()

            def result(reply):
                self.pending = False
                if reply.get("ok") and pin == self.gpio.currentData():
                    self.show_level(reply["level"])
                elif not reply.get("ok"):
                    self.poll.setChecked(False)
                if not quiet or not reply.get("ok"):
                    self.show_reply(reply)

            self.window.send("gpio.read", result, quiet=quiet, background=quiet, pin=pin)

    def toggle_poll(self, enabled):
        if enabled:
            self.poll_timer.start(self.period.value())
            self.read(quiet=True)
        else:
            self.poll_timer.stop()

    def configure_counter(self):
        self.call("gpio.counter_config", dict(pin=self.gpio.currentData(), edge=self.edge.currentData(),
                  filter_ns=self.glitch.value()), mutation=True)

    def read_counter(self, clear=False):
        self.call("gpio.counter", dict(pin=self.gpio.currentData(), clear=clear))


class Analog(ChannelPage):
    def __init__(self, window):
        super().__init__(window, "adc", "查看全部 ADC 引脚，勾选多路并循环采样，逐路显示原始码和校准电压。", "单路与波形")
        left, right = self.pairs()
        box, layout = card("采样设置", "ADC 可选引脚由当前固件上报。采样期间该引脚须空闲。")
        self.adc = self.pin(16, "adc_pins")
        self.atten = combo([(f"{item} dB", item) for item in (0, 2, 6, 12)], 12)
        self.period = number(100, 10000, 250, " ms")
        self.samples = number(1, 64, 1)
        self.poll = checkbox("连续采样")
        self.poll.toggled.connect(self.toggle)
        self.period.valueChanged.connect(self.poll_timer.setInterval)
        self.poll_timer.timeout.connect(lambda: self.read(quiet=True))
        layout.addLayout(form([("ADC 引脚", self.adc), ("衰减档位", self.atten), ("采样间隔", self.period),
                               ("单次平均样本", self.samples)]))
        layout.addLayout(row(self.action("采样一次", self.read, "primary"), None, self.poll))
        left.addWidget(box)
        left.addStretch()
        self.ops = CompactTabs()
        box, layout = card("采样曲线", "纵轴为 ADC 原始码，保留最近 120 个读数。")
        self.metric = label("—", "metric")
        self.statistics = label("", "small", True)
        self.plot = Trend()
        layout.addLayout(row(self.metric, None, button("清空曲线", self.clear)))
        layout.addWidget(self.statistics)
        layout.addWidget(self.plot)
        self.ops.addTab(box, "即时采样")
        box, layout = card("波形捕获", "由 ADC 数字控制器按固定采样率捕获波形，可导出采样序列。")
        self.capture_hz = number(611, 83333, 10000, " Hz")
        self.capture_count = number(1, 512, 256)
        self.capture_timeout = number(1, 1000, 400, " ms")
        self.capture_plot = Trend(512)
        self.capture_data = None
        self.capture_label = label("—", "small")
        self.export_wave = button("导出 CSV", self.export_capture)
        self.export_wave.setEnabled(False)
        layout.addLayout(form([("采样频率", self.capture_hz), ("捕获样本数", self.capture_count),
                               ("捕获超时", self.capture_timeout)]))
        layout.addLayout(row(self.action("开始捕获", self.capture, "primary"), self.export_wave, None))
        layout.addWidget(self.capture_label)
        layout.addWidget(self.capture_plot)
        self.capture_tab = self.ops.addTab(box, "DMA 波形")
        right.addWidget(self.ops)
        self.result_card(right)
        right.addStretch()
        self.pending = False
        self.adc.currentIndexChanged.connect(self.clear)
        self.atten.currentIndexChanged.connect(self.clear)
        self.samples.valueChanged.connect(self.clear)
        self.ops.currentChanged.connect(lambda index: self.poll.setChecked(False) if index else None)
        self.set_workspace(AdcWorkspace(window, self.open_pin_detail), "多路采样")

    def open_pin_detail(self, pin):
        index = self.adc.findData(pin)
        if index >= 0:
            self.adc.setCurrentIndex(index)
            self.show_detail()

    def refresh(self):
        super().refresh()
        self.ops.setTabEnabled(self.capture_tab, bool(self.window.limits.get("adc_capture")))
        self.capture_hz.setRange(self.window.limits.get("adc_capture_min_hz", 611),
                                 self.window.limits.get("adc_capture_max_hz", 83333))
        self.capture_count.setMaximum(self.window.limits.get("adc_capture_max_samples", 512))
        self.poll.setEnabled(self.window.online)
        if not self.window.online:
            self.poll.setChecked(False)

    def clear(self):
        self.plot.clear()
        self.metric.setText("—")
        self.statistics.clear()

    def hideEvent(self, event):
        self.poll.setChecked(False)
        super().hideEvent(event)

    def toggle(self, enabled):
        if enabled:
            self.poll_timer.start(self.period.value())
            self.read(quiet=True)
        else:
            self.poll_timer.stop()

    def read(self, *, quiet=False):
        if self.pending or (quiet and not self.window.link.is_idle()):
            return
        self.pending = True
        pin, attenuation = self.adc.currentData(), self.atten.currentData()

        def result(reply):
            self.pending = False
            if not reply.get("ok"):
                self.poll.setChecked(False)
            elif (pin, attenuation) == (self.adc.currentData(), self.atten.currentData()):
                voltage = f"  ·  {reply['mv']} mV" if reply.get("mv") is not None else ""
                self.metric.setText(f"{reply['raw']}{voltage}")
                self.plot.add(reply["raw"])
                if "min" in reply and "max" in reply:
                    self.statistics.setText(f"最小 {reply['min']}  ·  最大 {reply['max']}  ·  标准差 {reply.get('stddev', 0):.2f}")
            if not quiet or not reply.get("ok"):
                self.show_reply(reply)

        self.window.send("adc.read", result, quiet=quiet, background=quiet, pin=pin, atten=attenuation,
                         samples=self.samples.value())

    def capture(self):
        pin, atten = self.adc.currentData(), self.atten.currentData()

        def received(reply):
            self.capture_data = reply
            self.capture_plot.load(reply["raw"])
            self.capture_label.setText(f"GPIO {pin} · {atten} dB · {reply['count']} 点 · {reply['hz']:,} Hz")
            self.export_wave.setEnabled(bool(reply["raw"]))

        self.call("adc.capture", dict(pin=pin, atten=atten, hz=self.capture_hz.value(),
                  samples=self.capture_count.value(), timeout=self.capture_timeout.value()), received)

    def export_capture(self):
        if not self.capture_data:
            return
        destination, _ = QFileDialog.getSaveFileName(self, "导出 ADC 波形", "adc-waveform.csv", "CSV (*.csv)")
        if destination:
            frequency = self.capture_data["hz"]
            try:
                with Path(destination).open("w", encoding="utf-8", newline="\n") as stream:
                    stream.write("sample,time_us,raw\n")
                    for index, raw in enumerate(self.capture_data["raw"]):
                        stream.write(f"{index},{index * 1_000_000 / frequency:.3f},{raw}\n")
            except OSError as error:
                self.window.status(f"导出失败：{error}", error=True)
                return
            self.window.status(f"已导出 {self.capture_data['count']} 个样本。")


class Pwm(ChannelPage):
    def __init__(self, window):
        super().__init__(window, "pwm", "查看全部 LEDC 和 MCPWM 通道，在一个表里调整多路输出。", "单路详情")
        left, right = self.pairs()
        box, layout = card("输出配置")
        self.engine = combo([("LEDC", "ledc"), ("MCPWM", "mcpwm")])
        self.channel = QComboBox()
        self.pin_output = self.pin(10)
        self.frequency = number(1, 40000000, 1000, " Hz")
        self.resolution = number(1, 20, 12, " bit")
        self.duty = QDoubleSpinBox()
        self.duty.setRange(0, 100)
        self.duty.setDecimals(2)
        self.duty.setSuffix(" %")
        self.duty.setValue(50)
        self.duty.setSingleStep(1.0)
        self.duty_mode = combo([("百分比", "percent"), ("定时器计数", "ticks")])
        self.duty_ticks = number(0, 1 << 20, 1, " tick")
        self.pwm_result = label("", "small", True)
        layout.addLayout(form([("PWM 控制器", self.engine), ("通道", self.channel),
                               ("输出 GPIO", self.pin_output), ("频率", self.frequency),
                               ("LEDC 分辨率", self.resolution), ("占空比单位", self.duty_mode),
                               ("百分比", self.duty), ("计数值", self.duty_ticks)]))
        layout.addWidget(self.pwm_result)
        layout.addLayout(row(self.action("应用配置", self.configure, "primary"), self.action("释放通道", self.free)))
        layout.addLayout(row(self.action("载入已保存配置", self.load_resource), None))
        left.addWidget(box)
        left.addStretch()
        box, layout = card("调整占空比", "先应用输出配置。更新后会保持现有频率和引脚。")
        layout.addLayout(row(self.action("写入占空比", self.write_duty, "primary"), None,
                             self.action("0%", lambda: self.write_duty(0)), self.action("100%", lambda: self.write_duty(100))))
        right.addWidget(box)
        box, layout = card("波形测量", "低频捕获频率与占空比，高频通过硬件计数测量频率。测量上限取决于引脚边沿和计数器带宽。")
        self.measured = label("—", "metric")
        self.measure_timeout = number(1, 1000, 750, " ms")
        layout.addWidget(self.measured)
        layout.addLayout(row(self.action("测量当前通道", self.measure), None, self.measure_timeout))
        right.addWidget(box)
        self.result_card(right)
        right.addStretch()
        self.engine.currentIndexChanged.connect(self.fill_channels)
        self.channel.currentIndexChanged.connect(self.channel_changed)
        self.duty_mode.currentIndexChanged.connect(self.duty_units)
        self.duty_units()
        self.fill_channels()
        self.set_workspace(PwmWorkspace(window, self.open_channel_detail), "多路 PWM")

    def open_channel_detail(self, owner):
        self.select_owner(owner)
        self.load_resource()
        self.show_detail()

    def fill_channels(self):
        engine = self.engine.currentData()
        self.resolution.setEnabled(engine == "ledc")
        self.frequency.setMinimum(1 if engine == "ledc" else 3)
        self.frequency.setMaximum(self.window.limits.get(f"{engine}_max_hz", 5000000))
        refill(self.channel, [(f"{engine.upper()} {value}", value) for value in self.window.caps[f"{engine}_channels"]])
        self.channel_changed()

    def duty_units(self):
        ticks = self.duty_mode.currentData() == "ticks"
        self.duty_ticks.setEnabled(ticks)
        self.duty.setEnabled(not ticks)

    def channel_changed(self):
        self.measured.setText("—")
        self.pwm_result.clear()
        self.load_resource()

    def refresh(self):
        super().refresh()
        self.frequency.setMaximum(self.window.limits.get(f"{self.engine.currentData()}_max_hz", 5000000))
        self.resolution.setMaximum(self.window.limits.get("ledc_max_bits", 20))
        self.duty_mode.model().item(self.duty_mode.findData("ticks")).setEnabled(bool(self.window.limits.get("pwm_raw_ticks")))
        if self.channel.count() != len(self.window.caps[f"{self.engine.currentData()}_channels"]):
            self.fill_channels()

    def select_owner(self, owner):
        engine, separator, number_text = owner.partition(":")
        if engine in {"ledc", "mcpwm"} and separator and number_text.isdecimal():
            self.engine.setCurrentIndex(self.engine.findData(engine))
            self.channel.setCurrentIndex(self.channel.findData(int(number_text)))

    def current_owner(self):
        return f"{self.engine.currentData()}:{self.channel.currentData()}"

    def apply_resource(self, config):
        set_fields(config, dict(pin=self.pin_output, hz=self.frequency, bits=self.resolution))
        if "duty_ticks" in config and self.window.limits.get("pwm_raw_ticks"):
            set_fields({"mode": "ticks", **config}, dict(mode=self.duty_mode, duty_ticks=self.duty_ticks))
        elif "duty" in config:
            set_fields(dict(mode="percent", duty=config["duty"] / 100), dict(mode=self.duty_mode, duty=self.duty))
        self.show_pwm(config)

    def fields(self):
        duty = (dict(duty_ticks=self.duty_ticks.value()) if self.duty_mode.currentData() == "ticks"
                else dict(duty=round(self.duty.value() * 100)))
        return dict(engine=self.engine.currentData(), channel=self.channel.currentData(), **duty)

    def configure(self):
        def fields():
            frequency, bits = self.frequency.value(), self.resolution.value()
            if self.engine.currentData() == "ledc" and frequency * (1 << bits) > 80000000:
                raise ValueError("LEDC 频率和分辨率组合超过 80 MHz 时钟范围，请减少位数。")
            return dict(**self.fields(), pin=self.pin_output.currentData(), hz=frequency, bits=bits)

        self.call("pwm.config", fields, self.show_pwm, mutation=True)

    def write_duty(self, preset=None):
        if preset is not None:
            self.duty_mode.setCurrentIndex(self.duty_mode.findData("percent"))
            self.duty.setValue(preset)
        self.call("pwm.write", self.fields(), self.show_pwm, mutation=True)

    def show_pwm(self, reply):
        if "period_ticks" in reply:
            self.pwm_result.setText(f"实际 {reply.get('hz', 0):,.2f} Hz · {reply.get('duty_ticks', 0):,} / {reply['period_ticks']:,} tick")

    def measure(self):
        engine, channel = self.engine.currentData(), self.channel.currentData()
        self.measured.setText("—")

        def update(reply):
            if (engine, channel) == (self.engine.currentData(), self.channel.currentData()):
                duty = f"  ·  {reply['measured_duty'] / 100:.2f} %" if "measured_duty" in reply else ""
                self.measured.setText(f"{reply['measured_hz']:,.1f} Hz{duty}")

        self.call("pwm.measure", dict(engine=engine, channel=channel, timeout=self.measure_timeout.value()), update)

    def free(self):
        self.release(f"{self.engine.currentData()}:{self.channel.currentData()}")


class BusPage(Page):
    def __init__(self, window, key, intro, selector_key, selector_label, id_key):
        super().__init__(window, key, intro)
        self.config_column, self.ops_column = self.pairs()
        self.selector_key = selector_key
        self.selector_label = selector_label
        self.id_key = id_key
        self.selector = QComboBox()
        self.role = combo([("主机 · Master", "master"), ("从机 · Slave", "slave")])
        self.configured_roles = {}
        self.configure_box, self.settings = card("总线配置", "更改已启用控制器的角色或引脚前，先释放该总线。")
        self.master_ops = QWidget()
        self.slave_ops = QWidget()
        self.master_settings = QWidget()
        self.slave_settings = QWidget()
        self.master_layout = QVBoxLayout(self.master_ops)
        self.slave_layout = QVBoxLayout(self.slave_ops)
        for layout in (self.master_layout, self.slave_layout):
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(14)
        self.settings.addLayout(form([("控制器", self.selector), ("角色", self.role)]))
        self.role.currentIndexChanged.connect(self.set_role)
        self.selector.currentIndexChanged.connect(self.track_role)

    def finalize(self):
        self.settings.addWidget(self.master_settings)
        self.settings.addWidget(self.slave_settings)
        self.settings.addLayout(row(self.action("应用配置", self.configure, "primary"), self.action("释放总线", self.free)))
        self.settings.addLayout(row(self.action("载入已保存配置", self.load_resource),
                                    self.action("读取总线状态", self.read_bus_status)))
        self.settings.addLayout(row(self.action("检查引脚分配", self.check_pins), None))
        self.config_column.addWidget(self.configure_box)
        self.config_column.addStretch()
        self.ops_column.addWidget(self.master_ops)
        self.ops_column.addWidget(self.slave_ops)
        self.result_card(self.ops_column)
        self.ops_column.addStretch()
        self.refresh_selector()
        self.set_role()

    def refresh_selector(self):
        refill(self.selector, [(f"{self.selector_label} {item}", item) for item in self.window.caps[self.selector_key]])

    def refresh(self):
        super().refresh()
        self.refresh_selector()
        if not self.window.online:
            self.configured_roles.clear()
        else:
            for port in list(self.configured_roles):
                if f"{self.key}:{port}" not in self.window.owners.values():
                    del self.configured_roles[port]

    def select_owner(self, owner):
        _, separator, id_text = owner.partition(":")
        if separator and id_text.isdecimal():
            self.selector.setCurrentIndex(self.selector.findData(int(id_text)))
            self.track_role()

    def track_role(self):
        config = self.window.resource_configs.get(self.current_owner(), {})
        role = config.get("role", self.configured_roles.get(self.selector.currentData()))
        if role:
            self.role.setCurrentIndex(self.role.findData(role))
        self.load_resource()

    def set_role(self):
        master = self.role.currentData() == "master"
        self.master_ops.setVisible(master)
        self.slave_ops.setVisible(not master)
        self.master_settings.setVisible(master)
        self.slave_settings.setVisible(not master)

    def port_fields(self):
        return {self.id_key: self.selector.currentData()}

    def current_owner(self):
        return f"{self.key}:{self.selector.currentData()}"

    def read_bus_status(self):
        self.call(f"{self.key}.status", self.port_fields())

    def check_pins(self):
        def pins():
            fields = self.configuration()
            keys = ("sda", "scl", "mosi", "miso", "sclk", "cs", "io2", "io3", "io4", "io5", "io6", "io7")
            return [fields[key] for key in keys if key in fields]

        self.preflight(self.current_owner(), pins)

    def configure(self):
        port, role = self.selector.currentData(), self.role.currentData()

        def fields():
            return {self.id_key: port, "role": role, **self.configuration()}

        self.call(f"{self.key}.config", fields, lambda _: self.configured_roles.update({port: role}), mutation=True)

    def free(self):
        self.release(f"{self.key}:{self.selector.currentData()}")


class I2c(BusPage):
    def __init__(self, window):
        super().__init__(window, "i2c", "分别配置 I²C 控制器。用主机扫描地址和读写，从机可预装响应并读取收到的帧。",
                         "i2c_ports", "I²C", "port")
        self._port = None
        self._drafts = {}
        self._active_config = {}
        self._pending_config = {}
        self.sda, self.scl = self.pin(10), self.pin(11)
        self.pullup = checkbox("启用内部上拉")
        self.pullup.setChecked(True)
        self.settings.addLayout(form([("SDA", self.sda), ("SCL", self.scl), ("内部上拉", self.pullup)]))
        self.bus_status = label("连接设备后读取总线状态。", "small", True)
        self.settings.addWidget(self.bus_status)
        master_form = QVBoxLayout(self.master_settings)
        master_form.setContentsMargins(0, 0, 0, 0)
        self.clock = number(1000, 400000, 100000, " Hz")
        self.wait = number(0, 100000, 0, " µs")
        master_form.addLayout(form([("时钟频率", self.clock), ("SCL 等待上限", self.wait)]))
        slave_form = QVBoxLayout(self.slave_settings)
        slave_form.setContentsMargins(0, 0, 0, 0)
        self.slave_address = QLineEdit("0x42")
        self.slave_bits = combo([("7 位", 7), ("10 位", 10)])
        self.broadcast = checkbox("响应 7 位通用呼叫")
        self.slave_bits.currentIndexChanged.connect(lambda: self.broadcast.setEnabled(self.slave_bits.currentData() == 7))
        slave_form.addLayout(form([("从机地址", self.slave_address), ("地址位宽", self.slave_bits), ("通用呼叫", self.broadcast)]))

        box, layout = card("主机事务", "只填发送数据为写入，只填读取长度为读取，两者都填会在中间使用重复 START。")
        self.address = QLineEdit("0x42")
        self.address_bits = combo([("7 位", 7), ("10 位", 10)])
        self.master_length = number(0, 512, 0, " B")
        self.timeout = number(1, 1000, 200, " ms")
        self.payload = Payload("00 01")
        operations = CompactTabs()
        layout.addLayout(form([("目标地址", self.address), ("地址位宽", self.address_bits), ("读取长度", self.master_length),
                               ("事务超时", self.timeout)]))
        layout.addWidget(self.payload)
        layout.addLayout(row(self.action("执行事务", self.transfer, "primary"), self.action("复位总线", self.reset_bus)))
        operations.addTab(box, "收发")

        box, layout = card("地址扫描", "按所选地址位宽查找设备，每次最多扫描 128 个地址。")
        self.scan_first = QLineEdit("0x08")
        self.scan_last = QLineEdit("0x77")
        self.scan_wait = number(1, 100, 20, " ms")
        self.scan_bits = combo([("7 位", 7), ("10 位", 10)])
        self.scan_bits.currentIndexChanged.connect(self.scan_bits_changed)
        layout.addLayout(form([("地址位宽", self.scan_bits), ("起始地址", self.scan_first), ("结束地址", self.scan_last),
                               ("每地址超时", self.scan_wait)]))
        layout.addLayout(row(self.action("开始扫描", self.scan, "primary"), None))
        operations.addTab(box, "地址扫描")

        box, layout = card("自定义协议序列", "按顺序编辑 START、WRITE、READ、STOP。末字节 NACK 或逐步关闭 ACK 检查由每个命令定义。")
        self.sequence = QPlainTextEdit()
        self.sequence.setFixedHeight(110)
        self.sequence.setPlaceholderText('示例格式为 [{"op":"start"}, {"op":"write","data":"84"}, {"op":"stop"}]')
        layout.addWidget(self.sequence)
        layout.addLayout(row(self.action("发送序列", self.run_sequence, "primary"), button("填入读寄存器示例", self.sequence_example)))
        operations.addTab(box, "自定义序列")
        self.master_layout.addWidget(operations)
        self.operations = operations

        box, layout = card("从机收发", "为下一次主机读取预装响应。主机写入的消息进入接收队列，可逐条取出。")
        self.slave_payload = Payload("A1 B2 C3")
        self.replace = checkbox("替换待发送数据")
        self.max_frames = number(1, 4, 1)
        layout.addWidget(self.slave_payload)
        layout.addWidget(self.replace)
        layout.addLayout(form([("最多读取帧数", self.max_frames)]))
        layout.addLayout(row(self.action("预装响应", self.slave_write, "primary"), self.action("取一条接收消息", self.slave_read)))
        self.slave_layout.addWidget(box)
        self.finalize()
        self.track_role()

    def refresh(self):
        super().refresh()
        maximum = self.window.limits.get("i2c_max_bytes", 512)
        self.master_length.setMaximum(maximum)
        self.payload.set_limit(maximum)
        self.slave_payload.set_limit(maximum)
        self.max_frames.setMaximum(self.window.limits.get("i2c_max_frames", 4))
        if not self.window.online:
            self._pending_config.clear()
        else:
            for port, expected in tuple(self._pending_config.items()):
                if expected is not None and self._is_running(port) == expected:
                    self._pending_config.pop(port)
        if self.selector.currentData() != self._port:
            self.track_role()
        else:
            self.port_changed()
            active = self.window.resource_configs.get(self.current_owner(), {})
            if active and active != self._active_config:
                self.apply_resource(active)
            self._active_config = active
            self.show_bus_status()

    def populate_pin(self, widget, default, kind, optional):
        port = self.selector.currentData()
        owner = f"i2c:{port}"
        options = [("请选择 GPIO", None)]
        for pin in self.window.caps[kind]:
            if port != 2 or 0 <= pin <= 15:
                occupied = self.window.owners.get(str(pin))
                options.append((f"GPIO {pin} · {occupied}" if occupied else f"GPIO {pin}", pin))
        refill(widget, options)
        for index, (_, pin) in enumerate(options[1:], start=1):
            occupied = self.window.owners.get(str(pin))
            item = widget.model().item(index)
            item.setEnabled(not occupied or occupied == owner)
            if occupied and occupied != owner:
                item.setToolTip(f"GPIO {pin} 已被 {occupied} 占用。")

    def port_changed(self):
        port = self.selector.currentData()
        lp = port == 2
        if lp and self.role.currentData() == "slave":
            self.role.setCurrentIndex(self.role.findData("master"))
        slave_ports = self.window.limits.get("i2c_slave_ports", [0, 1])
        self.role.model().item(self.role.findData("slave")).setEnabled(port in slave_ports)
        self.clock.setMaximum(100000 if lp else 400000)
        for args in self.pin_fields:
            self.populate_pin(*args)

    def track_role(self):
        port = self.selector.currentData()
        if port == self._port:
            return
        if self._port is not None:
            self._drafts[self._port] = self._current_form()
        self._port = port
        self.port_changed()
        active = self.window.resource_configs.get(self.current_owner(), {})
        self._active_config = active
        self.apply_resource(active or self._drafts.get(port) or self._default_config(port))
        self.show_bus_status()

    def _current_form(self):
        return dict(role=self.role.currentData(), sda=self.sda.currentData(), scl=self.scl.currentData(),
                    pullup=self.pullup.isChecked(), hz=self.clock.value(), scl_wait_us=self.wait.value(),
                    address=self.slave_address.text(), address_bits=self.slave_bits.currentData(),
                    broadcast=self.broadcast.isChecked())

    def _default_config(self, port):
        allowed = self.window.caps["pins"]
        first, second = {0: (10, 11), 1: (12, 13), 2: (14, 15)}.get(port, (10, 11))
        preferred = (first, second, *allowed)
        free = list(dict.fromkeys(
            pin for pin in preferred
            if pin in allowed and (port != 2 or 0 <= pin <= 15) and str(pin) not in self.window.owners
        ))
        return dict(role="master", sda=free[0] if free else None, scl=free[1] if len(free) > 1 else None)

    def _is_running(self, port):
        owner = f"i2c:{port}"
        return owner in self.window.resource_configs or owner in self.window.owners.values()

    def show_bus_status(self):
        port = self.selector.currentData()
        if not self.window.online:
            text = "连接设备后读取总线状态。"
        elif port in self._pending_config:
            text = f"I²C {port} · 正在确认总线配置。"
        elif not self._is_running(port):
            text = f"I²C {port} · 未配置"
        else:
            active = self.window.resource_configs.get(self.current_owner(), {})
            role = active.get("role")
            mode = {"master": "主机", "slave": "从机"}.get(role, "运行中")
            pins = (f" · SDA GPIO {active['sda']} / SCL GPIO {active['scl']}"
                    if "sda" in active and "scl" in active else "")
            detail = f" · {active.get('hz', 100000):,} Hz" if role == "master" else ""
            if role == "slave" and isinstance(active.get("address"), int):
                detail = f" · {active.get('address_bits', 7)} 位地址 0x{active['address']:X}"
            text = f"I²C {port} · 已配置 {mode}{pins}{detail}"
        self.bus_status.setText(text)

    def apply_resource(self, config):
        settings = dict(pullup=True, hz=100000, scl_wait_us=0, address=0x42, address_bits=7, broadcast=False) | config
        for name, widget in (("sda", self.sda), ("scl", self.scl)):
            if name in settings:
                widget.setCurrentIndex(max(0, widget.findData(settings[name])))
        set_fields(settings, dict(role=self.role, pullup=self.pullup, hz=self.clock,
                  scl_wait_us=self.wait, address=self.slave_address, address_bits=self.slave_bits, broadcast=self.broadcast))

    def configuration(self):
        sda, scl = self.sda.currentData(), self.scl.currentData()
        if sda is None or scl is None:
            raise ValueError("请选择 SDA 和 SCL 引脚。")
        if sda == scl:
            raise ValueError(f"SDA 和 SCL 不能同时使用 GPIO {sda}。")
        for pin in (sda, scl):
            occupied = self.window.owners.get(str(pin))
            if occupied and occupied != self.current_owner():
                raise ValueError(f"GPIO {pin} 已被 {occupied} 占用。请选择空闲引脚，或先释放该资源。")
        fields = dict(sda=sda, scl=scl, pullup=self.pullup.isChecked())
        if self.role.currentData() == "slave":
            bits = self.slave_bits.currentData()
            fields.update(address_bits=bits, address=read_int(self.slave_address, (1 << bits) - 1),
                          broadcast=bits == 7 and self.broadcast.isChecked())
        else:
            fields.update(hz=self.clock.value(), scl_wait_us=self.wait.value())
        return fields

    def _feedback(self, text, *, error=False):
        self.result.setPlainText(text)
        self.window.status(text, error=error)

    def configure(self):
        port = self.selector.currentData()
        if port in self._pending_config:
            return
        try:
            fields = {"role": self.role.currentData(), **self.configuration()}
        except (ValueError, TypeError) as error:
            self._feedback(str(error), error=True)
            return
        if self._is_running(port):
            active = self.window.resource_configs.get(self.current_owner(), {})
            defaults = dict(pullup=True, hz=100000, scl_wait_us=0, address=0x42, address_bits=7, broadcast=False)
            if active and all((defaults | active).get(key) == value for key, value in fields.items()):
                self._feedback(f"I²C {port} 已按此配置运行。")
            else:
                self._feedback(f"I²C {port} 已启用。更改配置前，请先点击“释放总线”。", error=True)
            return
        self._change_configuration(port, True, "i2c.config", {"port": port, **fields})

    def free(self):
        port = self.selector.currentData()
        if port in self._pending_config:
            return
        if not self._is_running(port):
            self._feedback(f"I²C {port} 已处于未配置状态。")
            return
        self._change_configuration(port, False, "release", {"owner": f"i2c:{port}"})

    def _change_configuration(self, port, active, command, fields):
        self._pending_config[port] = None
        self.show_bus_status()

        def finished(reply):
            if reply.get("ok"):
                self._pending_config[port] = active
                self.show_reply(reply)
            else:
                self._pending_config.pop(port, None)
                if reply.get("code") == "ESP_ERR_NOT_FOUND" and not active:
                    self._feedback(f"I²C {port} 已处于未配置状态。")
                elif reply.get("code") == "BUSY":
                    self._feedback(f"I²C {port} 已启用。更改配置前，请先点击“释放总线”。", error=True)
                else:
                    self.show_reply(reply)
            self.show_bus_status()
            if self.window.online:
                self.window.read_state()

        self.window.send(command, finished, **fields)

    def transfer(self):
        try:
            bits, length, data = self.address_bits.currentData(), self.master_length.value(), self.payload.hex()
            if not length and not data:
                raise ValueError("请填写发送数据或读取长度。")
            address = read_int(self.address, (1 << bits) - 1)
        except (ValueError, TypeError) as error:
            self._feedback(str(error), error=True)
            return
        port = self.selector.currentData()
        action = "写后读" if data and length else ("写入" if data else "读取")
        target = f"I²C {port} · {action} {bits} 位地址 0x{address:02X}"
        active = self.window.resource_configs.get(self.current_owner(), {})

        def received(reply):
            if reply.get("code") == "ESP_ERR_INVALID_RESPONSE":
                pins = (f"SDA GPIO {active['sda']} 和 SCL GPIO {active['scl']}"
                        if "sda" in active and "scl" in active else "SDA、SCL")
                guidance = f"{target} · 未收到预期应答（NACK）。\n请检查设备供电、共地、{pins} 接线及上拉，再打开“地址扫描”。"
                if bits == 7:
                    guidance += "\n目标地址填设备的 7 位地址，例如资料中的 0xA0/0xA1 应填 0x50。"
                self.result.setPlainText(f"{guidance}\n{reply['code']}")
                self.window.status(f"{target} · 未收到预期应答（NACK）", error=True)
            else:
                self.show_reply(reply)
                self.window.status(f"{target} · " + ("已完成" if reply.get("ok") else reply.get("error", "事务失败")),
                                   error=not reply.get("ok"))

        self.window.status(f"{target} · 正在收发", record=False)
        self.window.link.command("i2c.transfer", received, port=port, address=address, address_bits=bits,
                                 data=data, length=length, timeout=self.timeout.value())

    def read_bus_status(self):
        def explain_levels(reply):
            low = [f"{name.upper()} GPIO {reply[name]}" for name in ("sda", "scl")
                   if reply.get(f"{name}_level") == 0 and name in reply]
            if low:
                guidance = f"检测到 {'、'.join(low)} 为低电平。空闲的 I²C 总线两线应为高电平。"
                if reply.get("pullup") is False:
                    guidance += "\n内部上拉已关闭。请确认两线都有接至 I/O 电压的外部上拉。"
                guidance += "\n若总线此时未在通信，请检查接线、短路和外设是否拉住总线。"
                self.result.appendPlainText(f"\n{guidance}")

        self.call("i2c.status", self.port_fields(), explain_levels)

    def scan(self):
        def fields():
            bits = self.scan_bits.currentData()
            maximum = (1 << bits) - 1
            first, last = read_int(self.scan_first, maximum), read_int(self.scan_last, maximum)
            if first > last:
                raise ValueError("起始地址必须小于或等于结束地址。")
            if last - first >= 128:
                raise ValueError("每次最多扫描 128 个地址，请缩小扫描范围。")
            return dict(**self.port_fields(), first=first, last=last, timeout=self.scan_wait.value(), address_bits=bits)

        def explain_empty(reply):
            if not reply.get("addresses"):
                self.result.appendPlainText(
                    "\n扫描范围内未收到设备应答。可先点“读取总线状态”，再检查上拉、接线、供电、共地和地址位宽。"
                )

        self.call("i2c.scan", fields, explain_empty,
                  timeout_ms=min(self.scan_wait.value() * (1 << self.scan_bits.currentData()), 120000) + 1800)

    def scan_bits_changed(self):
        if self.scan_bits.currentData() == 10:
            self.scan_first.setText("0x000")
            self.scan_last.setText("0x07F")
        else:
            self.scan_first.setText("0x08")
            self.scan_last.setText("0x77")

    def reset_bus(self):
        self.call("i2c.reset", self.port_fields())

    def sequence_example(self):
        ops = [dict(op="start"), dict(op="write", data="84 00", ack_check=True), dict(op="start"),
               dict(op="write", data="85", ack_check=True), dict(op="read", length=2, nack=True), dict(op="stop")]
        self.sequence.setPlainText("[\n  " + ",\n  ".join(json.dumps(op) for op in ops) + "\n]")

    def run_sequence(self):
        def fields():
            ops = json.loads(self.sequence.toPlainText())
            maximum = self.window.limits.get("i2c_max_bytes", 512)
            maximum_jobs = self.window.limits.get("i2c_max_jobs", 8)
            if not isinstance(ops, list) or len(ops) < 2 or not all(isinstance(item, dict) for item in ops):
                raise ValueError("请填写至少两条 JSON 命令，每条包含 op 字段。")
            if ops[0].get("op") != "start" or ops[-1].get("op") != "stop":
                raise ValueError("协议序列须以 START 开始，以 STOP 结束。")
            slots = 0
            for op in ops:
                kind = op.get("op")
                slots += 1
                if kind == "write":
                    if "ack_check" in op and type(op["ack_check"]) is not bool:
                        raise ValueError("WRITE 的 ack_check 应为 true 或 false。")
                    raw = decode_payload(op.get("data", ""))
                    if not 1 <= len(raw) <= maximum:
                        raise ValueError(f"WRITE 须包含 1 到 {maximum} 字节的 HEX 数据。")
                    op["data"] = raw.hex()
                elif kind == "read":
                    if "nack" in op and type(op["nack"]) is not bool:
                        raise ValueError("READ 的 nack 应为 true 或 false。")
                    length = op.get("length")
                    if type(length) is not int or not 1 <= length <= maximum:
                        raise ValueError(f"READ 的 length 须为 1 到 {maximum} 之间的整数。")
                    slots += int(length > 1 and op.get("nack", True))
                elif kind not in ("start", "stop"):
                    raise ValueError(f"未知 I²C 指令 {kind!r}。")
            if slots > maximum_jobs:
                raise ValueError(f"序列超过 {maximum_jobs} 个硬件命令槽，多字节 NACK 读取占用两个。")
            return dict(**self.port_fields(), ops=ops, timeout=self.timeout.value())

        self.call("i2c.sequence", fields)

    def slave_write(self):
        self.call("i2c.slave_write", lambda: dict(**self.port_fields(), data=self.slave_payload.hex(), replace=self.replace.isChecked()))

    def slave_read(self):
        self.call("i2c.slave_read", dict(**self.port_fields(), max_frames=self.max_frames.value()))


class Spi(BusPage):
    def __init__(self, window):
        super().__init__(window, "spi", "配置 SPI 主从机、时序和位序，检查事务返回数据或读取从机队列。",
                         "spi_hosts", "SPI", "host")
        self.mosi, self.miso, self.sclk, self.cs = (self.pin(10, optional=True), self.pin(11, optional=True),
                                                  self.pin(12), self.pin(13, optional=True))
        self.mode = combo([("0 · CPOL 0 / CPHA 0", 0), ("1 · CPOL 0 / CPHA 1", 1),
                           ("2 · CPOL 1 / CPHA 0", 2), ("3 · CPOL 1 / CPHA 1", 3)])
        self.lsb = checkbox("LSB 优先")
        self.max_bytes = number(1, 512, 512, " B")
        self.settings.addLayout(form([("MOSI / IO0", self.mosi), ("MISO / IO1", self.miso), ("SCLK", self.sclk),
                                      ("CS", self.cs), ("模式", self.mode), ("位序", self.lsb), ("DMA 容量", self.max_bytes)]))
        master_settings = QVBoxLayout(self.master_settings)
        master_settings.setContentsMargins(0, 0, 0, 0)
        self.clock = number(1000, 80000000, 1000000, " Hz")
        self.half = checkbox("半双工")
        self.three_wire = checkbox("3 线 · MOSI 双向")
        self.cs_high = checkbox("高电平有效")
        self.delay = number(0, 1000, 0, " ns")
        self.cs_setup = number(0, 16, 0, " 周期")
        self.cs_hold = number(0, 16, 0, " 周期")
        self.loopback = checkbox("内部 MOSI 回环")
        self.clock_source = combo([("默认时钟", "default"), ("XTAL 晶振", "xtal"), ("RC_FAST", "rc_fast")])
        self.no_dummy = checkbox("关闭自动补空周期")
        self.line_width = QComboBox()
        self.lanes = {f"io{index}": self.pin(-1, optional=True) for index in range(2, 8)}
        self.config_tabs = CompactTabs()
        box, layout = card("时钟与片选")
        layout.addLayout(form([("主机频率", self.clock), ("时钟源", self.clock_source), ("CS 极性", self.cs_high),
                               ("输入延迟", self.delay), ("CS 建立时间", self.cs_setup), ("CS 保持时间", self.cs_hold),
                               ("读取补偿", self.no_dummy)]))
        self.config_tabs.addTab(box, "时序")
        box, layout = card("数据线", "双线、四线和八线使用半双工。使用实际支持的 IO 接线。")
        self.lane_form = form([("线宽", self.line_width), ("模式", self.half), ("3 线模式", self.three_wire),
                               ("回环测试", self.loopback), *((name.upper(), pin) for name, pin in self.lanes.items())])
        layout.addLayout(self.lane_form)
        self.config_tabs.addTab(box, "数据线")
        master_settings.addWidget(self.config_tabs)

        box, layout = card("主机事务", "全双工发送与接收同时进行。需要写入阶段后再进入读取阶段时，请启用半双工。")
        self.payload = Payload("9F")
        self.length = number(0, 512, 1, " B")
        self.tx_bits = number(0, 4096, 0, " bit")
        self.tx_bits.setSpecialValueText("跟随发送字节数")
        self.rx_bits = number(0, 4096, 0, " bit")
        self.rx_bits.setSpecialValueText("跟随读取字节数")
        self.command = QLineEdit("0x00")
        self.command_bits = number(0, 16, 0)
        self.address = QLineEdit("0x00")
        self.address_bits = number(0, 64, 0)
        self.dummy_bits = number(0, 255, 0)
        self.timeout = number(1, 1000, 200, " ms")
        self.transfer_lines = QComboBox()
        self.transfer_device = combo([("主片选 · 0", 0)])
        self.multi_command = checkbox("命令使用多线")
        self.multi_address = checkbox("地址使用多线")
        layout.addWidget(self.payload)
        self.master_layout.addWidget(box)
        self.operations = CompactTabs()
        box, layout = card("收发长度")
        layout.addLayout(form([("目标设备", self.transfer_device), ("事务线宽", self.transfer_lines),
                               ("读取长度", self.length), ("发送位数", self.tx_bits), ("读取位数", self.rx_bits),
                               ("超时", self.timeout)]))
        self.operations.addTab(box, "数据阶段")
        box, layout = card("帧头", "命令或地址的位数为 0 时，跳过该阶段。")
        layout.addLayout(form([("命令值", self.command), ("命令位数", self.command_bits), ("地址值", self.address),
                               ("地址位数", self.address_bits), ("空周期数", self.dummy_bits),
                               ("多线帧头", self.multi_command), ("", self.multi_address)]))
        self.operations.addTab(box, "帧头和空周期")
        box, layout = card("主从内部连线", "将已配置的板上 SPI 主机与另一路从机连接。主机须为低有效 CS 的全双工，从机须启用 MISO 且队列为空。")
        layout.addLayout(row(self.action("连至另一路 SPI", self.link_peer), self.action("取消内部连线", self.unlink_peer)))
        self.operations.addTab(box, "板内主从测试")
        box, layout = card("附加片选", "同一控制器可以挂接多个设备。SPI 主机总线需要先应用配置。")
        self.device_slot = QComboBox()
        self.device_pins = self.pin(-1, optional=True)
        self.device_hz = number(1000, 80000000, 1000000, " Hz")
        self.device_mode = combo([(str(index), index) for index in range(4)])
        self.device_lsb = checkbox("LSB 优先")
        self.device_half = checkbox("半双工")
        self.device_three_wire = checkbox("3 线")
        self.device_cs_high = checkbox("片选高有效")
        self.device_delay = number(0, 1000, 0, " ns")
        self.device_setup = number(0, 16, 0, " 周期")
        self.device_hold = number(0, 16, 0, " 周期")
        self.device_clock = combo([("默认时钟", "default"), ("XTAL 晶振", "xtal"), ("RC_FAST", "rc_fast")])
        self.device_no_dummy = checkbox("关闭自动补空周期")
        self.device_fields = dict(cs=self.device_pins, hz=self.device_hz, mode=self.device_mode, lsb=self.device_lsb,
                                  half_duplex=self.device_half, three_wire=self.device_three_wire, cs_high=self.device_cs_high,
                                  input_delay_ns=self.device_delay, cs_setup=self.device_setup, cs_hold=self.device_hold,
                                  clock_source=self.device_clock, no_dummy=self.device_no_dummy)
        layout.addLayout(form([("设备槽", self.device_slot), ("片选 GPIO", self.device_pins), ("频率", self.device_hz),
                               ("时钟源", self.device_clock), ("SPI 模式", self.device_mode), ("位序", self.device_lsb),
                               ("模式", self.device_half), ("数据线", self.device_three_wire), ("片选极性", self.device_cs_high),
                               ("输入延迟", self.device_delay), ("建立时间", self.device_setup),
                               ("保持时间", self.device_hold), ("读取补偿", self.device_no_dummy)]))
        layout.addLayout(row(self.action("配置设备", self.configure_device, "primary"), self.action("释放设备", self.release_device)))
        self.device_tab = self.operations.addTab(box, "附加片选")
        self.master_layout.addWidget(self.operations)
        self.master_layout.addLayout(row(self.action("执行事务", self.transfer, "primary"), None))

        box, layout = card("从机事务队列", "主机启动传输前先排队。每个排队条目消耗一次 CS 事务，完成后可取出结果。")
        self.slave_payload = Payload("DE AD BE EF")
        self.slave_length = number(1, 512, 4, " B")
        self.slave_bits = number(0, 4096, 0, " bit")
        self.slave_bits.setSpecialValueText("跟随缓冲区字节数")
        self.slave_timeout = number(0, 1000, 0, " ms")
        self.slave_depth = number(1, 8, 4)
        slave_settings = QVBoxLayout(self.slave_settings)
        slave_settings.setContentsMargins(0, 0, 0, 0)
        slave_settings.addLayout(form([("队列容量", self.slave_depth)]))
        layout.addWidget(self.slave_payload)
        layout.addLayout(form([("缓冲区长度", self.slave_length), ("事务位数", self.slave_bits), ("取结果等待", self.slave_timeout)]))
        layout.addLayout(row(self.action("事务排队", self.slave_queue, "primary"), self.action("读取结果", self.slave_read)))
        layout.addLayout(row(self.action("检查队列", self.slave_status), None))
        self.slave_layout.addWidget(box)
        self.finalize()
        self.selector.currentIndexChanged.connect(self.host_selected)
        self.line_width.currentIndexChanged.connect(self.line_changed)
        self.transfer_lines.currentIndexChanged.connect(self.transfer_line_changed)
        self.max_bytes.valueChanged.connect(self.payload_limits)
        self.device_slot.currentIndexChanged.connect(self.load_device)
        self.clock_source.currentIndexChanged.connect(lambda: self.follow_clock(self.clock, self.clock_source))
        self.device_clock.currentIndexChanged.connect(lambda: self.follow_clock(self.device_hz, self.device_clock))
        self.line_choices()

    def refresh(self):
        super().refresh()
        self.max_bytes.setMaximum(self.window.limits.get("spi_max_bytes", 512))
        self.slave_depth.setMaximum(self.window.limits.get("spi_max_queue", 4))
        self.line_choices()
        self.payload_limits()

    def host_selected(self):
        self.line_choices()
        self.load_resource()
        self.load_device()

    def line_choices(self):
        supported = self.window.limits.get("spi_lines", {}).get(str(self.selector.currentData()), [1])
        refill(self.line_width, [(f"{lines} 线", lines) for lines in supported])
        slots = self.window.limits.get("spi_max_cs", {}).get(str(self.selector.currentData()), 1)
        refill(self.device_slot, [(f"片选 {slot}", slot) for slot in range(1, slots)])
        configured = [(f"附加片选 · {slot}", slot) for slot in range(1, slots)
                      if self.device_owner(slot) in self.window.resource_configs or self.device_owner(slot) in self.window.owners.values()]
        refill(self.transfer_device, [("主片选 · 0", 0), *configured])
        self.operations.setTabEnabled(self.device_tab, slots > 1)
        self.line_changed()

    def line_changed(self):
        width = self.line_width.currentData() or 1
        if width > 1:
            self.half.setChecked(True)
            self.three_wire.setChecked(False)
            self.loopback.setChecked(False)
        for widget in (self.half, self.three_wire, self.loopback):
            widget.setEnabled(width == 1)
        for index, pin in enumerate(self.lanes.values(), start=2):
            self.lane_form.setRowVisible(pin, index < width)
        refill(self.transfer_lines, [("使用总线配置", 0), *((f"{lanes} 线", lanes) for lanes in (1, 2, 4, 8) if lanes <= width)])
        self.transfer_line_changed()

    def transfer_line_changed(self):
        width = self.transfer_lines.currentData() or self.line_width.currentData() or 1
        self.multi_command.setEnabled(width > 1)
        self.multi_address.setEnabled(width > 1)

    def payload_limits(self):
        maximum = self.max_bytes.value()
        for widget in (self.length, self.slave_length):
            widget.setMaximum(maximum)
        for widget in (self.tx_bits, self.rx_bits, self.slave_bits):
            widget.setMaximum(maximum * 8)
        self.payload.set_limit(maximum)
        self.slave_payload.set_limit(maximum)

    def apply_resource(self, config):
        settings = dict(data_lines=1, mosi=-1, miso=-1, cs=-1, mode=0, lsb=False,
                        max_bytes=self.window.limits.get("spi_default_max_bytes", 512), clock_source="default", cs_high=False,
                        input_delay_ns=0, cs_setup=0, cs_hold=0, half_duplex=False, three_wire=False,
                        loopback=False, no_dummy=False, hz=1000000, queue_depth=4, **dict.fromkeys(self.lanes, -1)) | config
        set_fields(settings, dict(role=self.role, data_lines=self.line_width, mosi=self.mosi, miso=self.miso,
                  sclk=self.sclk, cs=self.cs, mode=self.mode, lsb=self.lsb, max_bytes=self.max_bytes,
                  clock_source=self.clock_source, cs_high=self.cs_high, input_delay_ns=self.delay, cs_setup=self.cs_setup,
                  cs_hold=self.cs_hold, half_duplex=self.half, three_wire=self.three_wire, loopback=self.loopback,
                  no_dummy=self.no_dummy, hz=self.clock, queue_depth=self.slave_depth, **self.lanes))

    def select_owner(self, owner):
        tokens = owner.split(":")
        if len(tokens) == 3 and tokens[1].isdecimal() and tokens[2].isdecimal():
            super().select_owner(":".join(tokens[:2]))
            set_fields(dict(slot=int(tokens[2])), dict(slot=self.device_slot))
            self.operations.setCurrentIndex(self.device_tab)
            self.load_device()
        else:
            super().select_owner(owner)

    @staticmethod
    def follow_clock(hz, selector):
        hz.setMaximum({"default": 80000000, "xtal": 40000000, "rc_fast": 20000000}[selector.currentData()])

    def device_owner(self, slot):
        return f"spi:{self.selector.currentData()}:{slot}"

    def load_device(self):
        config = self.window.resource_configs.get(self.device_owner(self.device_slot.currentData()), {})
        if config:
            clock = config.get("clock_source")
            if clock:
                set_fields(dict(clock_source=clock), dict(clock_source=self.device_clock))
            set_fields(config, self.device_fields)

    def configure_device(self):
        def fields():
            config = dict(**self.port_fields(), device=self.device_slot.currentData())
            for key, widget in self.device_fields.items():
                if isinstance(widget, QComboBox):
                    config[key] = widget.currentData()
                elif isinstance(widget, QCheckBox):
                    config[key] = widget.isChecked()
                else:
                    config[key] = widget.value()
            if (self.line_width.currentData() or 1) > 1:
                config.update(half_duplex=True, three_wire=False)
            return config

        self.call("spi.device_config", fields, mutation=True)

    def release_device(self):
        self.release(self.device_owner(self.device_slot.currentData()))

    def configuration(self):
        role = self.role.currentData()
        frames = dict(mosi=self.mosi.currentData(), miso=self.miso.currentData(), sclk=self.sclk.currentData(),
                      cs=self.cs.currentData(), mode=self.mode.currentData(), lsb=self.lsb.isChecked(), max_bytes=self.max_bytes.value())
        if role == "slave" and frames["cs"] == -1:
            raise ValueError("SPI 从机必须配置 CS 引脚。")
        if frames["mosi"] == -1 and frames["miso"] == -1:
            raise ValueError("请至少配置一条 SPI 数据线。")
        if role == "master":
            width = self.line_width.currentData() or 1
            extra = {name: widget.currentData() for index, (name, widget) in enumerate(self.lanes.items(), start=2) if index < width}
            data_pins = [frames["mosi"], frames["miso"], *extra.values()]
            if width > 1 and (any(pin is None or pin < 0 for pin in data_pins) or len(data_pins) != len(set(data_pins))):
                raise ValueError(f"此模式需要分配 {width} 个不同的 SPI 数据 GPIO。")
            if self.loopback.isChecked() and (self.half.isChecked() or frames["mosi"] < 0 or frames["miso"] != -1):
                raise ValueError("内部回环需要全双工与 MOSI，并将 MISO 设为未分配。")
            if self.three_wire.isChecked() and (not self.half.isChecked() or frames["mosi"] < 0 or frames["miso"] != -1):
                raise ValueError("3 线模式需要半双工与 MOSI，并将 MISO 设为未分配。")
            frames.update(hz=self.clock.value(), half_duplex=self.half.isChecked(), three_wire=self.three_wire.isChecked(),
                          cs_high=self.cs_high.isChecked(), input_delay_ns=self.delay.value(),
                          cs_setup=self.cs_setup.value(), cs_hold=self.cs_hold.value(), loopback=self.loopback.isChecked(),
                          data_lines=width, clock_source=self.clock_source.currentData(), no_dummy=self.no_dummy.isChecked(), **extra)
        else:
            frames["queue_depth"] = self.slave_depth.value()
        return frames

    def transfer(self):
        def fields():
            command_bits, address_bits = self.command_bits.value(), self.address_bits.value()
            data = self.payload.hex()
            frames = dict(**self.port_fields(), data=data, length=self.length.value(),
                          command=read_int(self.command, (1 << command_bits) - 1) if command_bits else 0,
                          command_bits=command_bits, address_bits=address_bits, dummy_bits=self.dummy_bits.value(),
                          timeout=self.timeout.value(), device=self.transfer_device.currentData())
            if address_bits:
                frames["address"] = hex(read_int(self.address, (1 << address_bits) - 1))
            if self.tx_bits.value():
                frames["tx_bits"] = self.tx_bits.value()
            if self.rx_bits.value():
                frames["rx_bits"] = self.rx_bits.value()
            lanes = self.transfer_lines.currentData()
            if lanes:
                frames["lines"] = lanes
            if (lanes or self.line_width.currentData() or 1) > 1:
                frames["multiline_command"] = self.multi_command.isChecked()
                frames["multiline_address"] = self.multi_address.isChecked()
            return frames

        self.call("spi.transfer", fields)

    def slave_queue(self):
        def fields():
            length, bits = self.slave_length.value(), self.slave_bits.value()
            return dict(**self.port_fields(), data=self.slave_payload.hex(length), length=length, bits=bits or length * 8)

        self.call("spi.slave_queue", fields)

    def slave_read(self):
        self.call("spi.slave_read", {**self.port_fields(), "timeout": self.slave_timeout.value()})

    def slave_status(self):
        self.call("spi.slave_status", self.port_fields())

    def link_peer(self):
        host = self.selector.currentData()
        self.call("spi.link", {"host": host, "peer": 3 if host == 2 else 2})

    def unlink_peer(self):
        self.call("spi.unlink", self.port_fields())


class Uart(Page):
    def __init__(self, window):
        super().__init__(window, "uart", "配置独立串口的帧格式与流控，用 HEX 或 UTF-8 收发数据。")
        left, right = self.pairs()
        box, layout = card("串口配置", "UART0 用于本工具的控制连接。LP UART 只可使用低功耗 GPIO。")
        self.port = QComboBox()
        self.tx = self.pin(10, optional=True)
        self.rx = self.pin(11, optional=True)
        self.rts = self.pin(-1, optional=True)
        self.cts = self.pin(-1, optional=True)
        self.baud = number(300, 5000000, 115200, " bps")
        self.data_bits = combo([(f"{bits} 位", bits) for bits in (5, 6, 7, 8)], 8)
        self.parity = combo([("无校验", "none"), ("偶校验", "even"), ("奇校验", "odd")])
        self.stop = combo([("1 位", 1), ("1.5 位", 15), ("2 位", 2)])
        self.flow = combo([("无流控", "none"), ("仅 RTS", "rts"), ("仅 CTS", "cts"), ("RTS + CTS", "rtscts"),
                           ("XON / XOFF 软件流控", "xonxoff")])
        self.loopback = checkbox("启用内部回环")
        self.rx_buffer = number(129, 16384, 2048, " B")
        self.xon = number(0, 126, 32)
        self.xoff = number(1, 127, 64)
        self.inversions = {line: checkbox(f"反相 {line.upper()}") for line in ("tx", "rx", "rts", "cts")}
        self.flow.currentIndexChanged.connect(self.flow_fields)
        self.port.currentIndexChanged.connect(self.pin_mode)
        layout.addLayout(form([("控制器", self.port), ("TX", self.tx), ("RX", self.rx), ("波特率", self.baud),
                               ("数据位", self.data_bits), ("校验", self.parity), ("停止位", self.stop), ("流控", self.flow),
                               ("RTS", self.rts), ("CTS", self.cts), ("回环测试", self.loopback)]))
        advanced = CompactTabs()
        rx_box, rx_layout = card("接收缓冲区", "软件流控使用 DC1（XON）和 DC3（XOFF）。阈值单位为硬件 FIFO 字节数。")
        rx_layout.addLayout(form([("RX 缓冲区", self.rx_buffer), ("XON 阈值", self.xon), ("XOFF 阈值", self.xoff)]))
        advanced.addTab(rx_box, "接收选项")
        invert_box, invert_layout = card("线路极性", "在逻辑电平基础上反相选择的 UART 信号。")
        for widget in self.inversions.values():
            invert_layout.addWidget(widget)
        advanced.addTab(invert_box, "信号反相")
        layout.addWidget(advanced)
        layout.addLayout(row(self.action("应用配置", self.configure, "primary"), self.action("释放串口", self.free)))
        layout.addLayout(row(self.action("载入已保存配置", self.load_resource), None))
        left.addWidget(box)
        left.addStretch()

        box, layout = card("发送与接收", "读取命令最多等待指定时间，返回已收到的字节。")
        self.payload = Payload("50 34")
        layout.addWidget(self.payload)
        layout.addLayout(row(self.action("发送", self.write, "primary"), None))
        divider = QFrame()
        divider.setObjectName("rule")
        layout.addWidget(divider)
        self.length = number(1, 512, 64, " B")
        self.timeout = number(0, 1000, 200, " ms")
        layout.addLayout(form([("最多读取", self.length), ("收发超时", self.timeout)]))
        self.poll = checkbox("自动读取")
        self.poll.toggled.connect(self.toggle)
        self.poll_timer.timeout.connect(lambda: self.read(quiet=True))
        layout.addLayout(row(self.action("读取", self.read), None, self.poll))
        layout.addLayout(row(self.action("等发送完成", self.drain), self.action("清空接收缓冲区", self.flush), None))
        self.buffer_status = label("", "small", True)
        layout.addLayout(row(self.action("读取串口状态", self.read_status), self.buffer_status, None))
        right.addWidget(box)
        self.result_card(right)
        right.addStretch()
        self.pending = False
        self.flow_fields()

    def refresh(self):
        refill(self.port, [(f"UART {item}" if item != 5 else "LP UART (5)", item) for item in self.window.caps["uart_ports"]])
        super().refresh()
        self.refresh_baud()
        self.rx_buffer.setMaximum(self.window.limits.get("uart_rx_buffer_max", 16384))
        self.flow.model().item(self.flow.findData("xonxoff")).setEnabled(bool(self.window.limits.get("uart_xonxoff")))
        self.poll.setEnabled(self.window.online)
        if not self.window.online:
            self.poll.setChecked(False)

    def populate_pin(self, widget, default, kind, optional):
        if not hasattr(self, "port") or self.port.currentData() != 5:
            super().populate_pin(widget, default, kind, optional)
            return
        options = [("未分配", -1)] if optional else []
        for pin in self.window.caps[kind]:
            if 0 <= pin <= 15:
                owner = self.window.owners.get(str(pin))
                options.append((f"GPIO {pin} · {owner}" if owner else f"GPIO {pin}", pin))
        refill(widget, options, default)

    def pin_mode(self):
        lp = self.port.currentData() == 5
        self.refresh_baud()
        self.rx_buffer.setMinimum(17 if lp else 129)
        self.xon.setMaximum(14 if lp else 126)
        self.xoff.setMaximum(15 if lp else 127)
        self.xon.setValue(4 if lp else 32)
        self.xoff.setValue(8 if lp else 64)
        self.buffer_status.clear()
        for widget, default, kind, optional in self.pin_fields:
            self.populate_pin(widget, default, kind, optional)
        self.load_resource()

    def refresh_baud(self):
        lp = self.port.currentData() == 5
        minimum = self.window.limits.get("uart_lp_baud_min" if lp else "uart_hp_baud_min", 300)
        self.baud.setRange(minimum, self.window.limits.get("uart_baud_max", 1000000 if lp else 5000000))

    def flow_fields(self):
        flow = self.flow.currentData()
        self.rts.setEnabled("rts" in flow)
        self.cts.setEnabled("cts" in flow)
        self.xon.setEnabled(flow == "xonxoff")
        self.xoff.setEnabled(flow == "xonxoff")

    def select_owner(self, owner):
        _, separator, port_text = owner.partition(":")
        if separator and port_text.isdecimal():
            self.port.setCurrentIndex(self.port.findData(int(port_text)))

    def current_owner(self):
        return f"uart:{self.port.currentData()}"

    def apply_resource(self, config):
        low_power = self.port.currentData() == 5
        settings = dict(tx=-1, rx=-1, baud=115200, data_bits=8, parity="none", stop_bits=1, flow="none", rts=-1, cts=-1,
                        loopback=False, rx_buffer=2048, rx_xon=4 if low_power else 32, rx_xoff=8 if low_power else 64,
                        **{f"invert_{line}": False for line in self.inversions}) | config
        set_fields(settings, dict(tx=self.tx, rx=self.rx, baud=self.baud, data_bits=self.data_bits,
                  parity=self.parity, stop_bits=self.stop, flow=self.flow, rts=self.rts, cts=self.cts,
                  loopback=self.loopback, rx_buffer=self.rx_buffer, rx_xon=self.xon, rx_xoff=self.xoff,
                  **{f"invert_{line}": widget for line, widget in self.inversions.items()}))

    def configure(self):
        def fields():
            flow = self.flow.currentData()
            tx, rx = self.tx.currentData(), self.rx.currentData()
            if tx < 0 and rx < 0:
                raise ValueError("请选择 TX 或 RX 引脚。")
            if ("rts" in flow and self.rts.currentData() < 0) or ("cts" in flow and self.cts.currentData() < 0):
                raise ValueError("请分配所选硬件流控需要的 RTS 或 CTS 引脚。")
            if flow == "xonxoff" and (tx < 0 or rx < 0 or self.xon.value() >= self.xoff.value()):
                raise ValueError("软件流控需要 TX、RX，且 XON 阈值必须小于 XOFF。")
            if flow != "none" and self.loopback.isChecked():
                raise ValueError("内部回环需要关闭流控。")
            config = dict(port=self.port.currentData(), tx=tx, rx=rx, baud=self.baud.value(),
                          data_bits=self.data_bits.currentData(), parity=self.parity.currentData(), stop_bits=self.stop.currentData(),
                          flow=flow, rts=self.rts.currentData() if "rts" in flow else -1, cts=self.cts.currentData() if "cts" in flow else -1,
                          loopback=self.loopback.isChecked(), rx_buffer=self.rx_buffer.value(),
                          **{f"invert_{line}": widget.isChecked() for line, widget in self.inversions.items()})
            if flow == "xonxoff":
                config.update(rx_xon=self.xon.value(), rx_xoff=self.xoff.value())
            return config

        self.call("uart.config", fields, mutation=True)

    def free(self):
        self.release(f"uart:{self.port.currentData()}")

    def write(self):
        def fields():
            data = self.payload.hex()
            if not data:
                raise ValueError("请输入至少一个发送字节。")
            return dict(port=self.port.currentData(), data=data, timeout=self.timeout.value())

        self.call("uart.write", fields)

    def drain(self):
        self.call("uart.drain", dict(port=self.port.currentData(), timeout=self.timeout.value()))

    def flush(self):
        self.call("uart.flush", dict(port=self.port.currentData()))

    def read_status(self):
        def received(reply):
            self.buffer_status.setText(f"RX {reply['rx_buffered']:,} / {reply['rx_buffer']:,} B · {reply['baud']:,} bps")

        self.call("uart.status", dict(port=self.port.currentData()), received)

    def toggle(self, enabled):
        if enabled:
            self.poll_timer.start(250)
            self.read(quiet=True)
        else:
            self.poll_timer.stop()

    def hideEvent(self, event):
        self.poll.setChecked(False)
        super().hideEvent(event)

    def read(self, *, quiet=False):
        if self.pending or (quiet and not self.window.link.is_idle()):
            return
        self.pending = True
        port = self.port.currentData()

        def received(reply):
            self.pending = False
            if not reply.get("ok"):
                self.poll.setChecked(False)
            if not quiet or reply.get("data") or not reply.get("ok"):
                self.show_reply(reply)

        self.window.send("uart.read", received, quiet=quiet, background=quiet, port=port, length=self.length.value(),
                         timeout=min(self.timeout.value(), 100) if quiet else self.timeout.value())


class I2s(Page):
    MODES = {"std": "标准 I²S", "tdm": "TDM 多时隙", "pdm_raw": "PDM 原始位流", "pdm_pcm": "PDM / PCM 转换"}
    FORMATS = {"philips": "Philips I²S", "msb": "MSB / 左对齐", "pcm_short": "PCM 短帧", "pcm_long": "PCM 长帧"}
    DIRECTIONS = {"tx": "发送 · TX", "rx": "接收 · RX", "duplex": "双向 · TX + RX"}
    PINS = ("bclk", "ws", "dout", "din", "mclk")

    def __init__(self, window):
        super().__init__(window, "i2s", "配置 I²S 时钟与数据线。按帧发送和采集，用于核对数字音频器件、时序和接线。")
        self._port = None
        self._drafts = {}
        self._captures = {}
        self._pending = set()
        self._confirmed = {}
        self._restoring = False
        self.selector = QComboBox()
        self.selector.setAccessibleName("I²S 控制器")
        self.selector.setMinimumWidth(146)
        self.bus_status = label("", "muted", True)
        top, heading = card("控制器")
        header = row(self.selector, self.bus_status)
        header.setStretch(1, 1)
        heading.addLayout(header)
        self.layout.addWidget(top)

        left, right = self.pairs()
        config_box, config_layout = card("控制配置")
        self.config_tabs = CompactTabs()
        config_layout.addWidget(self.config_tabs)
        left.addWidget(config_box)
        left.addStretch()
        timing, timing_layout = QWidget(), QVBoxLayout()
        timing.setLayout(timing_layout)
        timing_layout.setContentsMargins(0, 4, 0, 0)
        self.mode = combo([(caption, key) for key, caption in self.MODES.items()])
        self.role = combo([("主机 · 输出 BCLK", "master"), ("从机 · 接收 BCLK", "slave")])
        self.direction = combo([(caption, key) for key, caption in self.DIRECTIONS.items()], "duplex")
        self.framing = combo([(caption, key) for key, caption in self.FORMATS.items()])
        self.rate = number(1000, 384000, 48000, " Hz")
        self.rate_hint = label("", "small", True)
        self.bits = combo([(f"{bits} 位", bits) for bits in (8, 16, 24, 32)], 16)
        self.slot_bits = combo([("自动", 0)] + [(f"{bits} 位", bits) for bits in (8, 16, 24, 32)])
        self.channels = combo([("单声道", 1), ("双声道", 2)], 2)
        self.slot = combo([("左", "left"), ("右", "right"), ("左右", "both")], "both")
        self.slots = number(2, 16, 4)
        self.slot_mask = QLineEdit("0xF")
        self.slot_mask.setToolTip("位 0 对应第 1 个时隙，位 1 对应第 2 个时隙，依此类推。支持 0x 开头的十六进制。")
        self.mclk_multiple = combo([])
        self.clock_source = combo([])
        self.timing_form = form([("传输模式", self.mode), ("时钟角色", self.role), ("数据方向", self.direction),
                                 ("速率", self.rate), ("有效位宽", self.bits), ("声道", self.channels),
                                 ("TDM 时隙总数", self.slots), ("TDM 启用掩码", self.slot_mask)])
        timing_layout.addLayout(self.timing_form)
        timing_layout.addWidget(self.rate_hint)

        wiring, wiring_layout = QWidget(), QVBoxLayout()
        wiring.setLayout(wiring_layout)
        wiring_layout.setContentsMargins(0, 4, 0, 0)
        self.bclk, self.ws, self.dout, self.din, self.mclk = (self.pin(-1, optional=True) for _ in self.PINS)
        self.pin_form = form([("BCLK", self.bclk), ("WS / LRCK", self.ws), ("DOUT", self.dout),
                              ("DIN", self.din), ("MCLK（可选）", self.mclk)])
        self.loopback = checkbox("片内回环（DIN 与 DOUT 共用 GPIO）")
        self.invert_bclk, self.invert_ws, self.invert_mclk = (checkbox(f"反相 {signal}") for signal in ("BCLK", "WS", "MCLK"))
        wiring_layout.addLayout(self.pin_form)
        wiring_layout.addWidget(self.loopback)
        wiring_layout.addLayout(row(self.invert_bclk, self.invert_ws))
        wiring_layout.addWidget(self.invert_mclk)
        self.apply_button = self.action("应用并启动", self.configure, "primary")
        self.check_button = self.action("检查引脚", self.check_pins)
        self.release_button = self.action("释放控制器", self.free)
        wiring_layout.addLayout(row(self.check_button, None))

        advanced, advanced_layout = QWidget(), QVBoxLayout()
        advanced.setLayout(advanced_layout)
        advanced_layout.setContentsMargins(0, 4, 0, 0)
        self.advanced_form = form([("帧格式", self.framing), ("时隙位宽", self.slot_bits), ("声道时隙", self.slot),
                                    ("MCLK 倍率", self.mclk_multiple), ("时钟源", self.clock_source)])
        advanced_layout.addLayout(self.advanced_form)
        self.config_tabs.addTab(timing, "模式")
        self.config_tabs.addTab(wiring, "引脚")
        self.config_tabs.addTab(advanced, "高级时序")
        config_layout.addLayout(row(self.apply_button, self.release_button, None))

        playback, tx = card("发送样本", "直接填写 HEX，或导入一小段原始 PCM / PDM 数据。按设备格式打包，低字节在前。")
        self.editor = QPlainTextEdit()
        self.editor.setAccessibleName("发送样本 HEX")
        self.editor.setPlaceholderText("01 00 FF FF 00 01 00 FF")
        self.editor.setFixedHeight(95)
        self.payload_count = label("", "small")
        self.import_button = button("导入原始数据", self.import_payload)
        self.pattern_button = button("填入测试帧", self.fill_pattern)
        self.write_button = self.action("发送", self.send_data, "primary")
        self.exchange_button = self.action("回环校验", self.exchange)
        tx.addWidget(self.editor)
        tx.addWidget(self.payload_count)
        tx.addLayout(row(self.import_button, self.pattern_button))
        tx.addLayout(row(self.write_button, self.exchange_button, None))
        right.addWidget(playback)

        capture, rx = card("接收与状态", "通过控制串口读写有限长度的数据块。")
        self.frames = number(1, 2048, 16, " 帧")
        self.timeout = number(0, 500, 250, " ms")
        self.start_button = self.action("启动", self.start)
        self.stop_button = self.action("停止", self.stop)
        self.status_button = self.action("读取状态", self.read_status)
        self.read_button = self.action("采集", self.read_data, "primary")
        self.save_button = button("保存原始数据", self.save_capture)
        rx.addLayout(form([("采集长度", self.frames), ("收发超时", self.timeout)]))
        rx.addLayout(row(self.read_button, self.save_button, None))
        rx.addLayout(row(self.start_button, self.stop_button, self.status_button))
        right.addWidget(capture)
        self.result_card(right, "I²S 响应")
        right.addStretch()

        self.widgets = dict(mode=self.mode, role=self.role, direction=self.direction, format=self.framing,
                            rate=self.rate, bits=self.bits, slot_bits=self.slot_bits, channels=self.channels,
                            slot=self.slot, slots=self.slots, slot_mask=self.slot_mask, mclk_multiple=self.mclk_multiple,
                            clock_source=self.clock_source,
                            bclk=self.bclk, ws=self.ws, dout=self.dout, din=self.din, mclk=self.mclk,
                            invert_bclk=self.invert_bclk, invert_ws=self.invert_ws,
                            invert_mclk=self.invert_mclk, loopback=self.loopback)
        self.selector.currentIndexChanged.connect(self._select_port)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        for widget in (self.role, self.direction, self.channels, self.framing, self.mclk):
            widget.currentIndexChanged.connect(self._sync_controls)
        self.loopback.toggled.connect(self._sync_controls)
        self.editor.textChanged.connect(self._update_payload)

    def current_owner(self):
        return f"i2s:{self.selector.currentData()}"

    def select_owner(self, owner):
        port = owner.removeprefix("i2s:")
        if port.isdecimal():
            index = self.selector.findData(int(port))
            if index >= 0:
                self.selector.setCurrentIndex(index)

    def populate_pin(self, widget, default, kind, optional):
        super().populate_pin(widget, default, kind, optional)
        if not hasattr(self, "selector"):
            return
        for index in range(1, widget.count()):
            pin = widget.itemData(index)
            owner = self.window.owners.get(str(pin))
            if owner and owner != self.current_owner():
                widget.model().item(index).setEnabled(False)

    def refresh(self):
        ports = self.window.caps["i2s_ports"]
        entries = [(f"I²S {port}", port) for port in ports]
        if entries != [(self.selector.itemText(index), self.selector.itemData(index)) for index in range(self.selector.count())]:
            refill(self.selector, entries)
        self.selector.setEnabled(bool(ports))
        self.selector.setPlaceholderText("未提供 I²S")
        if not self.window.online:
            self._pending.clear()
        self._confirmed.clear()
        multiples = self.window.limits.get("i2s_mclk_multiples", [0, 128, 192, 256, 384, 512, 576, 768, 1024, 1152])
        refill(self.mclk_multiple, [(f"{value}×" if value else "自动", value) for value in multiples], 0)
        clock_labels = {"default": "自动", "xtal": "晶振 · XTAL", "apll": "音频锁相环 · APLL"}
        clocks = self.window.limits.get("i2s_clock_sources", list(clock_labels))
        refill(self.clock_source, [(clock_labels.get(key, key), key) for key in clocks], "default")
        self.timeout.setMaximum(self.window.limits.get("i2s_max_timeout", 500))
        super().refresh()
        if self._port != self.selector.currentData():
            self._select_port()
        else:
            self.load_resource()

    def _active(self, port):
        return self._confirmed.get(port, self.window.resource_configs.get(f"i2s:{port}", {}))

    def _select_port(self):
        port = self.selector.currentData()
        if self._port == port:
            return
        if self._port is not None:
            self._drafts[self._port] = self._form_values() | dict(
                payload=self.editor.toPlainText(), capture_frames=self.frames.value(), timeout_ms=self.timeout.value())
        self._port = port
        for args in self.pin_fields:
            self.populate_pin(*args)
        active = self._active(port)
        draft = self._drafts.get(port, {})
        self.apply_resource(self._defaults(port) | draft | active)
        self.editor.setPlainText(draft.get("payload", ""))
        self.frames.setValue(draft.get("capture_frames", 16))
        self.timeout.setValue(draft.get("timeout_ms", 250))
        self.result.clear()
        self._sync_controls()

    @staticmethod
    def _defaults(port):
        preferred = {0: (10, 11, 12, 13), 1: (14, 15, 16, 17), 2: (18, 19, 20, 21)}
        bclk, ws, dout, din = preferred.get(port, preferred[0])
        return dict(mode="std", role="master", direction="duplex", format="philips", rate=48000, bits=16,
                    slot_bits=0, channels=2, slot="both", slots=4, slot_mask="0xF", mclk_multiple=0, clock_source="default",
                    bclk=bclk, ws=ws, dout=dout, din=din, mclk=-1, loopback=False,
                    invert_bclk=False, invert_ws=False, invert_mclk=False)

    def _form_values(self):
        return dict(mode=self.mode.currentData(), role=self.role.currentData(), direction=self.direction.currentData(),
                    format=self.framing.currentData(), rate=self.rate.value(), bits=self.bits.currentData(),
                    slot_bits=self.slot_bits.currentData(), channels=self.channels.currentData(), slot=self.slot.currentData(),
                    slots=self.slots.value(), slot_mask=self.slot_mask.text(), mclk_multiple=self.mclk_multiple.currentData(),
                    clock_source=self.clock_source.currentData(),
                    **{key: self.widgets[key].currentData() for key in self.PINS},
                    invert_bclk=self.invert_bclk.isChecked(), invert_ws=self.invert_ws.isChecked(),
                    invert_mclk=self.invert_mclk.isChecked(), loopback=self.loopback.isChecked())

    def load_resource(self):
        active = self._active(self.selector.currentData())
        if active:
            self.apply_resource(active)
        else:
            self._sync_controls()

    def apply_resource(self, config):
        self._restoring = True
        try:
            set_fields(config, {"mode": self.mode})
            self._configure_range(reset=False)
            config = {**config}
            self.slots.setMinimum(1 if config.get("format", self.framing.currentData()) == "pcm_short" else 2)
            if type(config.get("slot_mask")) is int:
                config["slot_mask"] = f"0x{config['slot_mask']:X}"
            for key in self.PINS:
                if key in config and self.widgets[key].findData(config[key]) < 0:
                    config[key] = -1
            set_fields(config, self.widgets)
        finally:
            self._restoring = False
        self._sync_controls()

    def _mode_changed(self):
        if self._restoring:
            return
        self._configure_range(reset=True)
        self._sync_controls()

    def _configure_range(self, *, reset):
        mode = self.mode.currentData()
        limits = self.window.limits
        if mode == "pdm_raw":
            low, high, standard = limits.get("i2s_pdm_raw_min_rate", 512000), limits.get("i2s_pdm_raw_max_rate", 5000000), 1536000
            note = "设置 PDM 原始数据速率。主机输出的 CLK 为设置值的 2 倍。"
        elif mode == "pdm_pcm":
            low, high, standard = limits.get("i2s_pdm_pcm_min_rate", 8000), limits.get("i2s_pdm_pcm_max_rate", 96000), 24000
            note = "设置 PCM 采样率。PDM 与 16 位 PCM 由 I²S 0 硬件转换。"
        else:
            low, high, standard = limits.get("i2s_min_rate", 1000), limits.get("i2s_max_rate", 384000), 48000
            note = "设置音频帧率。从机模式由外部 WS 和 BCLK 决定实际速度。"
        previous = self.rate.value()
        self.rate.setRange(low, high)
        if reset and not low <= previous <= high:
            self.rate.setValue(standard)
        self.rate_hint.setText(note)

    @staticmethod
    def _allow(widget, option, allowed, fallback):
        index = widget.findData(option)
        widget.model().item(index).setEnabled(allowed)
        if not allowed and widget.currentIndex() == index:
            widget.blockSignals(True)
            widget.setCurrentIndex(widget.findData(fallback))
            widget.blockSignals(False)

    def _sync_controls(self):
        if self._restoring:
            return
        port = self.selector.currentData()
        mode = self.mode.currentData()
        limits = self.window.limits
        modes = limits.get("i2s_modes", list(self.MODES))
        for item in self.MODES:
            allowed = item in modes and (item != "pdm_pcm" or port in limits.get("i2s_pdm_pcm_ports", [0]))
            self._allow(self.mode, item, allowed, "std")
        if mode != self.mode.currentData():
            mode = self.mode.currentData()
            self._configure_range(reset=True)
        pdm, tdm = mode.startswith("pdm_"), mode == "tdm"
        self._allow(self.direction, "duplex", not pdm, "rx")
        self._allow(self.framing, "pcm_long", tdm, "philips")
        direction = self.direction.currentData()
        stereo = self.channels.currentData() == 2
        self._allow(self.slot, "left", not stereo, "both")
        self._allow(self.slot, "right", not stereo, "both")
        self._allow(self.slot, "both", stereo or not pdm or direction == "tx", "left")
        self.slots.setMinimum(1 if self.framing.currentData() == "pcm_short" else 2)
        use_loopback = not pdm and direction == "duplex"
        loopback_enabled = use_loopback and self.loopback.isChecked()
        self.timing_form.setRowVisible(self.bits, not pdm)
        for widget in (self.framing, self.slot_bits, self.mclk_multiple):
            self.advanced_form.setRowVisible(widget, not pdm)
        for widget in (self.slots, self.slot_mask):
            self.timing_form.setRowVisible(widget, tdm)
        self.timing_form.setRowVisible(self.channels, not tdm)
        self.advanced_form.setRowVisible(self.slot, not tdm and not stereo and (not pdm or direction == "rx"))
        self.pin_form.labelForField(self.bclk).setText("CLK" if pdm else "BCLK")
        self.pin_form.setRowVisible(self.ws, not pdm)
        self.pin_form.setRowVisible(self.mclk, not pdm)
        self.pin_form.setRowVisible(self.dout, direction in {"tx", "duplex"})
        self.pin_form.setRowVisible(self.din, direction in {"rx", "duplex"} and not loopback_enabled)
        self.loopback.setVisible(use_loopback)
        self.invert_ws.setVisible(not pdm)
        self.invert_mclk.setVisible(not pdm and self.mclk.currentData() != -1)

        active = self._active(port)
        online = self.window.online and port is not None
        ready = online and port not in self._pending
        configured = bool(active)
        running = online and bool(active.get("running"))
        for widget in self.widgets.values():
            widget.setEnabled(not configured and port is not None and port not in self._pending)
        for widget in (self.apply_button, self.check_button):
            widget.setEnabled(ready and not configured)
        for widget in (self.release_button, self.status_button):
            widget.setEnabled(ready and configured)
        self.start_button.setEnabled(ready and configured and not running)
        self.stop_button.setEnabled(ready and running)
        self.write_button.setEnabled(ready and running and active.get("direction") in {"tx", "duplex"})
        self.read_button.setEnabled(ready and running and active.get("direction") in {"rx", "duplex"})
        active_loopback = bool(active.get("loopback")) and active.get("role") == "master"
        self.exchange_button.setEnabled(ready and running and active_loopback)
        self.exchange_button.setVisible((loopback_enabled and self.role.currentData() == "master") or active_loopback)
        self.pattern_button.setEnabled(configured and active.get("direction") in {"tx", "duplex"})
        self.save_button.setEnabled(bool(self._captures.get(port)))
        maximum = limits.get("i2s_max_bytes", 2048)
        self.frames.setMaximum(max(1, maximum // max(1, active.get("frame_bytes", 1))))
        self._update_payload()

        if not self.window.online:
            text = "连接设备后可启动控制器。"
        elif port is None:
            text = "当前固件未提供 I²S 控制。升级到支持 I²S 的版本后即可使用。"
        elif port in self._pending:
            text = f"I²S {port} · 正在执行命令"
        elif configured:
            text = f"{'运行中' if running else '已停止'}  ·  {self.MODES.get(active.get('mode'), 'I²S')}"
            text += "  ·  从机" if active.get("role") == "slave" else "  ·  主机"
            if active.get("rate"):
                prefix = "参考 " if active.get("role") == "slave" else ""
                text += f"  ·  {prefix}{active['rate']:,} Hz"
            if active.get("frame_bytes"):
                text += f"  ·  {active['frame_bytes']} B/帧"
        else:
            text = f"I²S {port} · 未配置"
        self.bus_status.setText(text)

    def configuration(self):
        fields = self._form_values()
        pdm = fields["mode"].startswith("pdm_")
        tdm = fields["mode"] == "tdm"
        direction = fields["direction"]
        fields["loopback"] = not pdm and direction == "duplex" and fields["loopback"]
        if pdm:
            fields.update(format="philips", bits=16, slot_bits=0, ws=-1, mclk=-1, mclk_multiple=0,
                          invert_ws=False, invert_mclk=False)
        if direction == "rx":
            fields["dout"] = -1
        if direction == "tx":
            fields["din"] = -1
        if fields["loopback"]:
            fields["din"] = fields["dout"]
        if fields["mclk"] == -1:
            fields["invert_mclk"] = False
        if tdm:
            maximum = (1 << fields["slots"]) - 1
            fields["slot_mask"] = read_int(self.slot_mask, maximum)
            if fields["slot_mask"] == 0:
                raise ValueError("TDM 至少需要启用一个时隙。")
        else:
            fields["slot_mask"] = 0
        if fields["slot_bits"] and fields["slot_bits"] < fields["bits"]:
            raise ValueError("时隙位宽需要大于或等于有效位宽。")

        required = {"bclk" if not pdm else "clk": fields["bclk"]}
        if not pdm:
            required["ws"] = fields["ws"]
        if direction != "rx":
            required["dout"] = fields["dout"]
        if direction != "tx":
            required["din"] = fields["din"]
        missing = [signal.upper() for signal, pin in required.items() if pin is None or pin < 0]
        if missing:
            raise ValueError(f"请分配以下信号的引脚 {', '.join(missing)}。")
        pins = [fields[key] for key in self.PINS if fields[key] is not None and fields[key] >= 0]
        if len(set(pins)) != len(pins) - int(fields["loopback"]):
            raise ValueError("I²S 的信号引脚必须互不重复，片内回环时可共用数据引脚。")
        for pin in pins:
            owner = self.window.owners.get(str(pin))
            if owner and owner != self.current_owner():
                raise ValueError(f"GPIO {pin} 已被 {owner} 占用。")
        return fields

    def _feedback(self, text):
        self.result.setPlainText(text)
        self.window.status(text, error=True)

    def _send(self, command, fields=None, *, update=None, mutation=False):
        port = self.selector.currentData()
        if port is None or port in self._pending or not self.window.online:
            return
        fields = fields or {}
        self._pending.add(port)
        self._sync_controls()

        def completed(reply):
            self._pending.discard(port)
            if reply.get("ok") and update is not None:
                self._confirmed[port] = update(reply)
            if isinstance(reply.get("data"), str) and reply["data"]:
                self._captures[port] = bytes.fromhex(reply["data"])
            if self.selector.currentData() == port:
                self.show_reply(reply)
            self._sync_controls()
            if mutation and self.window.online:
                self.window.read_state()

        self.window.send(command, completed, timeout_ms=fields.get("timeout", 0) + 4500, **fields)

    def configure(self):
        try:
            fields = self.configuration()
        except ValueError as error:
            self._feedback(str(error))
            return
        self._send("i2s.config", {"port": self.selector.currentData(), **fields},
                   update=lambda reply: fields | reply, mutation=True)

    def check_pins(self):
        def pins():
            config = self.configuration()
            return list(dict.fromkeys(config[key] for key in self.PINS))

        self.preflight(self.current_owner(), pins)

    def free(self):
        self._send("release", {"owner": self.current_owner()}, update=lambda _: {}, mutation=True)

    def _state_command(self, command, *, mutation=False):
        port = self.selector.currentData()

        def update(reply):
            return {} if reply.get("configured") is False else self._active(port) | reply

        self._send(command, {"port": port}, update=update, mutation=mutation)

    def start(self):
        self._state_command("i2s.start", mutation=True)

    def stop(self):
        self._state_command("i2s.stop", mutation=True)

    def read_status(self):
        self._state_command("i2s.status")

    def _update_payload(self):
        maximum = self.window.limits.get("i2s_max_bytes", 2048)
        try:
            amount = len(decode_payload(self.editor.toPlainText()))
        except ValueError:
            self.payload_count.setText("HEX 输入不完整")
            return
        frame = self._active(self.selector.currentData()).get("frame_bytes", 0)
        detail = f"  ·  {amount // frame} 帧" if frame and not amount % frame else "  ·  帧长度不完整" if frame else ""
        self.payload_count.setText(f"{amount} / {maximum} B" + ("  ·  超出范围" if amount > maximum else detail))

    def _send_samples(self, command):
        port = self.selector.currentData()
        try:
            data = decode_payload(self.editor.toPlainText())
            maximum = self.window.limits.get("i2s_max_bytes", 2048)
            frame = self._active(port).get("frame_bytes", 0)
            if not frame or not data or len(data) > maximum or len(data) % frame:
                raise ValueError(f"发送数据需要包含完整帧，每帧 {frame} 字节，单次最多 {maximum} 字节。")
        except ValueError as error:
            self._feedback(str(error))
            return
        self._send(command, dict(port=port, data=data.hex(), timeout=self.timeout.value()),
                   mutation=command == "i2s.exchange")

    def send_data(self):
        self._send_samples("i2s.write")

    def exchange(self):
        if not self.editor.toPlainText().strip():
            self.fill_pattern()
        self._send_samples("i2s.exchange")

    def read_data(self):
        port = self.selector.currentData()
        frame = self._active(port).get("frame_bytes", 0)
        if frame:
            self._send("i2s.read", dict(port=port, length=self.frames.value() * frame, timeout=self.timeout.value()))

    def import_payload(self):
        file, _ = QFileDialog.getOpenFileName(self, "导入原始样本", "", "原始数据 (*.pcm *.bin *.raw);;所有文件 (*)")
        if not file:
            return
        maximum = self.window.limits.get("i2s_max_bytes", 2048)
        try:
            with Path(file).open("rb") as stream:
                data = stream.read(maximum + 1)
            if len(data) > maximum:
                raise ValueError(f"单次最多发送 {maximum} 字节，请选择更小的数据文件。")
        except (OSError, ValueError) as error:
            self._feedback(str(error))
            return
        self.editor.setPlainText(data.hex(" ").upper())

    def fill_pattern(self):
        frame = self._active(self.selector.currentData()).get("frame_bytes", 0)
        pattern = bytes((index * 31 + 7) & 0xFF for index in range(frame * 4))
        self.editor.setPlainText(pattern.hex(" ").upper())

    def save_capture(self):
        data = self._captures.get(self.selector.currentData())
        if not data:
            return
        file, _ = QFileDialog.getSaveFileName(self, "保存原始样本", "i2s-capture.pcm", "原始数据 (*.pcm *.bin *.raw)")
        if file:
            try:
                Path(file).write_bytes(data)
            except OSError as error:
                self._feedback(str(error))
                return
            self.window.status(f"已保存 {len(data)} 字节 I²S 样本。")

    def show_reply(self, reply):
        if not isinstance(reply.get("data"), str):
            if not reply.get("ok") and reply.get("written"):
                self.result.setPlainText(f"已写入 {reply['written']} 字节\n{reply.get('error', '')}\n{reply.get('code', '')}")
                return
            super().show_reply(reply)
            return
        data = bytes.fromhex(reply["data"])
        text = [f"接收 {len(data)} 字节"]
        if not reply.get("ok"):
            text.extend((reply.get("error", "命令失败"), reply.get("code", "")))
        if "matches" in reply:
            text.append("回环校验通过" if reply["matches"] else "回环样本与发送数据不一致")
        text.extend(f"{index:04X}  {data[index:index + 16].hex(' ').upper()}" for index in range(0, len(data), 16))
        self.result.setPlainText("\n".join(text))


class MainWindow(QMainWindow):
    def __init__(self, link=None, settings=None):
        super().__init__()
        self.setWindowTitle("ESP32-P4 外设工作台")
        self.resize(1240, 820)
        self.setMinimumSize(960, 640)
        self.setStyleSheet(STYLE)
        self.link = link or SerialLink(self)
        self.settings = settings if settings is not None else QSettings("DT P4 Tools", "ESP32-P4 Workbench", self)
        self.saved_port = self.settings.value("control_port", "", str)
        self.online = False
        self.caps = CAPS_FALLBACK.copy()
        self.limits = {}
        self.owners = {}
        self.resource_configs = {}
        self.reserved_reasons = {}
        self.device = {}
        self.transactions = deque(maxlen=500)
        self.last_transaction = {}
        self.pages = {}
        self.nav = {}
        self.title_detail = ""
        self.state_pending = False
        self.state_again = False
        self.attempts = 0
        self.rehydrate = False

        root = QWidget()
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self.make_sidebar())
        content = QWidget()
        content.setObjectName("canvas")
        stack = QVBoxLayout(content)
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(0)
        stack.addWidget(self.make_header())
        self.pages_stack = QStackedWidget()
        stack.addWidget(self.pages_stack, 1)
        for page in (Overview(self), Digital(self), Analog(self), Pwm(self), I2c(self), Spi(self), Uart(self), I2s(self)):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setWidget(page)
            self.pages[page.key] = page
            self.pages_stack.addWidget(scroll)
        stack.addWidget(self.make_status())
        outer.addWidget(content, 1)
        self.setCentralWidget(root)

        self.link.openedChanged.connect(self.link_changed)
        self.link.notice.connect(lambda message: self.status(message, error=True))
        self.link.transaction.connect(self.record_transaction)
        self.port_timer = QTimer(self)
        self.port_timer.timeout.connect(self.scan_ports)
        self.port_timer.start(1800)
        self.health_timer = QTimer(self)
        self.health_timer.timeout.connect(self.health_check)
        self.health_timer.start(5000)
        self.shortcuts = [QShortcut(QKeySequence(f"Ctrl+{i}"), self, lambda key=key: self.navigate(key))
                          for i, key in enumerate(TITLES, start=1)]
        self.shortcuts.append(QShortcut(QKeySequence("F5"), self, self.refresh_current))
        self.shortcuts.append(QShortcut(QKeySequence("Ctrl+Shift+L"), self, self.log_button.toggle))
        self.scan_ports()
        self.navigate("overview")
        self.refresh_pages()

    def make_sidebar(self):
        pane = QWidget()
        pane.setObjectName("sidebar")
        pane.setFixedWidth(203)
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(16, 23, 16, 17)
        layout.setSpacing(5)
        mark = label("P4", "brandMark")
        mark.setFixedSize(37, 37)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        heading = row(mark, label("外设工作台", "brandTitle"), None)
        heading.setSpacing(10)
        layout.addLayout(heading)
        layout.addSpacing(23)
        self.group = QButtonGroup(self)
        for key, title in TITLES.items():
            item = button(title, lambda key=key: self.navigate(key), "nav")
            item.setCheckable(True)
            item.setToolTip(f"{title} (Ctrl+{len(self.nav) + 1})")
            self.group.addButton(item)
            self.nav[key] = item
            layout.addWidget(item)
        layout.addStretch()
        self.sidebar_summary = label("ESP32-P4 · 串口控制", "sidebarCaption", True)
        layout.addWidget(self.sidebar_summary)
        return pane

    def make_header(self):
        header = QWidget()
        header.setObjectName("header")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(25, 10, 25, 10)
        layout.setSpacing(9)
        self.connection = label("●  未连接", "connection")
        layout.addWidget(self.connection)
        layout.addStretch()
        speed = label("115200 · 8N1", "small")
        layout.addWidget(speed)
        self.port = QComboBox()
        self.port.setAccessibleName("控制串口")
        self.port.setMinimumWidth(142)
        self.port.activated.connect(self.save_port)
        layout.addWidget(self.port)
        self.rescan = button("扫描串口", self.scan_ports)
        layout.addWidget(self.rescan)
        self.connect_button = button("连接", self.toggle_link, "primary")
        layout.addWidget(self.connect_button)
        return header

    def make_status(self):
        frame = QFrame()
        frame.setObjectName("statusBar")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 6, 18, 7)
        layout.setSpacing(6)
        self.status_text = label("请选择控制串口并连接设备。", "footerStatus")
        self.status_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_text.setMinimumWidth(240)
        self.log_button = button("通讯记录", variant="")
        self.log_button.setCheckable(True)
        self.log_button.setToolTip("显示通讯记录 (Ctrl+Shift+L)")
        layout.addLayout(row(self.status_text, None, self.log_button))
        self.log_box = QWidget()
        log_layout = QVBoxLayout(self.log_box)
        log_layout.setContentsMargins(0, 0, 0, 0)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFixedHeight(130)
        self.log.document().setMaximumBlockCount(500)
        self.log.setPlaceholderText("连接后会显示命令执行记录。")
        log_layout.addWidget(self.log)
        log_layout.addLayout(row(None, button("复制最近一条", self.copy_transaction),
                                 button("导出 JSONL", self.export_transactions), button("清空记录", self.clear_transactions)))
        layout.addWidget(self.log_box)
        self.log_box.hide()
        self.log_button.toggled.connect(self.log_box.setVisible)
        return frame

    def navigate(self, key):
        if key not in self.pages:
            return
        self.nav[key].setChecked(True)
        self.pages_stack.setCurrentIndex(list(self.pages).index(key))
        page = self.pages[key]
        if isinstance(page, ChannelPage):
            page.show_workspace()

    def status(self, message, error=False, record=True):
        show_property(self.status_text, "error", error)
        self.status_text.setText(message)
        self.status_text.setToolTip(message)
        if record:
            clock = datetime.now().strftime("%H:%M:%S")
            self.log.appendPlainText(f"{clock}  {message}")

    def record_transaction(self, trace):
        self.last_transaction = trace
        if trace["background"] and trace["reply"].get("ok"):
            return
        self.transactions.append({"time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                                  "port": self.port.currentData(), **trace})

    def copy_transaction(self):
        if self.transactions:
            QApplication.clipboard().setText(json.dumps(self.transactions[-1], ensure_ascii=False, indent=2))
            self.status("已复制最近一条通讯记录。", record=False)

    def export_transactions(self):
        if not self.transactions:
            self.status("尚无可导出的通讯记录。", record=False)
            return
        name = datetime.now().strftime("p4-session-%Y%m%d-%H%M%S.jsonl")
        destination, _ = QFileDialog.getSaveFileName(self, "导出通讯记录", name, "JSON Lines (*.jsonl)")
        if destination:
            try:
                with Path(destination).open("w", encoding="utf-8", newline="\n") as stream:
                    for record in self.transactions:
                        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError as error:
                self.status(f"导出失败：{error}", error=True)
                return
            self.status(f"已导出 {len(self.transactions)} 条通讯记录。")

    def clear_transactions(self):
        self.transactions.clear()
        self.log.clear()

    def save_port(self):
        if self.port.currentData():
            self.saved_port = self.port.currentData()
            self.settings.setValue("control_port", self.saved_port)

    def refresh_current(self):
        if self.online:
            self.read_state()
        else:
            self.scan_ports()

    def scan_ports(self):
        if self.link.is_open():
            return
        ports = sorted(QSerialPortInfo.availablePorts(), key=lambda port: port.portName())
        entries = [(f"{info.portName()} · {info.description()}" if info.description() else info.portName(), info.portName())
                   for info in ports]
        current = [(self.port.itemText(i), self.port.itemData(i)) for i in range(self.port.count())]
        if current != entries:
            refill(self.port, entries, self.saved_port)
            saved = self.port.findData(self.saved_port)
            if saved >= 0:
                self.port.setCurrentIndex(saved)
        self.connect_button.setEnabled(bool(entries))
        self.port.setPlaceholderText("未检测到串口")

    def toggle_link(self):
        if self.link.is_open():
            self.link.close()
        elif self.port.currentData():
            self.save_port()
            self.link.open(self.port.currentData())

    def link_changed(self, opened):
        self.port.setEnabled(not opened)
        self.rescan.setEnabled(not opened)
        self.connect_button.setText("断开" if opened else "连接")
        if opened:
            self.attempts += 1
            self.connection.setText("●  正在识别")
            show_property(self.connection, "pending", True)
            self.ping(self.attempts, tries=2)
            self.status(f"控制串口 {self.port.currentData()} 已打开，正在识别设备。")
        else:
            self.attempts += 1
            self.online = False
            self.owners = {}
            self.resource_configs = {}
            self.reserved_reasons = {}
            self.caps = CAPS_FALLBACK.copy()
            self.limits = {}
            self.device = {}
            self.state_pending = False
            self.state_again = False
            self.connection.setText("●  未连接")
            show_property(self.connection, "pending", False)
            show_property(self.connection, "online", False)
            self.sidebar_summary.setText("ESP32-P4 · 串口控制")
            self.refresh_pages()
            self.status("控制串口已断开。")
            self.scan_ports()

    def ping(self, session, tries):
        if session != self.attempts or not self.link.is_open():
            return

        def checked(reply):
            if session != self.attempts or not self.link.is_open():
                return
            if reply.get("ok") and reply.get("protocol") == 1:
                self.title_detail = str(reply.get("chip", "ESP32-P4"))
                self.device = reply
                self.link.command("caps", self.load_caps)
            elif not reply.get("ok") and tries > 1:
                QTimer.singleShot(250, self, lambda: self.ping(session, tries - 1))
            else:
                self.link.close()
                self.status("设备未响应 ESP32-P4 协议 v1。请检查控制串口和固件。", error=True)

        self.link.command("ping", checked, timeout_ms=1500)

    def load_caps(self, reply):
        if not self.link.is_open():
            return
        keys = set(CAPS_FALLBACK) - {"i2s_ports"}
        if not reply.get("ok") or not all(isinstance(reply.get(key), list) for key in keys):
            self.link.close()
            self.status("设备未返回完整的引脚及外设能力。", error=True)
            return
        self.caps = {key: reply[key] for key in keys}
        self.caps["i2s_ports"] = reply.get("i2s_ports") if isinstance(reply.get("i2s_ports"), list) else []
        self.limits = {key: value for key, value in reply.items() if key not in self.caps}
        if type(reply.get("max_request_bytes")) is int and reply["max_request_bytes"] > 0:
            self.link.max_request_bytes = min(16_383, reply["max_request_bytes"])
        self.reserved_reasons = reply.get("reserved_reasons", {})
        self.online = True
        self.connection.setText(f"●  已连接 {self.port.currentData()}")
        show_property(self.connection, "pending", False)
        show_property(self.connection, "online", True)
        self.update_identity()
        self.refresh_pages()
        self.status(f"{self.title_detail.upper()} 已就绪。")
        self.rehydrate = True
        self.read_state()

    def update_identity(self):
        version = self.device.get("version", "")
        self.sidebar_summary.setText(f"{self.title_detail.upper()} · 协议 v1" + (f"\n固件 {version}" if version else ""))
        self.pages["overview"].update_device()

    def health_check(self):
        if not self.online or not self.link.is_idle():
            return

        def finished(reply):
            if not reply.get("ok") or not self.online:
                return
            before = self.device.get("boot_id")
            previous_uptime = self.device.get("uptime_ms", 0)
            self.device = {**self.device, **reply}
            self.update_identity()
            if ((before and reply.get("boot_id") != before) or reply.get("uptime_ms", 0) < previous_uptime):
                self.status("检测到设备重启，正在重新读取设备能力和资源。")
                self.rehydrate = True
                self.link.command("caps", self.load_caps, background=True)
            else:
                self.read_state(background=True)

        self.link.command("ping", finished, timeout_ms=1800, background=True)

    def refresh_pages(self):
        for page in self.pages.values():
            page.refresh()

    def read_state(self, *, background=False):
        if not self.online:
            return
        if self.state_pending:
            self.state_again = True
            return
        self.state_pending = True

        def updated(reply):
            self.state_pending = False
            if reply.get("ok") and self.online:
                pins = reply.get("pins", {})
                configs = reply.get("resources", {})
                if self.rehydrate or (pins, configs) != (self.owners, self.resource_configs):
                    self.owners, self.resource_configs = pins, configs
                    self.refresh_pages()
                if self.rehydrate:
                    self.rehydrate = False
                    current = self.pages_stack.currentWidget().widget()
                    current.load_resource()
            if self.state_again:
                self.state_again = False
                self.read_state()

        self.send("state", updated, quiet=True, background=background)

    def send(self, command, callback=None, /, *, timeout_ms=3500, quiet=False, background=False, **fields):
        if not quiet:
            self.status(f"已提交 {command}", record=False)

        def completed(reply):
            if not reply.get("ok") and not (quiet and reply.get("code") == "disconnected"):
                self.status(f"{command} · {reply.get('error', '失败')}", error=True)
            elif not quiet and reply.get("ok"):
                duration = self.last_transaction.get("response_ms")
                self.status(f"{command} · 已完成" + (f" · {duration:.1f} ms" if duration is not None else ""))
            if callback:
                callback(reply)

        return self.link.command(command, completed, timeout_ms=timeout_ms, background=background, **fields)

    def closeEvent(self, event):
        self.link.close()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("ESP32-P4 外设工作台")
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
