"""Multi-channel LEDC and MCPWM controls for protocol v1."""

from collections import Counter
from dataclasses import dataclass

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)


ENGINES = {"ledc": 8, "mcpwm": 12}
ALL_PINS = range(55)
UNASSIGNED = -1


@dataclass
class PwmRow:
    engine: str
    channel: int
    selected: QCheckBox
    pin: QComboBox
    frequency: QSpinBox
    bits: QSpinBox
    duty: QDoubleSpinBox
    status: QLabel
    measurement: QLabel
    active: dict | None = None
    pin_choices: tuple = ()
    dirty: bool = False
    error: str = ""

    @property
    def owner(self):
        return f"{self.engine}:{self.channel}"

    @property
    def title(self):
        return f"{self.engine.upper()} {self.channel}"

    @property
    def protocol_duty(self):
        return round(self.duty.value() * 100)


class PwmWorkspace(QFrame):
    """Keep all settings visible, and submit at most one command at a time."""

    operation_finished = Signal(str, int, int)

    def __init__(self, window, open_detail, parent=None):
        super().__init__(parent)
        self.window = window
        self.open_detail = open_detail
        self.rows = {}
        self._busy = False
        self._boot = None
        self.setObjectName("card")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(9)
        summary = QHBoxLayout()
        title = QLabel("通道与引脚")
        title.setObjectName("cardTitle")
        summary.addWidget(title)
        self.summary = QLabel()
        self.summary.setObjectName("small")
        summary.addWidget(self.summary)
        summary.addStretch()
        self.filter = QComboBox()
        self.filter.setAccessibleName("PWM 通道筛选")
        self.filter.setToolTip("批量操作只处理当前筛选下勾选的通道。")
        for caption, value in [("全部通道", "all"), ("运行中", "active"), ("仅看勾选", "selected")]:
            self.filter.addItem(caption, value)
        self.filter.currentIndexChanged.connect(self._update_toolbar)
        summary.addWidget(self.filter)
        self.select_running_button = self._button("选择运行中", self.select_running)
        summary.addWidget(self.select_running_button)
        self.clear_button = self._button("清除选择", self.clear_selection)
        summary.addWidget(self.clear_button)
        layout.addLayout(summary)

        self.grid = QTableWidget(sum(ENGINES.values()), 8)
        self.grid.setObjectName("pwmChannelTable")
        self.grid.setHorizontalHeaderLabels(
            ["选", "通道", "状态", "输出 GPIO", "设定频率 Hz", "位宽", "占空比", "实测"]
        )
        self.grid.verticalHeader().hide()
        self.grid.verticalHeader().setDefaultSectionSize(33)
        self.grid.setMinimumHeight(380)
        self.grid.setAlternatingRowColors(True)
        self.grid.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.grid.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.grid.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.grid.horizontalHeader()
        header.setMinimumSectionSize(26)
        for column, width in {0: 32, 1: 86, 2: 80, 4: 102, 5: 54, 6: 82, 7: 129}.items():
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            self.grid.setColumnWidth(column, width)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.grid.cellDoubleClicked.connect(lambda index, _column: self._open_row(index))
        layout.addWidget(self.grid)

        index = 0
        for engine, channels in ENGINES.items():
            for channel in range(channels):
                self._add_row(index, engine, channel)
                index += 1

        actions = QHBoxLayout()
        self.apply_button = self._button("应用所选", self.apply_selected, "primary")
        self.measure_button = self._button("测量所选", self.measure_selected)
        self.measure_button.setToolTip("依次测量选中的运行通道。高频可能只有频率读数。")
        self.release_button = self._button("释放所选", self.release_selected, "danger")
        self.release_button.setToolTip("停止选中的运行通道，其他输出保持原配置。")
        for action in (self.apply_button, self.measure_button, self.release_button):
            actions.addWidget(action)
        actions.addStretch()
        self.detail_button = self._button("单路详情", lambda: self._open_row(self.grid.currentRow()))
        actions.addWidget(self.detail_button)
        layout.addLayout(actions)
        self.feedback = QLabel("修改参数会选中通道。运行中可直接调占空比，更换引脚或频率需先释放。")
        self.feedback.setObjectName("small")
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        self.grid.currentCellChanged.connect(lambda *_: self._update_toolbar())
        self.grid.setCurrentCell(0, 1)
        self.refresh()

    @staticmethod
    def _button(text, action, variant=""):
        button = QPushButton(text)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setProperty("variant", variant)
        button.clicked.connect(action)
        return button

    def _add_row(self, index, engine, channel):
        selected = QCheckBox()
        cell = QWidget()
        holder = QHBoxLayout(cell)
        holder.setContentsMargins(0, 0, 0, 0)
        holder.addWidget(selected, alignment=Qt.AlignmentFlag.AlignCenter)
        pin = QComboBox()
        pin.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        pin.setMinimumContentsLength(7)
        pin.setMaxVisibleItems(14)
        frequency = QSpinBox()
        frequency.setRange(1 if engine == "ledc" else 3, 40000000 if engine == "ledc" else 5000000)
        frequency.setValue(1000)
        bits = QSpinBox()
        bits.setRange(1, 20)
        bits.setValue(12)
        duty = QDoubleSpinBox()
        duty.setRange(0, 100)
        duty.setDecimals(2)
        duty.setValue(50)
        duty.setSuffix(" %")
        status = QLabel()
        measurement = QLabel("—")

        line = PwmRow(engine, channel, selected, pin, frequency, bits, duty, status, measurement)
        self.rows[(engine, channel)] = line
        name = QTableWidgetItem(line.title)
        name.setForeground(QColor("#176C66" if engine == "ledc" else "#42577E"))
        name.setToolTip("双击打开单路详情")
        self.grid.setItem(index, 1, name)
        widgets = {
            0: cell, 2: status, 3: pin, 4: frequency,
            5: bits if engine == "ledc" else QLabel("—"), 6: duty, 7: measurement,
        }
        for column, widget in widgets.items():
            self.grid.setCellWidget(index, column, widget)
        for widget, caption in [(selected, "选择"), (pin, "输出 GPIO"), (frequency, "频率"),
                                (bits, "LEDC 位宽"), (duty, "占空比")]:
            widget.setAccessibleName(f"{line.title} {caption}")
        for spin in (frequency, bits, duty):
            spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
            spin.setKeyboardTracking(False)
        pin.currentIndexChanged.connect(lambda _value, row=line: self._edited(row))
        for spin in (frequency, bits, duty):
            spin.valueChanged.connect(lambda _value, row=line: self._edited(row))
        selected.toggled.connect(lambda checked: self._selection_changed(index, checked))

    def _selection_changed(self, index, checked):
        if checked:
            self.grid.setCurrentCell(index, 1)
        self._update_toolbar()

    def _open_row(self, index):
        if not self._busy and 0 <= index < len(self.rows) and not self.grid.isRowHidden(index):
            row = list(self.rows.values())[index]
            self.open_detail(row.owner)

    def _supported(self, row):
        return row.channel in self.window.caps.get(f"{row.engine}_channels", ())

    def _edited(self, row):
        row.dirty = True
        row.error = ""
        row.selected.setChecked(True)
        self._render_row(row)
        self._update_toolbar()

    def _refresh_pin_list(self, row, occupied, allowed):
        choice = row.pin.currentData()
        if row.active and "pin" in row.active:
            choice = row.active["pin"]
        pin_choices = [("选择 GPIO", UNASSIGNED, True, "")]
        for pin in ALL_PINS:
            owner = occupied.get(pin, "")
            usable = pin in allowed and (not owner or owner == row.owner)
            reason = self.window.reserved_reasons.get(str(pin), "") if pin not in allowed else owner
            tail = " · 保留" if pin not in allowed else (" · 已占用" if owner and owner != row.owner else "")
            pin_choices.append((f"GPIO {pin:02d}{tail}", pin, usable, reason))
        pin_choices = tuple(pin_choices)
        with QSignalBlocker(row.pin):
            if pin_choices != row.pin_choices:
                row.pin_choices = pin_choices
                row.pin.clear()
                for title, value, enable, reason in pin_choices:
                    row.pin.addItem(title, value)
                    item = row.pin.model().item(row.pin.count() - 1)
                    item.setEnabled(enable)
                    item.setToolTip(reason)
            index = row.pin.findData(choice)
            row.pin.setCurrentIndex(max(0, index))

    @staticmethod
    def _duty_percent(config):
        if config.get("period_ticks") and "duty_ticks" in config:
            return config["duty_ticks"] * 100 / config["period_ticks"]
        if "actual_duty" in config:
            return config["actual_duty"] / 100
        return config.get("duty", 5000) / 100

    def refresh(self):
        boot = (self.window.attempts, self.window.device.get("boot_id")) if self.window.online else None
        occupied = {int(pin): owner for pin, owner in self.window.owners.items()}
        assigned = {owner: pin for pin, owner in occupied.items()}
        allowed = set(self.window.caps.get("pins", ()))
        for row in self.rows.values():
            config = ({**self.window.resource_configs.get(row.owner, {}), "pin": assigned[row.owner]}
                      if row.owner in assigned and self.window.online else None)
            if row.active != config or self._boot != boot:
                row.measurement.setText("—")
                row.measurement.setToolTip("")
            row.active = config
            self._refresh_pin_list(row, occupied, allowed)
            with QSignalBlocker(row.frequency), QSignalBlocker(row.bits), QSignalBlocker(row.duty):
                row.frequency.setMaximum(self.window.limits.get(f"{row.engine}_max_hz", 5000000))
                row.bits.setMaximum(self.window.limits.get("ledc_max_bits", 20))
                if config:
                    row.frequency.setValue(round(config.get("hz", row.frequency.value())))
                    row.bits.setValue(config.get("bits", row.bits.value()))
                    if not row.dirty:
                        row.duty.setValue(self._duty_percent(config))
            self._render_row(row)
        self._boot = boot
        self._update_toolbar()

    def _render_row(self, row):
        supported = self._supported(row)
        active = row.active is not None
        editable = self.window.online and not self._busy and supported
        row.selected.setEnabled(editable)
        row.pin.setEnabled(editable and not active)
        row.frequency.setEnabled(editable and not active)
        row.bits.setEnabled(editable and not active)
        row.duty.setEnabled(editable)
        if row.error:
            state = "执行失败"
            detail = row.error
        elif not self.window.online:
            state, detail = "未连接", "连接开发板后可操作通道"
        elif not supported:
            state, detail = "不可用", "开发板未提供此通道"
        elif active:
            state = "待写入" if row.dirty else "运行中"
            actual_hz = row.active.get("actual_hz", row.active.get("hz"))
            frequency = f" · {actual_hz:,.2f} Hz" if actual_hz is not None else ""
            detail = (f"GPIO {row.active.get('pin')} · {row.owner}{frequency}"
                      f" · 当前占空比 {self._duty_percent(row.active):.2f}%")
        elif row.dirty:
            state, detail = "待应用", "参数将在应用后发送至开发板"
        else:
            state, detail = "未配置", "选择 GPIO 和参数后可启用通道"
        row.status.setText(state)
        row.status.setToolTip(detail)
        row.status.setStyleSheet(
            "color: #A03E37;" if row.error else "color: #087C73;" if active else "color: #617485;"
        )

    def _selected(self):
        return [row for index, row in enumerate(self.rows.values())
                if row.selected.isChecked() and self._supported(row) and not self.grid.isRowHidden(index)]

    def _filter_rows(self):
        mode = self.filter.currentData()
        visible = []
        with QSignalBlocker(self.grid):
            for index, row in enumerate(self.rows.values()):
                show = mode == "all" or (mode == "active" and row.active is not None) or (
                    mode == "selected" and row.selected.isChecked()
                )
                self.grid.setRowHidden(index, not show)
                if show:
                    visible.append(index)
            if self.grid.currentRow() not in visible:
                if visible:
                    self.grid.setCurrentCell(visible[0], 1)
                else:
                    self.grid.setCurrentCell(-1, -1)

    def _update_toolbar(self, *_):
        self._filter_rows()
        selected = self._selected()
        checked = sum(row.selected.isChecked() for row in self.rows.values())
        active = sum(row.active is not None for row in self.rows.values())
        dirty = sum(row.dirty for row in self.rows.values())
        self.summary.setText(f"{active} 路运行 · {len(selected)} 路选中 · {dirty} 路有更改")
        hidden = checked - len(selected)
        self.summary.setToolTip(f"有 {hidden} 路勾选通道未出现在当前操作范围。" if hidden else "")
        enabled = self.window.online and not self._busy
        has_active = any(row.active is not None for row in selected)
        self.apply_button.setEnabled(enabled and bool(selected))
        self.measure_button.setEnabled(enabled and has_active)
        self.release_button.setEnabled(enabled and has_active)
        self.select_running_button.setEnabled(enabled and bool(active))
        self.clear_button.setEnabled(not self._busy and bool(checked))
        self.detail_button.setEnabled(self.grid.currentRow() >= 0 and not self._busy)

    def select_running(self):
        for row in self.rows.values():
            with QSignalBlocker(row.selected):
                row.selected.setChecked(row.active is not None)
        self._update_toolbar()

    def clear_selection(self):
        for row in self.rows.values():
            with QSignalBlocker(row.selected):
                row.selected.setChecked(False)
        self._update_toolbar()

    def _show_feedback(self, message, *, error=False):
        self.feedback.setText(message)
        self.feedback.setStyleSheet("color: #A03E37;" if error else "")
        self.window.status(message, error=error)

    def _validate_timers(self, starts):
        active = [row for row in self.rows.values() if row.active is not None]
        ledc = {(row.active.get("hz"), row.active.get("bits")) for row in active if row.engine == "ledc"}
        ledc.update((fields["hz"], fields["bits"]) for row, fields in starts if row.engine == "ledc")
        if all(None not in entry for entry in ledc) and len(ledc) > 4:
            return "LEDC 只有 4 个定时器。请让部分通道使用相同频率和位宽，或先释放通道。"

        running = [row.active for row in active if row.engine == "mcpwm"]
        timers = {}
        for config in running:
            if "timer" not in config or "hz" not in config:
                return ""
            timer = timers.setdefault(config["timer"], [config["hz"], 0])
            timer[1] += 1
        for row, fields in starts:
            if row.engine != "mcpwm":
                continue
            hz = fields["hz"]
            bank = next((timer for timer in timers.values() if timer[0] == hz and timer[1] < 2), None)
            if bank is not None:
                bank[1] += 1
            elif len(timers) < 6:
                timers[next(index for index in range(6) if index not in timers)] = [hz, 1]
            else:
                return "MCPWM 只有 6 个定时器。同频通道可共用定时器，或先释放通道。"
        return ""

    def apply_selected(self):
        if not self.window.online or self._busy:
            return
        selected = self._selected()
        if not selected:
            return
        starts = []
        commands = []
        errors = []
        for row in selected:
            row.error = ""
            fields = {"engine": row.engine, "channel": row.channel, "duty": row.protocol_duty}
            if row.active is not None:
                shown = round(self._duty_percent(row.active) * 100)
                if row.dirty and shown != row.protocol_duty:
                    commands.append((row, "pwm.write", fields))
                else:
                    row.dirty = False
                continue
            pin = row.pin.currentData()
            owner = self.window.owners.get(str(pin))
            hz = row.frequency.value()
            bits = row.bits.value()
            if pin not in self.window.caps.get("pins", ()):
                row.error = "请选择可用 GPIO。"
            elif owner:
                row.error = f"GPIO {pin} 已被 {owner} 占用。"
            elif row.engine == "ledc":
                denominator = hz * (1 << bits)
                divider = (80000000 * 256 + denominator // 2) // denominator
                if not 256 <= divider <= 0x3FFFF:
                    row.error = "频率和位宽组合超出 LEDC 分频范围。"
            if row.error:
                errors.append(row)
                continue
            fields.update(pin=pin, hz=hz)
            if row.engine == "ledc":
                fields["bits"] = bits
            starts.append((row, fields))
            commands.append((row, "pwm.config", fields))
        counts = Counter(fields["pin"] for _row, fields in starts)
        for row, fields in starts:
            if counts[fields["pin"]] > 1:
                row.error = f"所选通道重复使用 GPIO {fields['pin']}。"
                errors.append(row)
        if errors:
            for row in selected:
                self._render_row(row)
            self._invalid_apply(errors, f"{errors[0].title} · {errors[0].error}")
            return
        problem = self._validate_timers(starts)
        if problem:
            self._invalid_apply(selected, problem)
            return
        if commands:
            self._run("apply", commands)
        else:
            for row in selected:
                self._render_row(row)
            self._update_toolbar()
            self._show_feedback("所选运行通道的占空比没有更改。")
            self.operation_finished.emit("apply", 0, 0)

    def _invalid_apply(self, rows, problem):
        for row in rows:
            row.error = row.error or problem
            self._render_row(row)
        self._show_feedback(problem + " 本批配置未发送。", error=True)
        self.operation_finished.emit("apply", 0, len(rows))

    def measure_selected(self):
        active = [row for row in self._selected() if row.active is not None]
        commands = [(row, "pwm.measure", {"engine": row.engine, "channel": row.channel, "timeout": 600})
                    for row in active]
        self._run("measure", commands)

    def release_selected(self):
        active = [row for row in self._selected() if row.active is not None]
        self._run("release", [(row, "release", {"owner": row.owner}) for row in active])

    @staticmethod
    def _frequency_text(hz):
        if hz >= 1000000:
            return f"{hz / 1000000:.3f} MHz"
        if hz >= 1000:
            return f"{hz / 1000:.3f} kHz"
        return f"{hz:,.1f} Hz"

    def _run(self, operation, commands):
        if self._busy or not self.window.online or not commands:
            return
        self._busy = True
        successes = 0
        failures = 0
        completed = 0
        total = len(commands)
        boot = self._boot
        label = {"apply": "应用", "measure": "测量", "release": "释放"}[operation]
        for row, _command, _fields in commands:
            row.error = ""
        for row in self.rows.values():
            self._render_row(row)
        self._update_toolbar()

        def next_command():
            nonlocal failures
            if not self.window.online or boot != self._boot:
                failures += total - completed
            elif completed < total:
                row, command, fields = commands[completed]
                self.feedback.setText(f"{label}中 {completed + 1}/{total} · {row.title}")
                self.window.send(command, lambda reply: handle(row, reply), quiet=True, **fields)
                return
            self._busy = False
            for row in self.rows.values():
                self._render_row(row)
            self._update_toolbar()
            if operation != "measure" and self.window.online:
                self.window.read_state()
            if failures:
                reason = next((row.error for row, _cmd, _fields in commands if row.error), "设备已断开")
                self._show_feedback(f"{label}成功 {successes} 路，失败 {failures} 路。{reason}", error=True)
            else:
                self._show_feedback(f"已{label} {successes} 路。")
            self.operation_finished.emit(operation, successes, failures)

        def handle(row, reply):
            nonlocal successes, failures, completed
            completed += 1
            if reply.get("ok"):
                successes += 1
                if operation == "measure":
                    hz = reply["measured_hz"]
                    duty = f" · {reply['measured_duty'] / 100:.1f}%" if "measured_duty" in reply else ""
                    row.measurement.setText(f"{self._frequency_text(hz)}{duty}")
                    row.measurement.setToolTip(f"{hz:,.3f} Hz{duty}")
                else:
                    row.dirty = False
                    row.measurement.setText("—")
                    row.measurement.setToolTip("")
            else:
                failures += 1
                row.error = reply.get("error", "设备未响应。")
                if operation == "measure":
                    row.measurement.setText("—")
                    row.measurement.setToolTip(row.error)
            self._render_row(row)
            if completed == total:
                next_command()
            else:
                QTimer.singleShot(0, self, next_command)

        next_command()
