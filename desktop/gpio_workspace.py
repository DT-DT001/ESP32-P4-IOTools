"""Multi-pin digital control backed by the firmware's GPIO commands."""

from collections import deque

from PySide6.QtCore import QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout,
    QHeaderView, QLabel, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)


GPIO_PINS = tuple(range(55))
MODES = {"in": "数字输入", "out": "推挽输出", "od": "开漏输出"}
PULLS = {"none": "无上拉/下拉", "up": "内部上拉", "down": "内部下拉"}
RESERVED = {
    "ESP-IDF system": "芯片系统功能",
    "UART0 control": "UART0 控制串口",
    "BOOT / auto-reset": "启动 / 自动复位",
    "boot strap": "启动配置",
    "USB Serial/JTAG": "USB 串口 / JTAG",
    "on-board EPD": "板载墨水屏",
}
OUTPUT_MODES = ("out", "od")
SELECT, PIN, OWNER, MODE, LEVEL, TARGET = range(6)
READ_ONLY = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable


class GpioWorkspace(QWidget):
    """Display selected and occupied GPIOs without changing unrelated outputs."""

    open_detail = Signal(int)

    def __init__(self, page):
        super().__init__(page)
        self.window = page.window
        self._busy = False
        self._reading = False
        self._selectable = set()
        self._modes = {}
        self._levels = {}
        self._staged = {}
        self._targets = {}
        self.pin_buttons = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        frame = QFrame()
        frame.setObjectName("card")
        layout.addWidget(frame)
        body = QVBoxLayout(frame)
        body.setContentsMargins(14, 13, 14, 14)
        body.setSpacing(10)

        heading = QLabel("GPIO 引脚列表")
        heading.setObjectName("cardTitle")
        self.scope = QLabel()
        self.scope.setObjectName("small")
        self.filter = self._combo("gpioFilter", "按状态筛选 GPIO", [
            ("全部 GPIO", "all"), ("仅看勾选", "selected"), ("已配置 GPIO", "configured"),
            ("数字输入", "in"), ("数字输出", "output"), ("空闲可用", "free"),
        ])
        header = QHBoxLayout()
        header.addWidget(heading)
        header.addWidget(self.scope)
        header.addStretch()
        header.addWidget(self.filter)
        body.addLayout(header)

        pin_map = QGridLayout()
        pin_map.setHorizontalSpacing(5)
        pin_map.setVerticalSpacing(4)
        for pin in GPIO_PINS:
            tile = self._button(f"{pin:02}", f"gpioTile{pin}", lambda pin=pin: self._toggle_pin(pin))
            tile.setCheckable(True)
            tile.setFixedHeight(23)
            tile.setStyleSheet("""
                QPushButton { min-height: 19px; padding: 0 3px; background: #F3F8FA; color: #36576A; }
                QPushButton[configured="true"] { background: #DDF0E7; color: #0C675C; }
                QPushButton:checked { border: 2px solid #108478; background: #CBEAE0; color: #104F4A; }
                QPushButton:disabled { background: #EFF2F5; color: #80909D; }
            """)
            self.pin_buttons[pin] = tile
            pin_map.addWidget(tile, pin // 11, pin % 11)
        body.addLayout(pin_map)

        self.table = QTableWidget(len(GPIO_PINS), 6)
        self.table.setObjectName("gpioMatrix")
        self.table.setAccessibleName("全部 GPIO，勾选操作，双击进入单路详情")
        self.table.setHorizontalHeaderLabels(["选中", "引脚", "资源状态", "模式", "实测电平", "输出目标"])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setMinimumHeight(182)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(35)
        header_view = self.table.horizontalHeader()
        for column, width in ((SELECT, 47), (PIN, 72), (MODE, 92), (LEVEL, 75), (TARGET, 118)):
            header_view.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            self.table.setColumnWidth(column, width)
        header_view.setSectionResizeMode(OWNER, QHeaderView.ResizeMode.Stretch)

        for pin in GPIO_PINS:
            pick = QTableWidgetItem()
            pick.setCheckState(Qt.CheckState.Unchecked)
            pick.setToolTip(f"选择 GPIO {pin}")
            self.table.setItem(pin, SELECT, pick)
            for column, value in ((PIN, f"GPIO {pin:02}"), (OWNER, ""), (MODE, "—"), (LEVEL, "—")):
                item = QTableWidgetItem(value)
                item.setFlags(READ_ONLY)
                if column in (PIN, LEVEL):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(pin, column, item)
            target = self._combo(f"gpioTarget{pin}", f"GPIO {pin} 输出目标", [
                ("—", None), ("0 · 低", 0), ("1 · 高", 1),
            ])
            target.model().item(0).setEnabled(False)
            target.currentIndexChanged.connect(lambda index, pin=pin: self.staged_level(
                pin, self._targets[pin].itemData(index)))
            self.table.setCellWidget(pin, TARGET, target)
            self._targets[pin] = target
        self.select_configured = self._button("选中已配置", "gpioSelectConfigured", self._select_configured)
        self.clear_selection = self._button("清除勾选", "gpioClearSelection", lambda: self.select_pins([]))
        self.read_button = self._button("读取选中", "gpioReadSelected", self.read_selected)
        self.write_button = self._button("应用电平改动", "gpioWriteSelected", self.write_selected, "primary")
        self.release_button = self._button("释放选中", "gpioReleaseSelected", self.release_selected, "danger")
        actions = QHBoxLayout()
        for widget in (self.select_configured, self.clear_selection, self.read_button, self.release_button):
            actions.addWidget(widget)
        actions.addStretch()
        actions.addWidget(self.write_button)
        body.addLayout(actions)

        self.mode = self._combo("gpioBatchMode", "批量配置模式", [(label, mode) for mode, label in MODES.items()])
        self.pull = self._combo("gpioBatchPull", "批量配置上下拉", [(label, pull) for pull, label in PULLS.items()])
        self.drive = self._combo("gpioBatchDrive", "批量配置驱动等级", [(str(level), level) for level in range(4)])
        self.drive.setCurrentIndex(2)
        self.initial = self._combo("gpioBatchInitial", "新输出的初始电平", [("0 · 低", 0), ("1 · 高", 1)])
        self.apply_button = self._button("配置选中", "gpioApplyConfig", self.configure_selected, "primary")
        config = QGridLayout()
        config.setHorizontalSpacing(8)
        config.setVerticalSpacing(2)
        for index, (caption, widget) in enumerate([
            ("模式", self.mode), ("内部上下拉", self.pull), ("驱动", self.drive), ("新输出电平", self.initial),
        ]):
            title = QLabel(caption)
            title.setObjectName("field")
            title.setBuddy(widget)
            config.addWidget(title, 0, index)
            config.addWidget(widget, 1, index)
        config.addWidget(self.apply_button, 1, 4)
        config.setColumnStretch(1, 1)
        body.addLayout(config)

        footer = QHBoxLayout()
        self.feedback = QLabel("勾选引脚后批量配置或读取。双击引脚进入详情。")
        self.feedback.setObjectName("footerStatus")
        self.feedback.setWordWrap(True)
        footer.addWidget(self.feedback, 1)
        self.monitor = QCheckBox("轮询选中")
        self.monitor.setObjectName("gpioLiveRead")
        self.monitor.setAccessibleName("连续读取选中的已配置 GPIO")
        self.interval = QSpinBox()
        self.interval.setObjectName("gpioPollInterval")
        self.interval.setAccessibleName("GPIO 轮询间隔")
        self.interval.setRange(150, 10000)
        self.interval.setValue(750)
        self.interval.setSuffix(" ms")
        footer.addWidget(self.monitor)
        footer.addWidget(self.interval)
        body.addLayout(footer)
        body.addWidget(self.table, 1)

        self._timer = QTimer(self)
        self._timer.timeout.connect(lambda: self.read_selected(background=True))
        self.monitor.toggled.connect(self._set_monitor)
        self.interval.valueChanged.connect(self._timer.setInterval)
        self.filter.currentIndexChanged.connect(self._apply_filter)
        self.mode.currentIndexChanged.connect(self._update_controls)
        self.table.itemChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(self._detail)
        self.refresh()

    @staticmethod
    def _combo(name, title, options):
        control = QComboBox()
        control.setObjectName(name)
        control.setAccessibleName(title)
        for label, value in options:
            control.addItem(label, value)
        return control

    @staticmethod
    def _button(text, name, action, variant=""):
        control = QPushButton(text)
        control.setObjectName(name)
        control.setProperty("variant", variant)
        control.setCursor(Qt.CursorShape.PointingHandCursor)
        control.clicked.connect(lambda checked=False: action())
        return control

    def pins(self):
        return GPIO_PINS

    def select_pins(self, pins):
        requested = set(pins) & self._selectable
        with QSignalBlocker(self.table):
            for pin in GPIO_PINS:
                state = Qt.CheckState.Checked if pin in requested else Qt.CheckState.Unchecked
                self.table.item(pin, SELECT).setCheckState(state)
        self._apply_filter()

    def _selected(self):
        return [
            pin for pin in GPIO_PINS
            if pin in self._selectable and not self.table.isRowHidden(pin)
            and self.table.item(pin, SELECT).checkState() == Qt.CheckState.Checked
        ]

    def _selected_configured(self):
        return [pin for pin in self._selected() if self._owns_gpio(pin)]

    def _owns_gpio(self, pin):
        return self.window.owners.get(str(pin)) == f"gpio:{pin}"

    def _config(self, pin):
        return self.window.resource_configs.get(f"gpio:{pin}", {})

    def _configured_candidates(self):
        selected_filter = self.filter.currentData() == "selected"
        return [
            pin for pin in GPIO_PINS
            if self._owns_gpio(pin) and (selected_filter or not self.table.isRowHidden(pin))
        ]

    def _select_configured(self):
        self.select_pins(self._configured_candidates())

    def _selection_changed(self, item):
        if item.column() == SELECT:
            if self.filter.currentData() == "selected":
                self._apply_filter()
            else:
                self._update_controls()

    def _toggle_pin(self, pin):
        picked = self.pin_buttons[pin].isChecked()
        if self.table.isRowHidden(pin) and self.filter.currentData() != "selected":
            self.filter.setCurrentIndex(self.filter.findData("all"))
        self.table.item(pin, SELECT).setCheckState(Qt.CheckState.Checked if picked else Qt.CheckState.Unchecked)
        if not self.table.isRowHidden(pin):
            self.table.scrollToItem(self.table.item(pin, PIN), QAbstractItemView.ScrollHint.EnsureVisible)

    def _detail(self, pin, column):
        if pin in self._selectable and column != SELECT:
            self.open_detail.emit(pin)

    def _set_feedback(self, message, *, error=False):
        self.feedback.setText(message)
        if self.feedback.property("error") != error:
            self.feedback.setProperty("error", error)
            self.feedback.style().unpolish(self.feedback)
            self.feedback.style().polish(self.feedback)

    def refresh(self):
        available = set(self.window.caps["pins"]) if self.window.online else set()
        reserved = set(self.window.caps["reserved"])
        owned = {pin for pin in GPIO_PINS if self._owns_gpio(pin)}
        self._selectable = {pin for pin in available if pin in owned or str(pin) not in self.window.owners}
        open_drain = bool(self.window.limits.get("gpio_drive"))
        self.mode.model().item(self.mode.findData("od")).setEnabled(open_drain)
        if not open_drain and self.mode.currentData() == "od":
            self.mode.setCurrentIndex(self.mode.findData("in"))

        if not self.window.online:
            self.monitor.setChecked(False)
        with QSignalBlocker(self.table):
            for pin in GPIO_PINS:
                owner = self.window.owners.get(str(pin))
                configured = pin in owned
                config = self._config(pin) if configured else {}
                mode = config.get("mode")
                if self._modes.get(pin) != mode or not configured:
                    self._levels.pop(pin, None)
                    self._staged.pop(pin, None)
                self._modes[pin] = mode

                if not self.window.online:
                    status = "待连接"
                elif pin in reserved:
                    reason = self.window.reserved_reasons.get(str(pin), "")
                    status = "保留" + (f" · {RESERVED.get(reason, reason)}" if reason else "")
                elif owner and not configured:
                    status = f"已占用 · {owner}"
                elif configured:
                    status = "已配置"
                elif pin in available:
                    status = "空闲"
                else:
                    status = "不可用"
                owner_item = self.table.item(pin, OWNER)
                owner_item.setText(status)
                owner_item.setToolTip(status)
                owner_item.setForeground(QColor("#087467" if configured else "#5B7082"))
                tile = self.pin_buttons[pin]
                tile.setAccessibleName(f"GPIO {pin}，{status}")
                tile.setToolTip(f"GPIO {pin:02} · {status}")
                if tile.property("configured") != configured:
                    tile.setProperty("configured", configured)
                    tile.style().unpolish(tile)
                    tile.style().polish(tile)

                mode_item = self.table.item(pin, MODE)
                mode_item.setText(MODES.get(mode, "GPIO" if configured else "—"))
                mode_item.setToolTip(PULLS.get(config.get("pull", "none"), "") if configured else "")
                self._display_level(pin)

                selection = self.table.item(pin, SELECT)
                if pin in self._selectable:
                    selection.setFlags(READ_ONLY | Qt.ItemFlag.ItemIsUserCheckable)
                else:
                    selection.setCheckState(Qt.CheckState.Unchecked)
                    selection.setFlags(Qt.ItemFlag.ItemIsSelectable)

                target = self._targets[pin]
                output = mode in OUTPUT_MODES
                target.setItemText(2, "1 · 释放" if mode == "od" else "1 · 高")
                value = self._staged.get(pin, config.get("output_level", config.get("level", 0))) if output else None
                with QSignalBlocker(target):
                    target.setCurrentIndex(target.findData(value))
                self._mark_target(pin)
        self._apply_filter()

    def _apply_filter(self):
        choice = self.filter.currentData()
        for pin in GPIO_PINS:
            owned = self._owns_gpio(pin)
            matches = (
                choice == "all"
                or (choice == "selected" and self.table.item(pin, SELECT).checkState() == Qt.CheckState.Checked)
                or (choice == "configured" and owned)
                or (choice == "in" and self._modes.get(pin) == "in")
                or (choice == "output" and self._modes.get(pin) in OUTPUT_MODES)
                or (choice == "free" and pin in self._selectable and not owned)
            )
            self.table.setRowHidden(pin, not matches)
        self._update_controls()

    def _update_controls(self):
        selected = self._selected()
        configured = self._selected_configured()
        interactive = self.window.online and not self._busy
        changed = sum(pin in self._staged and self._modes.get(pin) in OUTPUT_MODES for pin in configured)
        self.scope.setText(f"当前勾选 {len(selected)} 路" + (f" · {changed} 路待写入" if changed else ""))
        self.select_configured.setEnabled(interactive and bool(self._configured_candidates()))
        self.clear_selection.setEnabled(interactive and any(self.table.item(pin, SELECT).checkState()
                                                             == Qt.CheckState.Checked for pin in GPIO_PINS))
        self.read_button.setEnabled(interactive and bool(configured) and not self._reading)
        self.write_button.setEnabled(interactive and changed > 0)
        self.release_button.setEnabled(interactive and bool(configured))
        self.apply_button.setEnabled(interactive and bool(selected))
        self.mode.setEnabled(interactive)
        self.pull.setEnabled(interactive)
        output = self.mode.currentData() in OUTPUT_MODES
        self.initial.setEnabled(interactive and output)
        self.drive.setEnabled(interactive and output and bool(self.window.limits.get("gpio_drive")))
        self.monitor.setEnabled(self.window.online and bool(configured))
        self.interval.setEnabled(self.monitor.isEnabled())
        if not self.monitor.isEnabled() and self.monitor.isChecked():
            self.monitor.setChecked(False)
        for pin, target in self._targets.items():
            target.setEnabled(interactive and self._modes.get(pin) in OUTPUT_MODES)
            tile = self.pin_buttons[pin]
            tile.setEnabled(interactive and pin in self._selectable)
            tile.setChecked(self.table.item(pin, SELECT).checkState() == Qt.CheckState.Checked)

    def _display_level(self, pin):
        level = self._levels.get(pin)
        item = self.table.item(pin, LEVEL)
        item.setText("1 · 高" if level == 1 else "0 · 低" if level == 0 else "—")
        item.setForeground(QColor("#087467" if level == 1 else "#4E6474"))

    def _mark_target(self, pin):
        target = self._targets[pin]
        changed = pin in self._staged
        if target.property("staged") != changed:
            target.setProperty("staged", changed)
            target.setStyleSheet("QComboBox { border-color: #198477; background: #E5F6EF; }" if changed else "")
        target.setToolTip("待写入" if changed else "编辑后点“应用电平改动”")

    def staged_level(self, pin, value):
        if pin not in self._selectable or self._modes.get(pin) not in OUTPUT_MODES or value not in (0, 1):
            return
        config = self._config(pin)
        committed = config.get("output_level", config.get("level", 0))
        if value == committed:
            self._staged.pop(pin, None)
        else:
            self._staged[pin] = value
            self.table.item(pin, SELECT).setCheckState(Qt.CheckState.Checked)
        target = self._targets[pin]
        with QSignalBlocker(target):
            target.setCurrentIndex(target.findData(value))
        self._mark_target(pin)
        self._update_controls()

    def _record_levels(self, result):
        for item in result:
            pin = item["pin"]
            if self._owns_gpio(pin):
                self._levels[pin] = item["level"]
                self._display_level(pin)

    def _run_each(self, command, operations, summary, *, mutation=False, on_success=None):
        pending = deque(operations)
        total = len(pending)
        errors = []
        succeeded = 0
        session = self.window.attempts
        self._busy = True
        self._update_controls()

        def finish():
            self._busy = False
            if self.window.online and session == self.window.attempts:
                if mutation:
                    self.window.read_state()
                suffix = f"；{errors[0]}" if errors else ""
                self._set_feedback(f"{summary} {succeeded}/{total} 路{suffix}", error=bool(errors))
            self._update_controls()

        def submit():
            if not pending or not self.window.online or self.window.attempts != session:
                finish()
                return
            pin, fields = pending.popleft()

            def completed(reply):
                nonlocal succeeded
                if reply.get("ok"):
                    succeeded += 1
                    if on_success:
                        on_success(pin, reply)
                elif reply.get("code") == "disconnected":
                    finish()
                    return
                else:
                    errors.append(f"GPIO {pin}：{reply.get('error', '命令失败')}")
                QTimer.singleShot(0, self, submit)

            self.window.send(command, completed, quiet=True, **fields)

        submit()

    def configure_selected(self):
        selected = self._selected()
        if self._busy or not selected or not self.window.online:
            return
        mode = self.mode.currentData()
        pull = self.pull.currentData()
        supported_drive = bool(self.window.limits.get("gpio_drive"))
        operations = []
        for pin in selected:
            fields = {"pin": pin, "mode": mode, "pull": pull}
            if mode in OUTPUT_MODES:
                current = self._config(pin)
                fields["level"] = current.get("output_level", current.get("level", 0)) if (
                    self._modes.get(pin) in OUTPUT_MODES
                ) else self.initial.currentData()
                if supported_drive:
                    fields["drive"] = self.drive.currentData()
            operations.append((pin, fields))
        self._run_each("gpio.config", operations, "已配置", mutation=True)

    def release_selected(self):
        pins = self._selected_configured()
        if self._busy or not pins or not self.window.online:
            return
        self._run_each("release", [(pin, {"owner": f"gpio:{pin}"}) for pin in pins], "已释放", mutation=True)

    def read_selected(self, *, background=False):
        pins = self._selected_configured()
        if self._busy or self._reading or not pins or not self.window.online:
            return
        if background and (not self.isVisible() or not self.window.link.is_idle()):
            return
        batch = bool(self.window.limits.get("gpio_batch"))
        if not batch and len(pins) > 1:
            if background:
                return
            self._run_each("gpio.read", [(pin, {"pin": pin}) for pin in pins], "已读取",
                           on_success=lambda pin, reply: self._record_levels([{"pin": pin, "level": reply["level"]}]))
            return
        session = self.window.attempts
        self._reading = True
        self._update_controls()

        def completed(reply):
            self._reading = False
            if self.window.online and self.window.attempts == session:
                if reply.get("ok"):
                    self._record_levels(reply.get("levels", []) if batch else [{"pin": pins[0], "level": reply["level"]}])
                    if not background:
                        self._set_feedback(f"已读取 {len(pins)} 路 GPIO")
                elif reply.get("code") != "disconnected":
                    self._set_feedback(reply.get("error", "读取失败"), error=True)
                    if background:
                        self.monitor.setChecked(False)
                        self.window.read_state()
            self._update_controls()

        fields = {"pins": pins} if batch else {"pin": pins[0]}
        self.window.send("gpio.read_many" if batch else "gpio.read", completed, quiet=background,
                         background=background, **fields)

    def write_selected(self):
        changes = [
            {"pin": pin, "level": self._staged[pin]} for pin in self._selected_configured()
            if pin in self._staged and self._modes.get(pin) in OUTPUT_MODES
        ]
        if self._busy or not changes or not self.window.online:
            return

        def record(item):
            self._staged.pop(item["pin"], None)
            self._mark_target(item["pin"])
            self._record_levels([item])

        if not self.window.limits.get("gpio_batch"):
            self._run_each("gpio.write", [(item["pin"], item) for item in changes], "已写入", mutation=True,
                           on_success=lambda pin, reply: record({"pin": pin, "level": reply["level"]}))
            return
        session = self.window.attempts
        self._busy = True
        self._update_controls()

        def completed(reply):
            self._busy = False
            if self.window.online and self.window.attempts == session:
                if reply.get("ok"):
                    for item in reply.get("levels", []):
                        record(item)
                    self._set_feedback(f"已写入 {len(changes)} 路 GPIO")
                elif reply.get("code") != "disconnected":
                    self._set_feedback(reply.get("error", "写入失败"), error=True)
                self.window.read_state()
            self._update_controls()

        self.window.send("gpio.write_many", completed, levels=changes)

    def _set_monitor(self, enabled):
        if enabled:
            self._timer.start(self.interval.value())
            self.read_selected(background=True)
        else:
            self._timer.stop()

    def hideEvent(self, event):
        self.monitor.setChecked(False)
        super().hideEvent(event)
