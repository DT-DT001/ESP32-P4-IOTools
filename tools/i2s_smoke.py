"""Exercise ESP32-P4 I2S controllers through the GPIO matrix loopback and DMA."""

import argparse
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path
import time

import serial

if __package__:
    from .smoke import Device, require
else:
    from smoke import Device, require


def sample_bytes(size, seed):
    return bytes((index * 37 + seed * 19 + 1) % 256 for index in range(size))


class SocketDevice(Device):
    def __init__(self, url):
        self.port = serial.serial_for_url(url, baudrate=115200, timeout=0.10, write_timeout=5)
        self.request_id = 0
        self.requests = 0
        self.port.reset_input_buffer()


class I2sSmoke:
    def __init__(self, device, pins, emulator=False):
        self.device = device
        self.cmd = device.cmd
        self.emulator = emulator
        self.bclk, self.ws, self.data, self.aux, self.mclk = pins
        self.info = self.cmd("ping")
        require(self.info.get("chip") == "ESP32-P4" and self.info.get("protocol") == 1, self.info)
        self.caps = self.cmd("caps")
        require(self.caps.get("i2s_ports") == [0, 1, 2], f"Expected ESP32-P4 I2S0-2: {self.caps.get('i2s_ports')}")
        available = set(self.caps["pins"])
        require(set(pins) <= available, f"Unavailable GPIOs: {sorted(set(pins) - available)}")
        state = self.cmd("state")
        self.original_pins = state["pins"]
        require(not (set(map(str, pins)) & self.original_pins.keys()),
                f"One or more I2S test GPIOs are in use: {self.original_pins}")
        require(not any(key.startswith("i2s:") for key in state["resources"]),
                "Release any active I2S controllers before running the I2S smoke cases.")
        if not emulator:
            for pin in pins:
                for pull, level in (("down", 0), ("up", 1)):
                    with self.resource(f"gpio:{pin}", "gpio.config", pin=pin, mode="in", pull=pull):
                        result = self.cmd("gpio.read", pin=pin)
                        require(result["level"] == level, f"Test GPIO{pin} did not follow its internal {pull} pull: {result}")
        self.resource_state()

    @contextmanager
    def resource(self, owner, command, **fields):
        result = self.cmd(command, **fields)
        try:
            yield result
        finally:
            self.device.release(owner)

    def audio(self, port, **fields):
        return self.resource(f"i2s:{port}", "i2s.config", **self.config(port, **fields))

    def config(self, port, *, direction="tx", mode="std", role="master", loopback=False, **extra):
        fields = {
            "port": port, "mode": mode, "role": role, "direction": direction,
            "bclk": self.bclk, "ws": self.ws if mode in {"std", "tdm"} else -1, "mclk": -1,
            "dout": -1 if direction == "rx" else self.data,
            "din": ((self.data if direction == "rx" or loopback else self.aux) if direction != "tx" else -1),
            "loopback": loopback,
        }
        fields.update(extra)
        return fields

    def assert_running(self, port, running=True):
        result = self.cmd("i2s.status", port=port)
        require(result.get("configured") is True and result.get("running") is running, result)
        return result

    def resource_state(self):
        state = self.cmd("state")
        require(state["pins"] == self.original_pins, f"GPIO ownership changed: {state['pins']}")
        require(not any(key.startswith("i2s:") for key in state["resources"]), state["resources"])

    def check_boot(self):
        ping = self.cmd("ping")
        require(ping.get("boot_id") == self.info.get("boot_id"), f"Device restarted: {ping}")

    def write(self, port, data):
        result = self.cmd("i2s.write", port=port, data=data.hex(), timeout=250)
        require(result.get("written") == len(data), result)

    def read(self, port, length):
        result = self.cmd("i2s.read", port=port, length=length, timeout=250)
        require(len(bytes.fromhex(result["data"])) == length, result)

    def assert_loopback(self, port, index, frame_bytes, **fields):
        with self.audio(port, direction="duplex", loopback=True, **fields) as configured:
            require(configured.get("frame_bytes") == frame_bytes and configured.get("running") is True, configured)
            for seed in (index + port * 10, index + port * 10 + 53):
                data = sample_bytes(frame_bytes * 24, seed)
                result = self.cmd("i2s.exchange", port=port, data=data.hex(), timeout=250)
                require(bytes.fromhex(result["data"]) == data and result.get("written") == len(data), result)
                require(result.get("matches") is True, result)
            self.assert_running(port)

    def std_loopback(self, port, index):
        rate = (8000, 16000, 48000)[index % 3]
        self.assert_loopback(port, index, 4, format="philips", rate=rate, bits=16, channels=2)

    def std_msb_loopback(self, index):
        self.assert_loopback(index % 3, index, 4, format="msb", rate=48000, bits=16, channels=2)

    def std_pcm_alignment(self, index):
        port = index % 3
        with self.audio(port, format="pcm_short", rate=32000, bits=24, slot_bits=32, channels=2,
                        mclk=self.mclk, mclk_multiple=256) as config:
            require(config.get("frame_bytes") == 6, config)
            data = sample_bytes(24, index)
            self.write(port, data)
            self.cmd("i2s.write", port=port, data=data[:-1].hex(), timeout=100, reject=True)
            self.cmd("i2s.read", port=port, length=6, timeout=100, reject=True)

    def std_mono_widths(self, index):
        port = index % 3
        bits = (8, 16, 24, 32)[index % 4]
        slot = "left" if (index // 4) % 2 == 0 else "right"
        with self.audio(port, bits=bits, slot_bits=32, channels=1, slot=slot, invert_ws=index % 2 == 0) as config:
            require(config.get("frame_bytes") == bits // 8, config)
            self.write(port, sample_bytes(bits // 8 * 18, index))

    def std_slave_clockless(self, index):
        port = index % 3
        with self.audio(port, direction="rx", role="slave", bits=16, channels=2):
            start = time.monotonic()
            result = self.cmd("i2s.read", port=port, length=16, timeout=30, reject=True)
            require(result.get("code") == "ESP_ERR_TIMEOUT", result)
            require(time.monotonic() - start < 1, "Clockless finite read blocked the control link")
            self.assert_running(port)

    def tdm_masked_transmit(self, index):
        port = index % 3
        slots = (4, 8, 16)[index % 3]
        mask = 1 | (1 << (slots - 1))
        format_name = ("philips", "msb", "pcm_short")[index % 3]
        multiple = 768 if slots == 16 else 512
        with self.audio(port, mode="tdm", format=format_name, rate=8000, bits=16, slots=slots,
                        slot_mask=mask, mclk_multiple=multiple) as config:
            require(config.get("frame_bytes") == 4, config)
            self.write(port, sample_bytes(48, index))

    def tdm_pcm_long_loopback(self, index):
        self.assert_loopback(index % 3, index, 8, mode="tdm", format="pcm_long", rate=8000,
                             bits=16, slots=4, slot_mask=15)

    def large_standard_exchange(self, index):
        port = index % 3
        with self.audio(port, direction="duplex", loopback=True, rate=8000) as config:
            limit = self.caps["i2s_max_bytes"]
            data = sample_bytes(limit - limit % config["frame_bytes"], index)
            result = self.cmd("i2s.exchange", port=port, data=data.hex(), timeout=500)
            require(result["matches"] and bytes.fromhex(result["data"]) == data, result)

    def tdm_24bit_dma_alignment(self, index):
        port = index % 3
        active = (9, 11, 13, 15)[index % 4]
        with self.audio(port, mode="tdm", format="pcm_short", rate=8000, bits=24,
                        slots=16, slot_mask=(1 << active) - 1) as config:
            require(config.get("frame_bytes") == active * 3, config)
            self.write(port, sample_bytes(config["frame_bytes"] * 8, index))

    def pdm_raw_master(self, index):
        port = index % 3
        with self.audio(port, mode="pdm_raw", direction="rx", rate=1536000, bits=16, channels=1,
                        slot="left") as config:
            require(config.get("frame_bytes") == 2, config)
            self.read(port, 64)
        with self.audio(port, mode="pdm_raw", rate=1536000, bits=16, channels=1, slot="left") as config:
            require(config.get("frame_bytes") == 2, config)
            self.write(port, sample_bytes(64, index))

    def pdm_pcm_master(self, index):
        with self.audio(0, mode="pdm_pcm", rate=24000, bits=16, channels=1, slot="left") as config:
            require(config.get("frame_bytes") == 2, config)
            self.write(0, sample_bytes(64, index))
        with self.audio(0, mode="pdm_pcm", direction="rx", rate=16000, bits=16, channels=1, slot="left"):
            self.read(0, 64)

    def running_restart(self, index):
        port = index % 3
        with self.audio(port, bits=16, channels=2):
            self.assert_running(port)
            self.cmd("i2s.stop", port=port)
            self.assert_running(port, running=False)
            payload = sample_bytes(16, index)
            self.cmd("i2s.write", port=port, data=payload.hex(), timeout=30, reject=True)
            self.cmd("i2s.start", port=port)
            self.assert_running(port)
            self.write(port, payload)

    def pin_collision(self, index):
        port = index % 3
        owner = f"gpio:{self.data}"
        with self.resource(owner, "gpio.config", pin=self.data, mode="in", pull="down"):
            result = self.cmd("i2s.config", reject=True, **self.config(port))
            require(result.get("code") == "pin_conflict" and result.get("owner") == owner, result)
            state = self.cmd("state")
            require(state["pins"] == {**self.original_pins, str(self.data): owner}, state)
        with self.audio(port):
            result = self.cmd("gpio.config", pin=self.data, mode="in", reject=True)
            require(result.get("code") == "pin_conflict" and result.get("owner") == f"i2s:{port}", result)
            self.assert_running(port)

    def coexistence(self, index):
        port = index % 3
        owner = f"i2s:{port}"
        pwm_port = next(channel for channel in self.caps["ledc_channels"]
                        if f"ledc:{channel}" not in self.original_pins.values())
        gpio = f"gpio:{self.aux}"
        pwm = f"ledc:{pwm_port}"
        with ExitStack() as resources:
            resources.enter_context(self.resource(gpio, "gpio.config", pin=self.aux, mode="in", pull="up"))
            resources.enter_context(self.resource(pwm, "pwm.config", engine="ledc", channel=pwm_port,
                                                  pin=self.mclk, hz=1000, duty=3000, bits=12))
            resources.enter_context(self.audio(port, rate=16000))
            state = self.cmd("state")
            expected = {**self.original_pins, str(self.aux): gpio, str(self.mclk): pwm,
                        str(self.bclk): owner, str(self.ws): owner, str(self.data): owner}
            require(state["pins"] == expected and owner in state["resources"], state)
            level = self.cmd("gpio.read", pin=self.aux).get("level")
            require(level in ((0, 1) if self.emulator else (1,)), state)
            self.write(port, sample_bytes(48, index))

    def invalid_config(self, index):
        port = index % 3
        reserved = self.caps["reserved"][0]
        self.cmd("i2s.config", reject=True, **self.config(-1))
        protected = self.cmd("i2s.config", reject=True, **self.config(port, bclk=reserved))
        require(protected.get("code") == "reserved_pin", protected)
        self.cmd("i2s.config", reject=True, **self.config(port, ws=self.bclk))
        self.cmd("i2s.config", reject=True, **self.config(port, direction="duplex", din=self.data))
        self.cmd("i2s.config", reject=True, **self.config(port, mode="tdm", slots=4, slot_mask=16))
        self.cmd("i2s.config", reject=True, **self.config(port, mode="tdm", slots=16, slot_mask=1,
                                                         bits=16, mclk_multiple=512))
        self.cmd("i2s.config", reject=True, **self.config(2, mode="pdm_pcm"))
        self.cmd("i2s.config", reject=True, **self.config(port, invert_bclk=1))

    def release_and_reconfigure(self, index):
        port = index % 3
        with self.audio(port):
            self.assert_running(port)
        released = self.cmd("i2s.status", port=port)
        require(released.get("configured") is False and released.get("running") is False, released)
        with self.audio(port, dout=self.aux):
            self.assert_running(port)
            state = self.cmd("state")["pins"]
            require(state.get(str(self.aux)) == f"i2s:{port}" and str(self.data) not in state, state)

    def cases(self):
        return [
            *[(f"std_philips_loopback_i2s{port}", lambda index, port=port: self.std_loopback(port, index))
              for port in range(3)],
            *[(test.__name__, test) for test in (
                self.std_msb_loopback, self.std_pcm_alignment, self.std_mono_widths, self.std_slave_clockless,
                self.tdm_masked_transmit, self.tdm_pcm_long_loopback, self.large_standard_exchange,
                self.tdm_24bit_dma_alignment, self.pdm_raw_master, self.pdm_pcm_master,
                self.running_restart, self.pin_collision, self.coexistence, self.invalid_config,
                self.release_and_reconfigure,
            )],
        ]


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Use five free GPIOs with no active driver attached.")
    parser.add_argument("--port", required=True, help="control COM port or socket://host:port")
    parser.add_argument("--emulator", action="store_true", help="label emulated results and omit electrical pull checks")
    parser.add_argument("--pins", type=int, nargs=5, default=(10, 12, 13, 9, 18),
                        metavar=("BCLK", "WS", "DATA", "AUX", "MCLK"))
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--report", type=Path, default=Path("artifacts/i2s-smoke.json"))
    args = parser.parse_args()
    if args.rounds < 1 or len(set(args.pins)) != 5:
        parser.error("use at least one round and five distinct GPIOs")

    results = []
    scope = (
        "Exact STD/TDM samples via internal GPIO-matrix loopback; finite DMA transfers and resource management. "
        "Slave mode checked without external clocks; PDM DMA checked without an external microphone or codec."
    )
    if args.emulator:
        scope += " Execution is emulated, with no physical clock, electrical pin or external device measurements."
    socket = args.port.startswith("socket://")
    report = {
        "port": args.port, "pins": list(args.pins), "rounds": args.rounds, "cases": results,
        "transport": "tcp_serial" if socket else "serial_port", "emulator": args.emulator,
        "electrical_pull_checks": not args.emulator, "scope": scope,
    }
    device = None
    try:
        device = SocketDevice(args.port) if socket else Device(args.port)
        smoke = I2sSmoke(device, args.pins, args.emulator)
        report["device"] = smoke.info
        for index in range(args.rounds):
            smoke.check_boot()
            for name, test in smoke.cases():
                start = time.monotonic()
                sent = device.requests
                error = None
                try:
                    test(index)
                    smoke.resource_state()
                except Exception as caught:
                    error = f"{type(caught).__name__}: {caught}"
                results.append({"round": index + 1, "case": name, "ok": error is None, "error": error,
                                "commands": device.requests - sent, "ms": round((time.monotonic() - start) * 1000)})
                print(f"{index + 1:02} {name:<27} {error or 'PASS'}", flush=True)
        smoke.check_boot()
    except Exception as caught:
        report["run_error"] = f"{type(caught).__name__}: {caught}"
    finally:
        report["passed"] = sum(result["ok"] for result in results)
        report["total"] = len(results)
        report["wire_requests"] = device.requests if device else 0
        if device:
            device.port.close()
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if report.get("run_error"):
        print(report["run_error"], flush=True)
    print(f"{report['passed']}/{report['total']} passed across {args.rounds} requested rounds "
          f"({report['wire_requests']} wire requests). {args.report}", flush=True)
    return 0 if results and report["passed"] == report["total"] and "run_error" not in report else 1


if __name__ == "__main__":
    raise SystemExit(main())
