"""Exercise the programmed board over UART and write a case-by-case JSON report."""

import argparse
import json
import time
from pathlib import Path

import serial


class Device:
    def __init__(self, port):
        self.port = serial.Serial()
        self.port.port = port
        self.port.baudrate = 115200
        self.port.timeout = 0.10
        self.port.write_timeout = 5
        self.port.dtr = False
        self.port.rts = False
        self.port.open()
        self.request_id = 0
        self.requests = 0
        self.port.reset_input_buffer()

    def exchange(self, payload, response_id, timeout=5):
        self.port.write(payload)
        self.requests += 1
        deadline = time.monotonic() + timeout
        pending = bytearray()
        while time.monotonic() < deadline:
            pending.extend(self.port.read_until())
            if not pending.endswith(b"\n"):
                continue
            try:
                message = json.loads(pending)
            except (ValueError, UnicodeError):
                message = None
            pending.clear()
            if isinstance(message, dict) and message.get("id") == response_id:
                return message
        raise TimeoutError(f"no response for wire frame {payload[:120]!r}")

    def cmd(self, cmd, *, reject=False, **params):
        self.request_id += 1
        request = {"id": self.request_id, "cmd": cmd, **params}
        payload = json.dumps(request, separators=(",", ":")).encode() + b"\n"
        response = self.exchange(payload, self.request_id)
        require(response.get("ok") is (not reject), f"{request!r} returned {response!r}")
        return response

    def release(self, owner):
        self.cmd("release", owner=owner)


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


class Smoke:
    def __init__(self, device):
        self.dev = device
        self.cmd = device.cmd
        self.info = self.cmd("ping")
        self.caps = self.cmd("caps")
        self.last_uptime = self.info["uptime_ms"]
        require(self.info["chip"] == "ESP32-P4" and self.info["protocol"] == 1, self.info)
        self.cmd("reset")
        self.pins = self.qualify_pins()
        require(len(self.pins) >= 11, f"Need 11 idle GPIOs. Available: {self.pins}")
        self.lp = [pin for pin in self.pins if pin < 16]
        require(len(self.lp) >= 2, f"Need two idle LP GPIOs. Available: {self.lp}")
        self.adc = [pin for pin in self.caps["adc_pins"] if pin in self.pins]
        require(self.adc, "No qualified ADC GPIO")

    def qualify_pins(self):
        """Use both weak on-chip pulls to find un-driven pins before enabling outputs."""
        passed = []
        for pin in self.caps["pins"]:
            self.cmd("gpio.config", pin=pin, mode="in", pull="down")
            down = self.cmd("gpio.read", pin=pin)["level"]
            self.dev.release(f"gpio:{pin}")
            self.cmd("gpio.config", pin=pin, mode="in", pull="up")
            up = self.cmd("gpio.read", pin=pin)["level"]
            self.dev.release(f"gpio:{pin}")
            if (down, up) == (0, 1):
                passed.append(pin)
        return passed

    def protocol(self, index):
        ping = self.cmd("ping")
        require(ping["uptime_ms"] >= self.last_uptime, "Unexpected reset")
        require(ping.get("boot_id") == self.info.get("boot_id"), "Device boot identity changed")
        self.last_uptime = ping["uptime_ms"]
        limit = self.caps.get("max_request_bytes", 8191)
        for payload, code in [
            (b'{"id":1,"cmd":"ping"}oops\n', "invalid_json"),
            (b'{"id":1,"id":2,"cmd":"ping"}\n', "invalid_json"),
            (b'x' * (limit + 1) + b'\n', "invalid_frame"),
            (b'{"id":0,"cmd":"ping"}\r\n', "invalid_request"),
        ]:
            reply = self.dev.exchange(payload, 0 if b'"id":1,"id"' not in payload else 1)
            require(reply.get("code") == code, reply)
        require(self.cmd("missing.command", reject=True)["code"] == "unknown_command", "Bad error")
        require(self.cmd("ping")["protocol"] == 1, "Parser did not recover")

    def gpio(self, index):
        for pin in self.pins[index % 10::10]:
            for pull, level in [("up", 1), ("down", 0)]:
                self.cmd("gpio.config", pin=pin, mode="in", pull=pull)
                require(self.cmd("gpio.read", pin=pin)["level"] == level, (pin, pull))
            self.cmd("gpio.config", pin=pin, mode="out", level=0)
            for level in (0, 1, 0, 1, 0):
                self.cmd("gpio.write", pin=pin, level=level)
                require(self.cmd("gpio.read", pin=pin)["level"] == level, (pin, level))
            self.dev.release(f"gpio:{pin}")

    def analog(self, index):
        pin = self.adc[index % len(self.adc)]
        for attenuation in (0, 2, 6, 12):
            reply = self.cmd("adc.read", pin=pin, atten=attenuation)
            require(0 <= reply["raw"] <= 4095, reply)
            if reply.get("mv") is not None:
                require(0 <= reply["mv"] <= 4000, reply)
        require(str(pin) not in self.cmd("state")["pins"], "ADC leaked ownership")

    def pwm(self, index):
        hz = 1000 + 310 * index
        for engine, pin, channels in [
            ("ledc", self.pins[0], self.caps["ledc_channels"]),
            ("mcpwm", self.pins[1], self.caps["mcpwm_channels"]),
        ]:
            channel = channels[index % len(channels)]
            neighbor = channels[(index + (2 if engine == "mcpwm" else 1)) % len(channels)]
            self.cmd("pwm.config", engine=engine, channel=channel, pin=pin, hz=hz,
                     duty=3500, bits=12)
            self.cmd("pwm.config", engine=engine, channel=neighbor, pin=self.pins[2], hz=hz,
                     duty=5000, bits=12)
            self.dev.release(f"{engine}:{neighbor}")
            for duty in (3500, 10000, 0, 6500):
                self.cmd("pwm.write", engine=engine, channel=channel, duty=duty)
                if self.caps.get("pwm_measure"):
                    measured = self.cmd("pwm.measure", engine=engine, channel=channel,
                                        timeout=1000)
                    if 0 < duty < 10000:
                        require(abs(measured["measured_hz"] - hz) <= max(5, hz * 0.03), measured)
                        require(abs(measured["measured_duty"] - duty) <= 300, measured)
                    else:
                        require(measured["measured_hz"] == 0 and measured["level"] == duty // 10000,
                                measured)

    def i2c(self, index):
        master, slave = index % 2, 1 - index % 2
        self.cmd("i2c.config", port=master, role="master", sda=self.pins[0], scl=self.pins[1],
                 hz=100000 if index % 2 else 400000, pullup=True)
        address_bits = 7 if index % 2 else 10
        address = 0x38 if address_bits == 7 else 0x238
        self.cmd("i2c.config", port=slave, role="slave", sda=self.pins[2], scl=self.pins[3],
                 address=address, address_bits=address_bits, pullup=True)
        scan = self.cmd("i2c.scan", port=master, first=0x70, last=0x71, timeout=12)
        require(isinstance(scan["addresses"], list), scan)
        reply = self.cmd("i2c.transfer", port=master, address=0x71, address_bits=7,
                         data="001122", length=2, timeout=40, reject=True)
        require(reply.get("code"), reply)
        self.cmd("i2c.sequence", port=master, address=0x71, address_bits=7,
                 ops=[{"op": "start"}, {"op": "write", "data": "E2", "ack_check": False},
                      {"op": "stop"}], timeout=80)
        self.cmd("i2c.reset", port=master)
        require(self.cmd("i2c.slave_write", port=slave, data="0055AAFF")["written"] == 4,
                "Slave could not queue data")
        received = self.cmd("i2c.slave_read", port=slave)
        require(received["data"] == "", received)

    def spi(self, index):
        master, slave = (2, 3) if index % 2 else (3, 2)
        common = {"mode": index % 4, "lsb": index >= 4, "hz": 500000}
        master_pins = dict(zip(("mosi", "miso", "sclk", "cs"), self.pins[0:4]))
        slave_pins = dict(zip(("mosi", "miso", "sclk", "cs"), self.pins[4:8]))
        self.cmd("spi.config", host=master, role="master", **master_pins, **common)
        self.cmd("spi.config", host=slave, role="slave", **slave_pins, **common)
        self.cmd("spi.link", host=master, peer=slave)
        size = 512 if index >= 8 else 16
        tx = bytes((position * 37 + index) % 256 for position in range(size)).hex().upper()
        reply = bytes((position * 19 + index + 193) % 256 for position in range(size)).hex().upper()
        self.cmd("spi.slave_queue", host=slave, data=reply, length=size)
        for _ in range(20):
            if self.cmd("spi.slave_status", host=slave).get("armed") is True:
                break
            time.sleep(0.01)
        else:
            raise AssertionError("SPI slave was never armed")
        got = self.cmd("spi.transfer", host=master, data=tx, length=size, timeout=100)
        require(got["data"].upper() == reply, got)
        got = self.cmd("spi.slave_read", host=slave, timeout=100)
        require(got["data"].upper() == tx and got["bits"] == size * 8, got)
        self.cmd("spi.unlink", host=master)

    def uart(self, index):
        ports = self.caps["uart_ports"]
        port = ports[index % len(ports)]
        pins = self.lp if port == 5 else self.pins
        parity = ("none", "even", "odd")[index % 3]
        baud = (9600, 115200, 57600, 230400, 19200)[index % 5]
        bits = 7 if index % 3 == 1 else 8
        self.cmd("uart.config", port=port, tx=pins[0], rx=pins[1], baud=baud,
                 data_bits=bits, parity=parity, stop_bits=1 + index % 2, flow="none", loopback=True)
        size = 128 if index >= 5 else 16
        payload = bytes((position * 11 + index) % (1 << bits) for position in range(size)).hex().upper()
        self.cmd("uart.write", port=port, data=payload)
        response = self.cmd("uart.read", port=port, length=size, timeout=250)
        require(response["data"].upper() == payload, response)

    def conflict(self, index):
        pin_a, pin_b = self.pins[:2]
        self.cmd("gpio.config", pin=pin_b, mode="out", level=1)
        rejected = self.cmd("i2c.config", port=0, role="master", sda=pin_a, scl=pin_b,
                            hz=100000, reject=True)
        require(rejected.get("code") == "pin_conflict", rejected)
        require(self.cmd("state")["pins"] == {str(pin_b): f"gpio:{pin_b}"}, rejected)
        rejected = self.cmd("spi.config", host=2, role="master", mosi=pin_a, miso=pin_a,
                            sclk=self.pins[2], cs=self.pins[3], hz=500000, reject=True)
        require(rejected.get("code") == "pin_conflict", rejected)
        for reserved in self.caps["reserved"]:
            rejected = self.cmd("gpio.config", pin=reserved, mode="out", level=1, reject=True)
            require(rejected.get("code") == "reserved_pin", rejected)
        require(self.cmd("gpio.read", pin=pin_b)["level"] == 1, "Existing GPIO changed")

    def coexist(self, index):
        a, b, c, d, e, f, g, h, i, j, k = self.pins[:11]
        self.cmd("gpio.config", pin=a, mode="out", level=1)
        self.cmd("pwm.config", engine="ledc", channel=0, pin=b, hz=1000, duty=2500)
        self.cmd("pwm.config", engine="mcpwm", channel=0, pin=c, hz=2000, duty=7500)
        self.cmd("i2c.config", port=0, role="master", sda=d, scl=e, hz=100000, pullup=True)
        self.cmd("spi.config", host=2, role="master", mosi=f, miso=g, sclk=h, cs=i, hz=500000)
        self.cmd("uart.config", port=1, tx=j, rx=k, baud=115200)
        require(len(self.cmd("state")["pins"]) == 11, "Missing or colliding owners")
        require(self.cmd("gpio.read", pin=a)["level"] == 1, "Coexistence GPIO failed")
        self.cmd("reset")
        require(not self.cmd("state")["pins"], "Reset did not clear resources")

    def recovery(self, index):
        pin = self.pins[0]
        self.cmd("gpio.config", pin=pin, mode="out", level=1)
        for value in (-1, 2, 1.5, "1"):
            self.cmd("gpio.write", pin=pin, level=value, reject=True)
        require(self.cmd("gpio.read", pin=pin)["level"] == 1, "Failed request changed GPIO")
        self.dev.release(f"gpio:{pin}")
        self.cmd("release", owner=f"gpio:{pin}", reject=True)
        self.cmd("gpio.config", pin=pin, mode="out", level=0)
        self.cmd("reset")
        self.cmd("reset")
        require(not self.cmd("state")["pins"], "Release and reset retained resources")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--report", type=Path, default=Path("artifacts/hardware-smoke.json"))
    args = parser.parse_args()
    device = Device(args.port)
    try:
        smoke = Smoke(device)
        cases = [smoke.protocol, smoke.gpio, smoke.analog, smoke.pwm, smoke.i2c,
                 smoke.spi, smoke.uart, smoke.conflict, smoke.coexist, smoke.recovery]
        results = []
        for index in range(args.rounds):
            for case in cases:
                started = time.monotonic()
                sent = device.requests
                error = None
                try:
                    smoke.cmd("reset")
                    case(index)
                    smoke.cmd("reset")
                    require(not smoke.cmd("state")["pins"], "Resource leak after case")
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                record = {
                    "round": index + 1, "case": case.__name__, "ok": error is None,
                    "commands": device.requests - sent,
                    "ms": round(1000 * (time.monotonic() - started)), "error": error,
                }
                results.append(record)
                print(f"{index + 1:02} {case.__name__:<10} {error or 'PASS'}", flush=True)
        passed = sum(result["ok"] for result in results)
        report = {
            "port": args.port, "device": smoke.info, "caps": smoke.caps,
            "qualified_gpios": smoke.pins, "rounds": args.rounds, "passed": passed,
            "total": len(results), "wire_requests": device.requests, "cases": results,
            "i2c_scope": "Master scan, NACK, custom phases, and slave buffers without jumpers.",
            "adc_scope": "Physical ADC samples with no external calibrated voltage source.",
            "spi_scope": "On-chip GPIO matrix links both independent SPI controllers.",
            "uart_scope": "On-chip UART hardware loopback.",
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
        print(f"{passed}/{len(results)} passed across {args.rounds} rounds "
              f"({device.requests} frames). {args.report}", flush=True)
        return 0 if passed == len(results) else 1
    finally:
        device.port.close()


if __name__ == "__main__":
    raise SystemExit(main())
