"""Exercise the Qt application and its serial connection against the flashed ESP32-P4."""

import argparse
import json
import os
import sys
from pathlib import Path
from time import monotonic


def require(condition, detail):
    if not condition:
        raise AssertionError(str(detail))


def select(widget, data):
    index = widget.findData(data)
    require(index >= 0, f"Value {data!r} missing from {widget.accessibleName()!r}")
    widget.setCurrentIndex(index)


class GuiSmoke:
    def __init__(self, window, qt_test, preview):
        self.window = window
        self.link = window.link
        self.qt_test = qt_test
        self.preview = preview
        self.ports = window.caps
        self.pins = []

    def wait(self, predicate, timeout=5, detail="Expected Qt event was not delivered"):
        deadline = monotonic() + timeout
        while not predicate() and monotonic() < deadline:
            self.qt_test.qWait(5)
        require(predicate(), detail)

    def command(self, name, trigger=None, *, reject=False, **fields):
        result = []

        def record(command, response):
            if command == name:
                result.append(response)

        self.link.requestFinished.connect(record)
        try:
            if trigger is None:
                self.link.command(name, **fields)
            else:
                trigger()
            self.wait(lambda: result, timeout=10, detail=f"No response for {name}")
            require(result[0].get("ok") is (not reject), f"{name}: {result[0]}")
            return result[0]
        finally:
            self.link.requestFinished.disconnect(record)

    def click(self, page, text, cmd, *, reject=False):
        widget = next((widget for widget in page.actions if widget.text() == text), None)
        require(widget is not None and widget.isEnabled() and widget.isVisible(), f"Action {text!r} is unavailable")
        return self.command(cmd, widget.click, reject=reject)

    def page(self, name, *, detail=True):
        self.window.nav[name].click()
        page = self.window.pages[name]
        require(page.isVisible(), f"Page {name} did not open")
        if detail and name in {"gpio", "adc", "pwm"}:
            page.show_detail()
        return page

    def qualify(self, *, analog_channels=1):
        self.command("reset")
        for pin in self.ports["pins"]:
            readings = []
            for pull in ("down", "up"):
                self.command("gpio.config", pin=pin, mode="in", pull=pull)
                readings.append(self.command("gpio.read", pin=pin)["level"])
                self.command("release", owner=f"gpio:{pin}")
            if readings == [0, 1]:
                self.pins.append(pin)
            if len(self.pins) >= 8 and len(set(self.pins) & set(self.ports["adc_pins"])) >= analog_channels:
                break
        require(len(self.pins) >= 8, f"Only {len(self.pins)} GPIOs responded to both pulls")
        require(len(set(self.pins) & set(self.ports["adc_pins"])) >= analog_channels,
                f"Need {analog_channels} qualified ADC GPIOs")

    def overview(self):
        page = self.page("overview")
        require(page.metrics[0].text() == str(len(self.ports["pins"])), "Available GPIO count")
        require(page.metrics[2].text() == str(len(self.ports["reserved"])), "Reserved GPIO count")
        for pin in self.ports["reserved"]:
            require(not page.pin_buttons[pin].isEnabled(), f"Reserved GPIO {pin} allowed")
        pin = self.pins[0]
        page.pin_buttons[pin].click()
        require(self.window.pages["gpio"].gpio.currentData() == pin and self.window.pages["gpio"].isVisible(),
                "GPIO map did not open the selected pin")

    def gpio(self):
        page = self.page("gpio")
        page.ops.setCurrentIndex(0)
        pin = self.pins[0]
        select(page.gpio, pin)
        select(page.mode, "in")
        select(page.pull, "up")
        self.click(page, "应用配置", "gpio.config")
        require(self.click(page, "读一次", "gpio.read")["level"] == 1, "GPIO pull-up")
        select(page.mode, "out")
        select(page.pull, "none")
        self.click(page, "应用配置", "gpio.config")
        self.click(page, "置高", "gpio.write")
        require(self.click(page, "读一次", "gpio.read")["level"] == 1, "GPIO high readback")
        self.click(page, "置低", "gpio.write")
        require(self.click(page, "读一次", "gpio.read")["level"] == 0, "GPIO low readback")
        self.wait(lambda: str(pin) in self.window.owners)
        overview = self.page("overview")
        select(overview.owner, f"gpio:{pin}")
        if self.preview:
            self.preview.parent.mkdir(parents=True, exist_ok=True)
            require(self.window.grab().save(str(self.preview)), f"Could not save {self.preview}")
        self.click(overview, "释放所选资源", "release")
        self.wait(lambda: str(pin) not in self.window.owners)

    def adc(self):
        page = self.page("adc")
        page.ops.setCurrentIndex(0)
        page.samples.setValue(1)
        candidates = set(self.pins) & set(self.ports["adc_pins"])
        require(candidates, "No qualified ADC input")
        select(page.adc, min(candidates))
        select(page.atten, 12)
        page.clear()
        response = self.click(page, "采样一次", "adc.read")
        require(response["raw"] >= 0 and list(page.plot.values) == [response["raw"]], response)

    def pwm(self, engine):
        page = self.page("pwm")
        select(page.engine, engine)
        select(page.channel, 0)
        select(page.pin_output, self.pins[0])
        page.frequency.setValue(1000)
        page.resolution.setValue(12)
        select(page.duty_mode, "percent")
        page.duty.setValue(25)
        self.click(page, "应用配置", "pwm.config")
        response = self.click(page, "测量当前通道", "pwm.measure")
        require(abs(response["measured_hz"] - 1000) < 25 and abs(response["measured_duty"] - 2500) < 75, response)
        require("Hz" in page.measured.text(), "PWM result was not shown")
        self.click(page, "100%", "pwm.write")
        response = self.click(page, "测量当前通道", "pwm.measure")
        require(response["level"] == 1, response)
        self.click(page, "释放通道", "release")

    def i2c(self):
        page = self.page("i2c")
        select(page.selector, 0)
        select(page.role, "master")
        select(page.sda, self.pins[0])
        select(page.scl, self.pins[1])
        self.click(page, "应用配置", "i2c.config")
        page.operations.setCurrentIndex(1)
        page.scan_first.setText("0x63")
        page.scan_last.setText("0x63")
        scanned = self.click(page, "开始扫描", "i2c.scan")
        require(isinstance(scanned["addresses"], list) and "发现" in page.result.toPlainText(), scanned)
        self.click(page, "释放总线", "release")
        select(page.selector, 1)
        select(page.role, "slave")
        self.click(page, "应用配置", "i2c.config")
        page.slave_payload.editor.setPlainText("01 02 03")
        reply = self.click(page, "预装响应", "i2c.slave_write")
        require(reply["written"] == 3, reply)
        require(self.click(page, "取一条接收消息", "i2c.slave_read")["pending"] == 0, "Unexpected I2C frame")
        self.click(page, "释放总线", "release")

    def spi(self):
        page = self.page("spi")
        for host, role, offset in ((2, "master", 0), (3, "slave", 4)):
            select(page.selector, host)
            select(page.role, role)
            for field, pin in zip((page.mosi, page.miso, page.sclk, page.cs), self.pins[offset:offset + 4]):
                select(field, pin)
            if host == 2:
                page.clock.setValue(200000)
                select(page.line_width, 1)
                page.half.setChecked(False)
            self.click(page, "应用配置", "spi.config")
        select(page.selector, 2)
        page.operations.setCurrentIndex(2)
        self.click(page, "连至另一路 SPI", "spi.link")
        select(page.selector, 3)
        tx, response = "00112233445566778899AABBCCDDEEFF", "0F0E0D0C0B0A09080706050403020100"
        page.slave_payload.editor.setPlainText(response)
        page.slave_length.setValue(16)
        self.click(page, "事务排队", "spi.slave_queue")
        for _ in range(10):
            if self.click(page, "检查队列", "spi.slave_status")["armed"]:
                break
            self.qt_test.qWait(15)
        else:
            raise AssertionError("SPI slave never armed")
        select(page.selector, 2)
        page.payload.editor.setPlainText(tx)
        page.length.setValue(16)
        master = self.click(page, "执行事务", "spi.transfer")
        require(master["data"].upper() == response, master)
        select(page.selector, 3)
        page.slave_timeout.setValue(100)
        slave = self.click(page, "读取结果", "spi.slave_read")
        require(slave["data"].upper() == tx, slave)

    def uart(self):
        page = self.page("uart")
        select(page.port, 1)
        select(page.tx, self.pins[0])
        select(page.rx, self.pins[1])
        select(page.flow, "none")
        page.baud.setValue(115200)
        page.rx_buffer.setValue(2048)
        for signal in page.inversions.values():
            signal.setChecked(False)
        page.loopback.setChecked(True)
        self.click(page, "应用配置", "uart.config")
        self.click(page, "清空接收缓冲区", "uart.flush")
        page.payload.editor.setPlainText("50 34 A5 5A")
        self.click(page, "发送", "uart.write")
        self.click(page, "等发送完成", "uart.drain")
        page.length.setValue(4)
        reply = self.click(page, "读取", "uart.read")
        require(reply["data"].upper() == "5034A55A" and "50 34 A5 5A" in page.result.toPlainText(), reply)
        self.click(page, "释放串口", "release")

    def conflict(self):
        digital = self.page("gpio")
        pin = self.pins[0]
        select(digital.gpio, pin)
        select(digital.mode, "out")
        self.click(digital, "应用配置", "gpio.config")
        pwm = self.page("pwm")
        select(pwm.engine, "ledc")
        select(pwm.pin_output, pin)
        reply = self.click(pwm, "应用配置", "pwm.config", reject=True)
        require(reply["code"] == "pin_conflict" and "pin_conflict" in pwm.result.toPlainText(), reply)
        require(self.command("state")["pins"] == {str(pin): f"gpio:{pin}"}, "Rejected PWM changed GPIO claim")

    def reconnect(self):
        self.window.connect_button.click()
        require(not self.window.online and not self.link.is_open(), "Failed to disconnect")
        self.window.connect_button.click()
        self.wait(lambda: self.window.online, detail="UI handshake after reconnect")
        require(self.command("ping")["chip"] == "ESP32-P4", "Wrong device after reconnect")

    def identity_and_restore(self):
        overview = self.page("overview")
        info = self.click(overview, "读取诊断", "info")
        require(bool(info["boot_id"]) and info["serial"]["max_request_bytes"] >= 8192, info)
        info_record = next((entry for entry in reversed(self.window.transactions) if entry["reply"].get("id") == info["id"]), None)
        require("可用内存" in overview.diagnostics.text() and info_record["request"]["cmd"] == "info", info)
        page = self.page("i2c")
        select(page.selector, 1)
        select(page.role, "slave")
        select(page.sda, self.pins[1])
        select(page.scl, self.pins[0])
        page.slave_address.setText("0x55")
        self.click(page, "应用配置", "i2c.config")
        self.wait(lambda: "i2c:1" in self.window.resource_configs)
        self.reconnect()
        self.wait(lambda: "i2c:1" in self.window.resource_configs)
        page = self.page("overview")
        page.pin_buttons[self.pins[1]].click()
        slave = self.window.pages["i2c"]
        require(slave.isVisible() and slave.role.currentData() == "slave" and slave.slave_address.text() == "85", "Slave UI rehydration")

    def gpio_batch_and_counter(self):
        page = self.page("gpio")
        for pin, mode in zip(self.pins[:2], ("od", "out")):
            select(page.gpio, pin)
            select(page.mode, mode)
            select(page.drive, 3)
            select(page.level, 0)
            self.click(page, "应用配置", "gpio.config")
        self.wait(lambda: all(f"gpio:{pin}" in self.window.resource_configs for pin in self.pins[:2]))
        page.ops.setCurrentIndex(page.counter_tab)
        select(page.edge, "rising")
        self.click(page, "应用计数配置", "gpio.counter_config")
        page.show_workspace()
        workspace = page.workspace
        workspace.select_pins(self.pins[:2])
        for pin in self.pins[:2]:
            workspace.staged_level(pin, 1)
        self.command("gpio.write_many", workspace.write_button.click)
        got = self.command("gpio.read_many", workspace.read_button.click)
        require(len(got["levels"]) == 2 and workspace.table.item(self.pins[1], 4).text().startswith("1"), got)
        page.show_detail()
        page.ops.setCurrentIndex(page.counter_tab)
        count = self.click(page, "读取计数", "gpio.counter")
        require(count["count"] >= 1, count)

    def save_workspace_preview(self, name):
        if self.preview:
            path = self.preview.with_name(f"{self.preview.stem}-{name}{self.preview.suffix}")
            require(self.window.grab().save(str(path)), f"Could not save {path}")

    def gpio_workspace(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QPushButton

        page = self.page("gpio", detail=False)
        workspace = page.workspace
        select(workspace.filter, "all")
        require(page.views.currentWidget() is workspace and workspace.table.rowCount() == 55, "GPIO rows")
        for pin in self.ports["reserved"]:
            require(not workspace.table.item(pin, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable,
                    f"Reserved GPIO {pin} was selectable")

        first, second, third, input_a, input_b = self.pins[:5]
        workspace.select_pins([input_a, input_b])
        select(workspace.mode, "in")
        select(workspace.pull, "up")
        workspace.apply_button.click()
        self.wait(lambda: all(self.window.resource_configs.get(f"gpio:{pin}", {}).get("mode") == "in"
                              for pin in (input_a, input_b)))
        workspace.select_pins([first, second, third])
        select(workspace.mode, "out")
        select(workspace.pull, "none")
        select(workspace.initial, 0)
        workspace.apply_button.click()
        self.wait(lambda: all(self.window.resource_configs.get(f"gpio:{pin}", {}).get("mode") == "out"
                              for pin in (first, second, third)))
        workspace.select_pins([first, second, input_a, input_b])
        select(workspace.filter, "selected")
        tile = workspace.findChild(QPushButton, f"gpioTile{third}")
        tile.click()
        require(not workspace.table.isRowHidden(third), "Pin map could not add a row to the selection filter")
        tile.click()
        require(workspace.table.isRowHidden(third), "Unselected pin stayed in the selection filter")
        workspace.staged_level(first, 1)
        workspace.staged_level(second, 1)
        command = self.command("gpio.write_many", workspace.write_button.click)
        require({item["pin"] for item in command["levels"]} == {first, second}, command)
        command = self.command("gpio.read_many", workspace.read_button.click)
        actual = {item["pin"]: item["level"] for item in command["levels"]}
        require(actual == {first: 1, second: 1, input_a: 1, input_b: 1}, actual)
        require(self.command("gpio.read", pin=third)["level"] == 0, "Unselected output changed")
        self.save_workspace_preview("gpio")

        traffic = []
        record = traffic.append
        self.link.transaction.connect(record)
        try:
            workspace.interval.setValue(150)
            workspace.monitor.setChecked(True)
            self.wait(lambda: any(event["request"]["cmd"] == "gpio.read_many" and event["background"]
                                  for event in traffic))
            self.page("overview")
            require(not workspace.monitor.isChecked(), "GPIO polling remained active after navigation")
        finally:
            self.link.transaction.disconnect(record)

    def adc_workspace(self):
        page = self.page("adc", detail=False)
        workspace = page.workspace
        adc_count = len(self.ports["adc_pins"])
        require(page.views.currentWidget() is workspace and workspace.table.rowCount() == adc_count, "ADC rows")
        workspace.all_pins_toggle.setChecked(True)
        require(workspace.table.rowCount() == 55, "Expanded ADC page did not show all GPIOs")
        workspace.all_pins_toggle.setChecked(False)
        a, b = sorted(set(self.ports["adc_pins"]) & set(self.pins))[:2]
        pin = next(pin for pin in self.pins if pin not in self.ports["adc_pins"])
        self.command("gpio.config", pin=pin, mode="out", level=1)
        self.window.read_state()
        self.wait(lambda: self.window.owners.get(str(pin)) == f"gpio:{pin}")
        workspace.set_selected([a, b])
        workspace.set_attenuation(a, 6)
        workspace.set_attenuation(b, 12)
        workspace.samples.setValue(4)
        self.wait(self.link.is_idle)
        traffic = []
        record = traffic.append
        self.link.transaction.connect(record)
        try:
            workspace.scan_button.click()
            self.wait(lambda: {a, b} <= workspace.values.keys() and not workspace.scanning)
            for channel in (a, b):
                result = workspace.values[channel]
                require(0 <= result["raw"] <= 4095 and result["samples"] == 4, result)
            requests = [event["request"] for event in traffic if event["request"]["cmd"] == "adc.read"]
            require({item["pin"]: item["atten"] for item in requests} == {a: 6, b: 12}, requests)
            require(self.command("gpio.read", pin=pin)["level"] == 1, "ADC affected digital output")
            self.save_workspace_preview("adc")
            workspace.period.setValue(150)
            workspace.monitor_toggle.setChecked(True)
            self.wait(lambda: any(event["request"]["cmd"] == "adc.read" and event["background"]
                                  for event in traffic))
            page.show_detail()
            require(not workspace.monitor_toggle.isChecked() and not workspace.scanning,
                    "ADC monitoring remained active after opening single-channel details")
        finally:
            self.link.transaction.disconnect(record)

    def pwm_workspace(self):
        page = self.page("pwm", detail=False)
        workspace = page.workspace
        require(page.views.currentWidget() is workspace and
                len(workspace.rows) == len(self.ports["ledc_channels"]) + len(self.ports["mcpwm_channels"]),
                "PWM channels")
        select(workspace.filter, "all")
        workspace.clear_selection()
        a, b = self.pins[:2]
        ledc, mcpwm = workspace.rows[("ledc", 0)], workspace.rows[("mcpwm", 0)]
        for channel in (ledc, mcpwm):
            channel.selected.setChecked(True)
            select(channel.pin, a)
        workspace.apply_selected()
        self.qt_test.qWait(80)
        require(not self.command("state")["pins"], "Duplicate assignment applied part of the batch")

        select(mcpwm.pin, b)
        ledc.frequency.setValue(1000)
        ledc.bits.setValue(12)
        mcpwm.frequency.setValue(1700)
        ledc.duty.setValue(25)
        mcpwm.duty.setValue(60)
        workspace.apply_selected()
        self.wait(lambda: {"ledc:0", "mcpwm:0"} <= self.window.resource_configs.keys(),
                  detail=f"PWM configuration was not acknowledged ({workspace.feedback.text()})")
        initial = self.window.resource_configs.copy()
        require(initial["ledc:0"]["pin"] == a and initial["mcpwm:0"]["pin"] == b, initial)
        require(abs(initial["ledc:0"]["actual_duty"] - 2500) < 100 and
                abs(initial["mcpwm:0"]["actual_duty"] - 6000) < 100, initial)
        select(workspace.filter, "active")
        require(sum(not workspace.grid.isRowHidden(index) for index in range(workspace.grid.rowCount())) == 2,
                "Running filter did not bring both active channels together")
        mcpwm.selected.setChecked(False)
        ledc.selected.setChecked(True)
        ledc.duty.setValue(75)
        workspace.apply_selected()
        self.wait(lambda: abs(self.window.resource_configs["ledc:0"]["actual_duty"] - 7500) < 100,
                  detail="Active PWM duty change was not acknowledged")
        require(self.window.resource_configs["mcpwm:0"] == initial["mcpwm:0"], "Unselected PWM changed")
        for item in (ledc, mcpwm):
            item.selected.setChecked(True)
        workspace.measure_selected()
        self.wait(lambda: workspace.release_button.isEnabled() and
                  all("Hz" in item.measurement.text() for item in (ledc, mcpwm)),
                  detail="Both PWM measurements were not displayed")
        self.save_workspace_preview("pwm")
        workspace.release_button.click()
        self.wait(lambda: not self.window.owners, detail="Selected PWM channels were not released")

    def multi_workspace_coexistence(self):
        analog_pins = sorted(set(self.ports["adc_pins"]) & set(self.pins))[:2]
        digital_pin, pwm_pin = [pin for pin in self.pins if pin not in analog_pins][:2]
        gpio = self.page("gpio", detail=False).workspace
        gpio.select_pins([digital_pin])
        select(gpio.mode, "out")
        select(gpio.pull, "none")
        select(gpio.initial, 1)
        gpio.apply_button.click()
        self.wait(lambda: f"gpio:{digital_pin}" in self.window.resource_configs)

        pwm = self.page("pwm", detail=False).workspace
        select(pwm.filter, "all")
        pwm.clear_selection()
        channel = pwm.rows[("ledc", 1)]
        select(channel.pin, pwm_pin)
        channel.frequency.setValue(1400)
        channel.bits.setValue(12)
        channel.duty.setValue(40)
        channel.selected.setChecked(True)
        pwm.apply_button.click()
        self.wait(lambda: "ledc:1" in self.window.resource_configs)

        adc = self.page("adc", detail=False).workspace
        adc.set_selected(analog_pins)
        adc.scan_button.click()
        self.wait(lambda: not adc.scanning and all(pin in adc.values for pin in analog_pins))
        expected = {str(digital_pin): f"gpio:{digital_pin}", str(pwm_pin): "ledc:1"}
        require(self.command("state")["pins"] == expected, "Coexisting GPIO/PWM or temporary ADC ownership")
        require(self.command("gpio.read", pin=digital_pin)["level"] == 1, "Active digital output changed")
        wave = self.command("pwm.measure", engine="ledc", channel=1, timeout=600)
        require(abs(wave["measured_hz"] - 1400) < 60, wave)

    def adc_dma_and_statistics(self):
        page = self.page("adc")
        page.ops.setCurrentIndex(0)
        candidates = set(self.pins) & set(self.ports["adc_pins"])
        select(page.adc, min(candidates))
        page.samples.setValue(16)
        stats = self.click(page, "采样一次", "adc.read")
        require(stats["samples"] == 16 and stats["min"] <= stats["raw"] <= stats["max"] and "标准差" in page.statistics.text(), stats)
        page.ops.setCurrentIndex(page.capture_tab)
        page.capture_count.setValue(128)
        page.capture_hz.setValue(15000)
        reply = self.click(page, "开始捕获", "adc.capture")
        require(len(reply["raw"]) == 128 and len(page.capture_plot.values) == 128 and page.export_wave.isEnabled(), reply.get("count"))

    def pwm_high_speed(self):
        page = self.page("pwm")
        select(page.engine, "ledc")
        select(page.channel, 0)
        select(page.pin_output, self.pins[0])
        page.frequency.setValue(40_000_000)
        page.resolution.setValue(1)
        select(page.duty_mode, "ticks")
        page.duty_ticks.setValue(1)
        ack = self.click(page, "应用配置", "pwm.config")
        require(ack["hz"] == 40_000_000 and ack["duty_ticks"] == 1 and ack["period_ticks"] == 2, ack)
        self.click(page, "释放通道", "release")
        page.frequency.setValue(1_000_000)
        page.resolution.setValue(6)
        page.duty_ticks.setValue(32)
        self.click(page, "应用配置", "pwm.config")
        measured = self.click(page, "测量当前通道", "pwm.measure")
        require(measured.get("measurement") == "counter" and abs(measured["measured_hz"] - 1_000_000) < 100_000, measured)
        require("Hz" in page.measured.text() and "tick" in page.pwm_result.text(), "Fast PWM readout missing")

    def lp_i2c_and_preflight(self):
        page = self.page("i2c")
        select(page.selector, 2)
        self.wait(lambda: page.role.currentData() == "master")
        require(not page.role.model().item(page.role.findData("slave")).isEnabled(), "LP I2C slave allowed")
        for widget, pin in zip((page.sda, page.scl), (pin for pin in self.pins if pin <= 15)):
            select(widget, pin)
        page.clock.setValue(100_000)
        self.click(page, "检查引脚分配", "preflight")
        self.click(page, "应用配置", "i2c.config")
        status = self.click(page, "读取总线状态", "i2c.status")
        require(status["role"] == "master" and status["hz"] <= 100_000, status)

    def spi_quad_and_extra_device(self):
        page = self.page("spi")
        select(page.selector, 2)
        select(page.role, "master")
        select(page.line_width, 4)
        page.max_bytes.setValue(1024)
        for widget, pin in zip((page.mosi, page.miso, page.sclk, page.cs, page.lanes["io2"], page.lanes["io3"]), self.pins):
            select(widget, pin)
        self.click(page, "应用配置", "spi.config")
        page.operations.setCurrentIndex(page.device_tab)
        select(page.device_slot, 1)
        select(page.device_pins, self.pins[6])
        self.click(page, "配置设备", "spi.device_config")
        self.wait(lambda: page.transfer_device.findData(1) >= 0)
        page.operations.setCurrentIndex(0)
        select(page.transfer_device, 1)
        select(page.transfer_lines, 4)
        page.length.setValue(0)
        page.payload.editor.setPlainText("0x12, 0x34")
        self.click(page, "执行事务", "spi.transfer")
        status = self.click(page, "读取总线状态", "spi.status")
        require(any(item["device"] == 1 for item in status["devices"]), status)

    def uart_options(self):
        page = self.page("uart")
        select(page.port, 5)
        tx, rx = [pin for pin in self.pins if pin <= 15][:2]
        select(page.tx, tx)
        select(page.rx, rx)
        select(page.flow, "xonxoff")
        page.loopback.setChecked(False)
        page.rx_buffer.setValue(256)
        page.inversions["tx"].setChecked(True)
        self.click(page, "应用配置", "uart.config")
        status = self.click(page, "读取串口状态", "uart.status")
        require(status["rx_buffer"] == 256 and status["software_flow"] and status["inversion"] != 0, status)
        page.inversions["tx"].setChecked(False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--offscreen", action="store_true")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--extended", action="store_true", help="require the expanded firmware capabilities")
    parser.add_argument("--multi-io", action="store_true", help="exercise the multi-channel workspaces")
    parser.add_argument("--report", type=Path, default=Path("artifacts/ui-smoke.json"))
    parser.add_argument("--preview", type=Path)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    if args.offscreen:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        if sys.platform == "win32":
            os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"))

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from desktop.app import MainWindow

    app = QApplication([])
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    app.processEvents()
    cases, pins = [], []
    try:
        select(window.port, args.port)
        window.connect_button.click()
        smoke = GuiSmoke(window, QTest, args.preview)
        smoke.wait(lambda: window.online, detail=f"UI handshake failed: {window.status_text.text()}")
        smoke.ports = window.caps
        smoke.qualify(analog_channels=2 if args.multi_io else 1)
        pins = smoke.pins
        checks = [
            ("overview", smoke.overview), ("gpio", smoke.gpio), ("adc", smoke.adc),
            ("ledc", lambda: smoke.pwm("ledc")), ("mcpwm", lambda: smoke.pwm("mcpwm")),
            ("i2c", smoke.i2c), ("spi", smoke.spi), ("uart", smoke.uart),
            ("conflict", smoke.conflict), ("reconnect", smoke.reconnect),
        ]
        if args.extended:
            checks.extend([("identity_and_restore", smoke.identity_and_restore), ("gpio_batch_and_counter", smoke.gpio_batch_and_counter),
                           ("adc_dma_and_statistics", smoke.adc_dma_and_statistics), ("pwm_high_speed", smoke.pwm_high_speed),
                           ("lp_i2c_and_preflight", smoke.lp_i2c_and_preflight), ("spi_quad_and_extra_device", smoke.spi_quad_and_extra_device),
                           ("uart_options", smoke.uart_options)])
        if args.multi_io:
            checks.extend([("multi_gpio", smoke.gpio_workspace), ("multi_adc", smoke.adc_workspace),
                           ("multi_pwm", smoke.pwm_workspace), ("multi_coexist", smoke.multi_workspace_coexistence)])
        for round_number in range(1, args.rounds + 1):
            for name, case in checks:
                started = monotonic()
                problem = None
                try:
                    overview = smoke.page("overview")
                    smoke.click(overview, "释放全部", "reset")
                    smoke.wait(lambda: not window.owners)
                    case()
                except Exception as error:
                    problem = f"{type(error).__name__}: {error}"
                cases.append(dict(round=round_number, name=name, ok=problem is None, error=problem,
                                  ms=round((monotonic() - started) * 1000)))
                print(f"{round_number:02} {name:<12} {problem or 'PASS'}", flush=True)
        smoke.command("reset")
        require(not smoke.command("state")["pins"], "Resource leak after UI tests")
    except Exception as error:
        cases.append(dict(name="setup_or_cleanup", ok=False, error=f"{type(error).__name__}: {error}"))
        print(cases[-1]["error"], flush=True)
    finally:
        window.close()
    passed = sum(case["ok"] for case in cases)
    report = dict(port=args.port, offscreen=args.offscreen, extended=args.extended, multi_io=args.multi_io,
                  qualified_gpios=pins, rounds=args.rounds,
                  passed=passed, total=len(cases), cases=cases)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{passed}/{len(cases)} passed across {args.rounds} rounds. {args.report}", flush=True)
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
