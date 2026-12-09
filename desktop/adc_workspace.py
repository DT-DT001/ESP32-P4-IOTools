"""Multi-channel ADC workbench using the firmware's one-shot command."""

from collections import deque
from datetime import datetime

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QPushButton, QSizePolicy, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)


ADC_CHANNELS = {
    **{pin: f"ADC1_CH{pin - 16}" for pin in range(16, 24)},
    **{pin: f"ADC2_CH{pin - 49}" for pin in range(49, 55)},
}
ATTENUATIONS = (0, 2, 6, 12)
COLUMNS = ("选择", "GPIO", "ADC 通道", "衰减", "原始码", "毫伏", "最小 / 最大", "状态")


class AdcWorkspace(QWidget):
    def __init__(self, window, open_detail=None):
        super().__init__()
        self.window = window
        self.open_detail = open_detail
        self.values = {}
        self._timestamps = {}
        self._errors = {}
        self._selection = set()
        self._attenuations = {}
        self._rows = {}
        self._online = False
        self._boot_id = None
        self._epoch = 0
        self._plan = deque()
        self._background = False
        self._total = 0
        self._failed = 0
        self.scanning = False

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self._start_scan(background=True))
        self._step_timer = QTimer(self)
        self._step_timer.setSingleShot(True)
        self._step_timer.timeout.connect(self._step)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        box = QFrame()
        box.setObjectName("card")
        outer.addWidget(box)
        content = QVBoxLayout(box)
        content.setContentsMargins(14, 12, 14, 12)
        content.setSpacing(10)

        self.summary = QLabel()
        self.summary.setObjectName("cardTitle")
        self.all_pins_toggle = QCheckBox("显示全部 GPIO")
        self.all_pins_toggle.toggled.connect(self._build_rows)
        header = QHBoxLayout()
        header.addWidget(self.summary)
        header.addStretch()
        header.addWidget(self.all_pins_toggle)
        content.addLayout(header)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setObjectName("ioWorkspaceTable")
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(375)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(31)
        columns = self.table.horizontalHeader()
        widths = (45, 63, 94, 96, 73, 66, 103)
        for column, width in enumerate(widths):
            columns.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            columns.resizeSection(column, width)
        columns.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        self.table.itemChanged.connect(self._checked)
        self.table.cellDoubleClicked.connect(self._open_single_channel)

        self.select_button = QPushButton("选择可用")
        self.select_button.clicked.connect(lambda: self.set_selected(self._selectable_pins()))
        self.clear_button = QPushButton("取消选择")
        self.clear_button.clicked.connect(lambda: self.set_selected([]))
        self.samples = QSpinBox()
        self.samples.setRange(1, 64)
        self.samples.setValue(4)
        self.samples.setAccessibleName("每路平均样本数")
        self.period = QSpinBox()
        self.period.setRange(100, 10000)
        self.period.setSingleStep(100)
        self.period.setValue(500)
        self.period.setSuffix(" ms")
        self.period.setAccessibleName("多路轮询间隔")
        self.period.valueChanged.connect(self._update_interval)
        self.monitor_toggle = QCheckBox("连续采样")
        self.monitor_toggle.toggled.connect(self._toggle_monitoring)
        self.scan_button = QPushButton("读取所选")
        self.scan_button.setProperty("variant", "primary")
        self.scan_button.clicked.connect(self._click_scan)
        header.addWidget(self.monitor_toggle)
        header.addWidget(self.scan_button)

        selection_controls = QHBoxLayout()
        selection_controls.addWidget(self.select_button)
        selection_controls.addWidget(self.clear_button)
        selection_controls.addStretch()
        selection_controls.addWidget(QLabel("平均样本 / 路"))
        selection_controls.addWidget(self.samples)
        selection_controls.addWidget(QLabel("轮询间隔"))
        selection_controls.addWidget(self.period)
        content.addLayout(selection_controls)
        content.addWidget(self.table, 1)

        self.message = QLabel()
        self.message.setObjectName("small")
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        content.addWidget(self.message)
        self._build_rows()
        self.refresh()

    def _pin_status(self, pin):
        if not self.window.online:
            return "等待连接" if pin in ADC_CHANNELS else "不支持 ADC"
        if pin not in self.window.caps["pins"]:
            reason = self.window.reserved_reasons.get(str(pin))
            return f"受保护 · {reason}" if reason else "受保护"
        owner = self.window.owners.get(str(pin))
        if owner:
            return f"已占用 · {owner}"
        if pin not in self.window.caps["adc_pins"]:
            return "不支持 ADC"
        if pin in self._errors:
            return "采样失败"
        if pin in self._timestamps:
            return f"已采样 · {self._timestamps[pin]}"
        return "空闲"

    def _can_sample(self, pin):
        return (self.window.online and pin in self.window.caps["pins"] and
                pin in self.window.caps["adc_pins"] and str(pin) not in self.window.owners)

    def _selectable_pins(self):
        return [pin for pin in self.window.caps["adc_pins"] if self._can_sample(pin)]

    def selected_pins(self):
        return sorted(pin for pin in self._selection if self._can_sample(pin))

    def set_selected(self, pins):
        self._selection = set(pins).intersection(ADC_CHANNELS)
        self._paint_rows()

    def set_attenuation(self, pin, value):
        if pin not in ADC_CHANNELS or value not in ATTENUATIONS:
            raise ValueError("该 GPIO 或衰减档位不支持 ADC 采样")
        if self._attenuations.get(pin, 12) == value:
            return
        self._attenuations[pin] = value
        self.values.pop(pin, None)
        self._timestamps.pop(pin, None)
        self._errors.pop(pin, None)
        if pin in self._rows:
            self._paint_row(pin)

    def _build_rows(self):
        pins = range(55) if self.all_pins_toggle.isChecked() else sorted(ADC_CHANNELS)
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            self.table.setRowCount(len(pins))
            self._rows = {}
            for row, pin in enumerate(pins):
                self._rows[pin] = row
                for column in range(len(COLUMNS)):
                    item = QTableWidgetItem()
                    item.setData(Qt.ItemDataRole.UserRole, pin)
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    if column < 7:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    self.table.setItem(row, column, item)
                self.table.item(row, 1).setText(f"GPIO{pin}")
                self.table.item(row, 2).setText(ADC_CHANNELS.get(pin, "—"))
                if pin in ADC_CHANNELS:
                    attenuation = QComboBox()
                    attenuation.setAccessibleName(f"GPIO{pin} 衰减")
                    for value in ATTENUATIONS:
                        attenuation.addItem(f"{value} dB", value)
                    attenuation.currentIndexChanged.connect(
                        lambda index, p=pin, widget=attenuation: self.set_attenuation(p, widget.itemData(index))
                        if index >= 0 else None
                    )
                    self.table.setCellWidget(row, 3, attenuation)
                else:
                    self.table.item(row, 3).setText("—")
        self._paint_rows()

    def _paint_rows(self):
        for pin in self._rows:
            self._paint_row(pin)
        self._update_buttons()

    def _paint_row(self, pin):
        row = self._rows[pin]
        eligible = self._can_sample(pin)
        with QSignalBlocker(self.table):
            selected = self.table.item(row, 0)
            flags = Qt.ItemFlag.ItemIsSelectable
            if eligible:
                flags |= Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
            selected.setFlags(flags)
            selected.setData(Qt.ItemDataRole.CheckStateRole,
                             Qt.CheckState.Checked if pin in self._selection and eligible else
                             Qt.CheckState.Unchecked if eligible else None)
            attenuation = self.table.cellWidget(row, 3)
            if attenuation:
                with QSignalBlocker(attenuation):
                    attenuation.setCurrentIndex(attenuation.findData(self._attenuations.get(pin, 12)))
                    attenuation.setEnabled(eligible)
            value = self.values.get(pin, {})
            self.table.item(row, 4).setText(str(value.get("raw", "—")))
            self.table.item(row, 5).setText(str(value["mv"]) if value.get("mv") is not None else "—")
            limits = f"{value['min']} / {value['max']}" if "min" in value and "max" in value else "—"
            self.table.item(row, 6).setText(limits)
            status = self._pin_status(pin)
            status_cell = self.table.item(row, 7)
            status_cell.setText(status)
            status_cell.setToolTip(self._errors.get(pin, status))
            if "stddev" in value:
                self.table.item(row, 6).setToolTip(f"标准差 {value['stddev']:.2f}")
            else:
                self.table.item(row, 6).setToolTip("")

    def _checked(self, item):
        if item.column() != 0:
            return
        pin = item.data(Qt.ItemDataRole.UserRole)
        if not self._can_sample(pin):
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._selection.add(pin)
        else:
            self._selection.discard(pin)
        self._update_buttons()

    def _update_buttons(self):
        available = len(self._selectable_pins())
        selected = len(self.selected_pins())
        self.summary.setText(f"ADC 通道 · 已选 {selected} / 可用 {available}" if self.window.online
                             else f"ADC 通道 · {len(ADC_CHANNELS)} 路")
        self.select_button.setEnabled(self.window.online and selected < available)
        self.clear_button.setEnabled(bool(self._selection))
        monitoring = self.monitor_toggle.isChecked()
        self.monitor_toggle.setEnabled(self.window.online and bool(selected or monitoring))
        self.scan_button.setEnabled(self.window.online and (bool(selected) or self.scanning) and not monitoring)
        self.scan_button.setText("停止读取" if self.scanning and not monitoring else "读取所选")
        if monitoring and not selected:
            self.stop_monitoring()
            self.message.setText("所选通道已不可用，连续采样已停止。")

    def _open_single_channel(self, row, column):
        pin = self.table.item(row, 1).data(Qt.ItemDataRole.UserRole)
        if column in (1, 2) and self.open_detail and self._can_sample(pin):
            self.open_detail(pin)

    def refresh(self):
        online = self.window.online
        boot_id = self.window.device.get("boot_id")
        entered = online and not self._online
        restarted = online and self._boot_id is not None and boot_id != self._boot_id
        if not online or restarted:
            self.stop_monitoring()
            self.values.clear()
            self._errors.clear()
            self._timestamps.clear()
        if not online:
            self.message.setText("连接设备后可读取所选 ADC 通道。")
        elif entered or restarted:
            self.message.setText("勾选多路后读取，或开启连续采样。双击 GPIO 查看单路波形。")
        self._online, self._boot_id = online, boot_id
        self._paint_rows()

    def hideEvent(self, event):
        self.stop_monitoring()
        super().hideEvent(event)

    def stop_monitoring(self):
        was_active = self.scanning or self.monitor_toggle.isChecked()
        with QSignalBlocker(self.monitor_toggle):
            self.monitor_toggle.setChecked(False)
        self._timer.stop()
        self._step_timer.stop()
        self._epoch += 1
        self._plan.clear()
        self.scanning = False
        if was_active:
            self.message.setText("采样已停止，表格保留最近的结果。")
            self._update_buttons()

    def _update_interval(self):
        if self._timer.isActive():
            self._timer.start(self.period.value())

    def _toggle_monitoring(self, checked):
        if not checked:
            self.stop_monitoring()
        elif not self.scanning:
            self._start_scan(background=True)
        self._update_buttons()

    def _click_scan(self):
        if self.scanning:
            self.stop_monitoring()
        else:
            self.scan_once()

    def scan_once(self):
        self._start_scan(background=False)

    def _start_scan(self, *, background):
        if self.scanning or not self.window.online or (background and not self.monitor_toggle.isChecked()):
            return
        selected = self.selected_pins()
        if not selected:
            return
        samples = self.samples.value()
        self._plan = deque((pin, self._attenuations.get(pin, 12), samples) for pin in selected)
        self._background = background
        self._total, self._failed = len(selected), 0
        self.scanning = True
        self.message.setText(f"正在采样 {self._total} 路。")
        self._update_buttons()
        self._step()

    def _step(self):
        if not self.scanning:
            return
        if not self.window.online:
            self.stop_monitoring()
            return
        while self._plan and not self._can_sample(self._plan[0][0]):
            self._plan.popleft()
            self._failed += 1
        if not self._plan:
            self.scanning = False
            suffix = f" · 跳过或失败 {self._failed} 路" if self._failed else ""
            self.message.setText(f"已读取 {self._total - self._failed} / {self._total} 路{suffix}")
            self._update_buttons()
            if self.monitor_toggle.isChecked():
                self._timer.start(self.period.value())
            return
        if self._background and not self.window.link.is_idle():
            self._step_timer.start(50)
            return
        pin, attenuation, samples = self._plan.popleft()
        epoch = self._epoch

        def received(reply):
            if epoch != self._epoch or not self.scanning:
                return
            code = reply.get("code", "")
            if code in {"host_timeout", "disconnected", "busy"}:
                self.stop_monitoring()
                self.message.setText(f"采样已停止 · {reply.get('error', code)}")
                return
            if not reply.get("ok"):
                self._failed += 1
                self._errors[pin] = reply.get("error", "ADC 读取失败")
            elif self._attenuations.get(pin, 12) == attenuation:
                self.values[pin] = reply
                self._timestamps[pin] = datetime.now().strftime("%H:%M:%S")
                self._errors.pop(pin, None)
            if pin in self._rows:
                self._paint_row(pin)
            self._step_timer.start(0)

        self.window.link.command("adc.read", received, timeout_ms=1600, background=self._background,
                                 pin=pin, atten=attenuation, samples=samples)
