"""Verify I2C reads and writes with two wired ESP32-P4 ports."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import time

if __package__:
    from .smoke import Device, require
else:
    from smoke import Device, require


def receive_frame(device, port, expected):
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        result = device.cmd("i2c.slave_read", port=port)
        require(result["dropped"] == 0, result)
        if result["data"]:
            require(bytes.fromhex(result["data"]) == expected, result)
            return
        time.sleep(0.01)
    raise TimeoutError(f"I2C{port} did not receive {expected.hex()}")


def address_bytes(address, bits):
    if bits == 7:
        return bytes([address << 1]), bytes([(address << 1) | 1])
    prefix = 0xF0 | ((address >> 7) & 0x06)
    return bytes([prefix, address & 0xFF]), bytes([prefix | 1])


def test_roles(device, sda, scl, hz, master, bits):
    slave = 1 - master
    address = 0x42 if bits == 7 else 0x242
    transaction = dict(port=master, address=address, address_bits=bits, timeout=300)
    sent = bytes([0x10, 0x00, 0xFF, 0x69, 0x80])
    expected = bytes([0xA5, 0x10, 0x80, 0x00, 0xCF, 0x71])

    def preload():
        result = device.cmd("i2c.slave_write", port=slave, data=expected.hex(), replace=True)
        require(result["written"] == len(expected), result)

    def expect_data(result):
        require(bytes.fromhex(result["data"]) == expected, result)

    with ExitStack() as configured:
        device.cmd("i2c.config", port=master, role="master", sda=sda[master], scl=scl[master],
                   hz=hz, pullup=False, scl_wait_us=15000)
        configured.callback(device.release, f"i2c:{master}")
        device.cmd("i2c.config", port=slave, role="slave", sda=sda[slave], scl=scl[slave],
                   address=address, address_bits=bits, pullup=False)
        configured.callback(device.release, f"i2c:{slave}")

        if bits == 7:
            scan = device.cmd("i2c.scan", port=master, first=address - 1, last=address + 1)
            require(scan["addresses"] == [address], scan)

        written = device.cmd("i2c.transfer", **transaction, data=sent.hex(), length=0)
        require(written["written"] == len(sent), written)
        receive_frame(device, slave, sent)

        preload()
        expect_data(device.cmd("i2c.transfer", **transaction, length=len(expected)))

        preload()
        expect_data(device.cmd("i2c.transfer", **transaction, data=sent.hex(), length=len(expected)))
        receive_frame(device, slave, sent)

        preload()
        write_address, read_address = address_bytes(address, bits)
        ops = [
            {"op": "start"},
            {"op": "write", "data": (write_address + sent).hex()},
            {"op": "start"},
            {"op": "write", "data": read_address.hex()},
            {"op": "read", "length": len(expected)},
            {"op": "stop"},
        ]
        expect_data(device.cmd("i2c.sequence", port=master, ops=ops, timeout=300))
        receive_frame(device, slave, sent)

    still_claimed = device.cmd("state")["pins"]
    require(not (set(still_claimed) & {str(pin) for pin in (*sda, *scl)}), still_claimed)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Join the two SDA pins, join the two SCL pins, and pull up each shared line to the board's 3.3 V rail.",
    )
    parser.add_argument("--port", required=True)
    parser.add_argument("--sda", type=int, nargs=2, metavar=("PORT0", "PORT1"), required=True)
    parser.add_argument("--scl", type=int, nargs=2, metavar=("PORT0", "PORT1"), required=True)
    parser.add_argument("--hz", type=int, default=100000)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    pins = {*args.sda, *args.scl}
    if len(pins) != 4:
        parser.error("supply four distinct GPIO numbers")
    if not 1000 <= args.hz <= 400000 or args.rounds < 1:
        parser.error("use 1000-400000 Hz and at least one round")

    device = Device(args.port)
    cases = []
    try:
        info = device.cmd("ping")
        require(info.get("chip") == "ESP32-P4" and info.get("protocol") == 1, info)
        available = set(device.cmd("caps")["pins"])
        require(pins <= available, f"Unavailable GPIOs: {sorted(pins - available)}")
        occupied = device.cmd("state")["pins"]
        require(not (set(occupied) & {str(pin) for pin in pins}), f"Fixture GPIOs already in use: {occupied}")

        for index in range(args.rounds):
            for master in (0, 1):
                for bits in (7, 10):
                    error = None
                    try:
                        test_roles(device, args.sda, args.scl, args.hz, master, bits)
                    except Exception as caught:
                        error = f"{type(caught).__name__}: {caught}"
                    cases.append({"round": index + 1, "master": master, "address_bits": bits,
                                  "ok": error is None, "error": error})
                    print(f"{index + 1:02} I2C{master} master, {bits}-bit address: {error or 'PASS'}", flush=True)

        passed = sum(case["ok"] for case in cases)
        if args.report:
            result = {"device": info, "port": args.port, "sda": args.sda, "scl": args.scl, "hz": args.hz,
                      "passed": passed, "total": len(cases), "wire_requests": device.requests, "cases": cases}
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"{passed}/{len(cases)} wired I2C fixture cases passed.")
        return 0 if passed == len(cases) else 1
    finally:
        device.port.close()


if __name__ == "__main__":
    raise SystemExit(main())
