"""Exercise v1.1 changes. The hardware report distinguishes fixtures from on-chip tests."""

import argparse
import json
import math
import time
from pathlib import Path

from .smoke import Device, Smoke, require


class Optimizations:
    def __init__(self, smoke):
        self.smoke = smoke
        self.command = smoke.cmd
        self.pins = smoke.pins
        self.caps = smoke.caps
        self.device = smoke.dev

    def diagnostics(self):
        first = self.command("info")
        self.command("bad.command", reject=True)
        last = self.command("info")
        require(last["boot_id"] == first["boot_id"] and last["version"] == "1.1.0", last)
        require(last["build"] and last["board_profile"] == "epd", last)
        require(0 < last["minimum_free_heap"] <= last["free_heap"], last)
        require(last["serial"]["rejected"] == first["serial"]["rejected"] + 1, last)
        require(last["serial"]["received_bytes"] > first["serial"]["received_bytes"], last)
        require(last["serial"]["transmitted_bytes"] > first["serial"]["transmitted_bytes"], last)

    def preflight(self):
        a, b = self.pins[:2]
        self.command("preflight", owner=f"gpio:{a}", pins=[a])
        require(not self.command("state")["pins"], "Preflight acquired a resource")
        self.command("gpio.config", pin=a, mode="out", level=1)
        self.command("preflight", owner=f"gpio:{a}", pins=[a], allow_owned=True)
        for pins in ([a, b], [b, b]):
            result = self.command("preflight", owner="spi:2", pins=pins, reject=True)
            require(result["code"] == "pin_conflict", result)
        result = self.command("preflight", owner="spi:2", pins=[35], reject=True)
        require(result["code"] == "reserved_pin", result)
        require(self.command("state")["pins"] == {str(a): f"gpio:{a}"}, "Preflight mutated GPIO")

    def rehydrate(self):
        a, b, c = self.pins[:3]
        self.command("gpio.config", pin=a, mode="out", level=1, drive=2)
        self.command("gpio.write", pin=a, level=0)
        self.command("i2c.config", port=0, role="slave", sda=b, scl=c, address=0x44)
        state = self.command("state")["resources"]
        require(state[f"gpio:{a}"]["drive"] == 2 and state[f"gpio:{a}"]["level"] == 0, state)
        require(state["i2c:0"]["role"] == "slave" and state["i2c:0"]["address"] == 0x44, state)
        self.device.release("i2c:0")
        require("i2c:0" not in self.command("state")["resources"], "Stale I2C state")

    def malformed_requests(self):
        a, b = self.pins[:2]
        rejected = self.command("i2c.config", port=0, sda=a, scl=b, pullup="false", reject=True)
        require(rejected["code"] == "invalid_argument", rejected)
        payload = b'{"id":777,"cmd":"ping","nested":{"value":1,"value":2}}\n'
        reply = self.device.exchange(payload, 777)
        require(reply["code"] == "invalid_json", reply)
        reply = self.device.exchange(b'{"id":778,"cmd":"ping","x":1e3010}\n', 778)
        require(reply["code"] == "invalid_json", reply)
        require(not self.command("state")["pins"], "Malformed config acquired pads")

    def serial_frame(self):
        limit = self.caps["max_request_bytes"]
        require(limit == 16383, limit)
        line = b'{"id":779,"cmd":"ping"}'
        self.device.exchange(line.ljust(limit, b" ") + b"\n", 779)
        require(self.device.exchange(line.ljust(limit + 1, b" ") + b"\n", 0)
                ["code"] == "invalid_frame", "Oversize frame was accepted")
        self.command("ping")

    def serial_idle_recovery(self):
        before = self.command("info")["serial"]
        self.device.port.write(b'{"id":780,"cmd":"stal')
        time.sleep(before["partial_frame_timeout_ms"] / 1000 + 0.18)
        after = self.command("info")["serial"]
        require(after["framing_errors"] == before["framing_errors"] + 1, after)

    def gpio_open_drain(self):
        pin = self.pins[0]
        self.command("gpio.config", pin=pin, mode="od", pull="up", drive=1, level=1)
        require(self.command("gpio.read", pin=pin)["level"] == 1, "Open drain did not release")
        self.command("gpio.write", pin=pin, level=0)
        require(self.command("gpio.read", pin=pin)["level"] == 0, "Open drain did not pull low")
        item = self.command("state")["resources"][f"gpio:{pin}"]
        require(item["mode"] == "od" and item["drive"] == 1, item)

    def gpio_batches(self):
        a, b, c = self.pins[:3]
        for pin in (a, b):
            self.command("gpio.config", pin=pin, mode="out", level=0)
        self.command("gpio.write_many", levels=[{"pin": a, "level": 1}, {"pin": c, "level": 0}],
                     reject=True)
        require(self.command("gpio.read", pin=a)["level"] == 0, "Invalid batch partially wrote")
        self.command("gpio.write_many", levels=[{"pin": a, "level": 1}, {"pin": b, "level": 1}])
        expected = [{"pin": b, "level": 1}, {"pin": a, "level": 1}]
        require(self.command("gpio.read_many", pins=[b, a])["levels"] == expected, expected)
        require(self.command("state")["resources"][f"gpio:{a}"]["level"] == 1, "Stale batch level")

    def gpio_edge_counter(self):
        pin = self.pins[0]
        self.command("gpio.config", pin=pin, mode="out", level=0)
        self.command("gpio.counter_config", pin=pin, edge="both", filter_ns=125)
        for value in (1, 0, 1, 0):
            self.command("gpio.write", pin=pin, level=value)
        require(self.command("gpio.counter", pin=pin, clear=True)["count"] == 4, "PCNT miscount")
        require(self.command("gpio.counter", pin=pin)["count"] == 0, "PCNT clear failed")

    def adc_statistics(self):
        for pin in (self.smoke.adc[0], self.smoke.adc[-1]):
            result = self.command("adc.read", pin=pin, atten=12, samples=64)
            require(result["samples"] == 64 and
                    0 <= result["min"] <= result["raw"] <= result["max"] <= 4095 and
                    math.isfinite(result["stddev"]) and result["stddev"] >= 0, result)

    def adc_dma(self):
        windows = []
        units = [(1, next(pin for pin in self.smoke.adc if 16 <= pin <= 23)),
                 (2, next(pin for pin in self.smoke.adc if 49 <= pin <= 54))]
        for unit, pin in units:
            for hz, count in [(10000, 128), (self.caps["adc_capture_max_hz"], 512)]:
                initial = self.command("adc.read", pin=pin, atten=12)["raw"]
                require(0 <= initial <= 4095, "ADC one-shot restart failed")
                result = self.command("adc.capture", pin=pin, atten=12, hz=hz, samples=count,
                                      timeout=1000)
                require(result["unit"] == unit and result["count"] == count == len(result["raw"]) and
                        all(0 <= sample <= 4095 for sample in result["raw"]), result)
                windows.append({"configured_hz": hz, "samples": count, "pin": pin, "unit": unit})
            require(0 <= self.command("adc.read", pin=pin, atten=12)["raw"] <= 4095,
                    "ADC one-shot restart failed")
        require(not self.command("state")["pins"], "DMA capture leaked a pin")
        return {"windows": windows}

    def pwm_precision(self):
        config = self.command("pwm.config", engine="ledc", channel=2, pin=self.pins[0], hz=1307,
                              bits=12, duty_ticks=1401)
        require(config["duty_ticks"] == 1401 and config["period_ticks"] == 4096, config)
        require(abs(config["hz"] - 1307) <= 10, config)
        for ticks in (101, 2048):
            reply = self.command("pwm.write", engine="ledc", channel=2, duty_ticks=ticks)
            require(reply["duty_ticks"] == ticks, reply)
        measured = self.command("pwm.measure", engine="ledc", channel=2, timeout=500)
        require(abs(measured["measured_duty"] - 5000) <= 200, measured)

    def pwm_40mhz(self):
        pin = self.pins[0]
        self.command("gpio.config", pin=pin, mode="od", level=1, pull="up")
        self.device.release(f"gpio:{pin}")
        config = self.command("pwm.config", engine="ledc", channel=0, pin=pin,
                              hz=40000000, bits=1, duty_ticks=1)
        require(config["hz"] == 40000000 and config["period_ticks"] == 2, config)
        measured = self.command("pwm.measure", engine="ledc", channel=0, timeout=500)
        require(measured["measurement"] == "counter" and
                abs(measured["measured_hz"] - 40000000) <= 4000000, measured)
        return {key: measured[key] for key in ("measurement", "measured_hz", "edges", "gate_us")}

    def uart_buffer_and_status(self):
        tx, rx = self.pins[:2]
        self.command("uart.config", port=1, tx=tx, rx=rx, baud=5000000, rx_buffer=4096,
                     loopback=True)
        sent = bytes(range(256)).hex()
        self.command("uart.write", port=1, data=sent)
        time.sleep(0.025)
        status = self.command("uart.status", port=1)
        require(status["baud"] == 5000000 and
                status["rx_buffered"] == 256 and status["rx_buffer"] == 4096, status)
        result = self.command("uart.read", port=1, length=256, timeout=250)
        require(result["data"].lower() == sent, result)
        return {"baud": status["baud"], "bytes": len(result["data"]) // 2}

    def uart_inversion_flow(self):
        tx, rx = self.pins[:2]
        self.command("uart.config", port=1, tx=tx, rx=rx, baud=115200, flow="xonxoff",
                     invert_rx=True, invert_tx=True)
        state = self.command("uart.status", port=1)
        require(state["inversion"] and state["software_flow"], state)

    def uart_lp_5m(self):
        tx, rx = self.smoke.lp[:2]
        self.command("uart.config", port=5, tx=tx, rx=rx, baud=5000000, loopback=True)
        require(self.command("uart.status", port=5)["baud"] == 5000000, "LP UART speed differs")
        self.command("uart.write", port=5, data="0081FE5927FF")
        result = self.command("uart.read", port=5, length=6, timeout=300)
        require(result["data"] == "0081FE5927FF", result)
        return {"baud": 5000000, "bytes": len(result["data"]) // 2}

    def i2c_low_power(self):
        a, b = self.smoke.lp[:2]
        self.command("i2c.config", port=2, role="slave", sda=a, scl=b, address=0x44, reject=True)
        self.command("i2c.config", port=2, role="master", sda=a, scl=b, hz=100000, pullup=True)
        status = self.command("i2c.status", port=2)
        require(status["low_power"] and status["sda_level"] == status["scl_level"] == 1, status)
        self.command("i2c.scan", port=2, first=0x70, last=0x71, timeout=20)
        require(self.command("i2c.status", port=2)["probes"] == 2, "LP probes not counted")

    def i2c_10bit_and_rx_batch(self):
        a, b, c, d = self.pins[:4]
        self.command("i2c.config", port=0, role="master", sda=a, scl=b, pullup=True, hz=100000)
        result = self.command("i2c.scan", port=0, address_bits=10, first=0x236, last=0x239)
        require(result["addresses"] == [], result)
        self.command("i2c.config", port=1, role="slave", sda=c, scl=d, address=0x238, address_bits=10)
        result = self.command("i2c.slave_read", port=1, max_frames=4)
        require(result["pending"] == 0 and result["frames"] == [], result)
        status = self.command("i2c.status", port=1)
        require(status["address_bits"] == 10 and status["address"] == 0x238, status)

    def spi_multiline(self):
        for host, lines in ((2, 8), (3, 4), (3, 2)):
            keys = ["mosi", "miso", *(f"io{i}" for i in range(2, lines)), "sclk", "cs"]
            pins = dict(zip(keys, self.pins[:len(keys)]))
            reply = self.command("spi.config", host=host, role="master", half_duplex=True,
                                 data_lines=lines, hz=10000000, **pins)
            require(reply["data_lines"] == lines and reply["actual_hz"] > 0, reply)
            result = self.command("spi.transfer", host=host, lines=lines, data="0081FE59",
                                  length=0, command=15, command_bits=8, multiline_command=True,
                                  address="0xab", address_bits=8, multiline_address=True)
            require(result["lines"] == lines and result["clock_cycles"] == 48 // lines, result)
            self.device.release(f"spi:{host}")

    def spi_phase_only_and_devices(self):
        a, b, c, d, e, f = self.pins[:6]
        common = {"hz": 800000, "half_duplex": True}
        self.command("spi.config", host=2, role="master", mosi=a, miso=b, sclk=c, cs=d, **common)
        for device, cs in [(1, e), (2, f)]:
            self.command("spi.device_config", host=2, device=device, cs=cs, **common)
            reply = self.command("spi.transfer", host=2, device=device, command=0x9F,
                                 command_bits=8, address=0x34, address_bits=8, dummy_bits=8)
            require(reply["clock_cycles"] == 24 and reply["device"] == device, reply)
        state = self.command("state")["pins"]
        require(state[str(e)] == "spi:2:1" and state[str(f)] == "spi:2:2", state)
        self.device.release("spi:2")
        require(not self.command("state")["pins"], "Parent SPI release did not release extra CS")

    def spi_large_transfer(self):
        size = self.caps["spi_max_bytes"]
        for index, host in enumerate((2, 3)):
            pins = dict(zip(("mosi", "miso", "sclk", "cs"), self.pins[index * 4:index * 4 + 4]))
            self.command("spi.config", host=host, role="master" if index == 0 else "slave",
                         max_bytes=size, queue_depth=2, hz=1500000, **pins)
        self.command("spi.link", host=2, peer=3)
        tx = bytes(i % 256 for i in range(size)).hex().upper()
        rx = bytes(255 - i % 256 for i in range(size)).hex().upper()
        self.command("spi.slave_queue", host=3, length=size, data=rx)
        for _ in range(25):
            if self.command("spi.slave_status", host=3)["armed"]:
                break
            time.sleep(0.01)
        else:
            raise AssertionError("SPI slave never armed")
        sent = self.command("spi.transfer", host=2, data=tx, length=size, timeout=150)
        received = self.command("spi.slave_read", host=3, timeout=200)
        require(sent["data"] == rx and received["data"] == tx and received["bits"] == size * 8,
                {"expected_bytes": size, "master_received": len(sent["data"]) // 2,
                 "slave_received": len(received["data"]) // 2,
                 "master_prefix": sent["data"][:32], "slave_prefix": received["data"][:32]})
        return {"bytes_each_direction": size}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--case", action="append")
    parser.add_argument("--report", type=Path, default=Path("artifacts/optimization-smoke.json"))
    args = parser.parse_args()
    device = Device(args.port)
    try:
        test = Optimizations(Smoke(device))
        methods = [name for name, method in type(test).__dict__.items()
                   if callable(method) and not name.startswith("_")]
        if args.case:
            require(set(args.case) <= set(methods), args.case)
            methods = args.case
        cases = []
        for name in methods:
            started = time.monotonic()
            error = None
            detail = None
            try:
                device.cmd("reset")
                detail = getattr(test, name)()
                device.cmd("reset")
                require(not device.cmd("state")["pins"], "Resource leak after case")
            except Exception as failure:
                error = f"{type(failure).__name__}: {failure}"[:600]
            print(f"{name:<27} {error or 'PASS'}", flush=True)
            cases.append({"case": name, "ok": error is None, "error": error,
                          "ms": round((time.monotonic() - started) * 1000),
                          "detail": detail})
        end = device.cmd("info")
        require(end["boot_id"] == test.smoke.info["boot_id"], "Device rebooted during tests")
        require(not device.cmd("reset").get("error"), "Final reset failed")
        passed = sum(case["ok"] for case in cases)
        report = {"device": test.smoke.info, "caps": test.caps, "wire_requests": device.requests,
                  "qualified_pins": test.pins, "passed": passed, "total": len(cases),
                  "cases": cases, "fixture_scope": "SPI/UART on-chip exchange and PWM pin capture. "
                  "External I2C ACK/data and SPI multiline peer timing require fixtures. ADC reads real pins "
                  "without an external voltage standard."}
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"{passed}/{len(cases)} passed. {args.report}")
        return 0 if passed == len(cases) else 1
    finally:
        device.port.close()


if __name__ == "__main__":
    raise SystemExit(main())
