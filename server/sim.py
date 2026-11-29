"""
sim.py — a software stand-in for the ESP32 running the esp32-mcp firmware.

It speaks the same newline-delimited JSON protocol, so the MCP server and the
tests can run with no hardware attached. It writes to a pseudo-terminal; point
the client at the printed slave path (or let the test harness hand it over).

Run it standalone:

    python sim.py                 # prints the pty path, then serves it
    python sim.py --port /dev/ttyUSB0 --chip "ESP32-S3"

Programmatic use:

    sim, path = SimulatedESP32.create_pair()
    dev = ESP32Device(path).open(); dev.wait_ready()
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import select
import sys
import termios
import threading
import time
from typing import Dict, List, Optional, Set

FW_VERSION = "1.0.0"
PROTO_VERSION = 1

RESTRICTED = {
    "esp32": set(range(6, 12)),
    "esp32-s3": set(range(26, 33)),
    "esp32-c3": set(range(11, 18)),
    "esp32-s2": set(range(26, 33)),
}


def _raw(fd: int) -> None:
    attrs = termios.tcgetattr(fd)
    attrs[0] &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP |
                  termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON)
    attrs[1] &= ~termios.OPOST
    attrs[2] &= ~(termios.CSIZE | termios.PARENB)
    attrs[2] |= termios.CS8
    attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG |
                  termios.IEXTEN)
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


class SimulatedESP32:
    def __init__(self, master_fd: int, chip: str = "esp32", baud: int = 115200):
        self.fd = master_fd
        self.chip = chip
        self.baud = baud
        self.pins: Dict[int, int] = {}
        self.modes: Dict[int, str] = {}
        self.pwm: Dict[int, dict] = {}
        self.watched: Dict[int, dict] = {}
        self.i2c_devices: Set[int] = {0x76, 0x68}  # BME280-ish + MPU-ish
        self.i2c_last_sda = 21
        self.i2c_last_scl = 22
        self._buf = ""
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.start_time = time.time()
        self.restricted = RESTRICTED.get(chip, set(range(6, 12)))

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def create_pair(cls, chip: str = "esp32") -> "tuple[SimulatedESP32, str]":
        master, slave = os.openpty()
        _raw(master)
        _raw(slave)
        name = os.ttyname(slave)
        sim = SimulatedESP32(master, chip=chip)
        sim.slave_fd = slave  # keep open so the pts survives client detach
        sim.start()
        sim.emit_ready()
        return sim, name

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="ecp-sim", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        try:
            os.close(self.fd)
        except OSError:
            pass

    def _write(self, obj: dict) -> None:
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        while True:
            try:
                os.write(self.fd, data)
                return
            except OSError as exc:
                if exc.errno == errno.EAGAIN:
                    time.sleep(0.01)
                    continue
                return

    def emit_ready(self) -> None:
        self._write({"event": "ready", "data": {
            "firmware": FW_VERSION, "protocol": PROTO_VERSION,
            "chip": f"Simulated {self.chip}" if self.chip != "esp32" else "Simulated ESP32",
            "baud": self.baud, "simulated": True}})

    def _loop(self) -> None:
        while not self._stop.is_set():
            r, _, _ = select.select([self.fd], [], [], 0.05)
            if not r:
                continue
            try:
                chunk = os.read(self.fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            self._buf += chunk.decode("utf-8", "replace")
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                line = line.strip()
                if line:
                    self._handle_line(line)

    # -- protocol ----------------------------------------------------------

    def _handle_line(self, line: str) -> None:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            self._write({"id": None, "ok": False,
                         "error": {"code": "bad_json", "message": str(exc)}})
            return
        mid = msg.get("id")
        cmd = msg.get("cmd")
        params = msg.get("params") or {}
        if not cmd:
            self._write({"id": mid, "ok": False, "error": {
                "code": "missing_cmd", "message": "a 'cmd' string is required"}})
            return
        handler = getattr(self, f"_cmd_{cmd.replace('.', '_')}", None)
        if handler is None:
            self._err(mid, "unknown_command", "no such command; call 'caps' for the list")
            return
        try:
            result = handler(params)
        except _CmdError as exc:
            self._err(mid, exc.code, exc.message)
            return
        self._ok(mid, result)

    def _ok(self, mid, result) -> None:
        self._write({"id": mid, "ok": True, "result": result or {}})

    def _err(self, mid, code: str, message: str) -> None:
        self._write({"id": mid, "ok": False, "error": {"code": code, "message": message}})

    def _pin(self, params: dict) -> int:
        if "pin" not in params or not isinstance(params["pin"], int):
            raise _CmdError("missing_pin", "a numeric 'pin' is required")
        pin = params["pin"]
        if pin < 0 or pin > 48:
            raise _CmdError("bad_pin", "pin out of range")
        if pin in self.restricted:
            raise _CmdError("restricted_pin", "pin is reserved (flash/PSRAM)")
        return pin

    # -- commands ----------------------------------------------------------

    def _cmd_ping(self, p):
        return {"pong": True, "uptime_ms": int((time.time() - self.start_time) * 1000)}

    def _cmd_info(self, p):
        return {
            "firmware": FW_VERSION, "protocol": PROTO_VERSION,
            "chip": f"Simulated {self.chip}", "cores": 2, "cpu_mhz": 240,
            "flash_bytes": 4194304, "free_heap": 300000, "sdk": "sim",
            "baud": self.baud, "capabilities": _CAPS,
            "digital_pins": [x for x in range(0, 40) if x not in self.restricted],
            "simulated": True,
        }

    def _cmd_caps(self, p):
        return {"commands": _CAPS, "protocol": PROTO_VERSION, "firmware": FW_VERSION,
                "restricted_pins_allowed": False, "simulated": True}

    def _cmd_gpio_mode(self, p):
        pin = self._pin(p)
        mode = p.get("mode", "input")
        self.modes[pin] = mode
        if mode == "input_pullup":
            self.pins[pin] = 1
        return {"pin": pin, "mode": mode}

    def _cmd_gpio_write(self, p):
        pin = self._pin(p)
        if "value" not in p:
            raise _CmdError("missing_value", "a numeric 'value' (0 or 1) is required")
        before = self.pins.get(pin)
        value = 1 if p["value"] else 0
        self.pins[pin] = value
        self.modes[pin] = "output"
        if pin in self.watched and before is not None and before != value:
            self._emit_change(pin, value)
        return {"pin": pin, "value": value}

    def _cmd_gpio_read(self, p):
        pin = self._pin(p)
        return {"pin": pin, "value": self.pins.get(pin, 0)}

    def _cmd_gpio_watch(self, p):
        pin = self._pin(p)
        enable = p.get("enable", True)
        edge = p.get("edge", "change")
        if not enable:
            self.watched.pop(pin, None)
            return {"pin": pin, "watching": False}
        self.watched[pin] = {"edge": edge, "last": self.pins.get(pin, 1)}
        return {"pin": pin, "watching": True, "edge": edge}

    def _cmd_adc_read(self, p):
        pin = self._pin(p)
        mv = 1234
        return {"pin": pin, "raw": int(mv / 3300 * 4095), "millivolts": mv}

    def _cmd_pwm_write(self, p):
        pin = self._pin(p)
        freq = p.get("freq", 5000)
        res = p.get("resolution", 10)
        duty = p.get("duty", 0)
        maxd = (1 << res) - 1
        dutyval = int(duty * maxd) if isinstance(duty, float) and 0 <= duty <= 1 else int(duty)
        dutyval = max(0, min(dutyval, maxd))
        self.pwm[pin] = {"freq": freq, "resolution": res, "duty": dutyval}
        return {"pin": pin, "freq": freq, "resolution": res, "duty": dutyval}

    def _cmd_pwm_stop(self, p):
        pin = self._pin(p)
        self.pwm.pop(pin, None)
        return {"pin": pin, "stopped": True}

    def _cmd_servo_write(self, p):
        pin = self._pin(p)
        angle = max(0.0, min(180.0, float(p.get("angle", 0))))
        pulse = 500 + int((2500 - 500) * angle / 180.0)
        self.pwm[pin] = {"freq": 50, "resolution": 16, "servo": angle}
        return {"pin": pin, "angle": angle, "pulse_us": pulse}

    def _cmd_tone_play(self, p):
        pin = self._pin(p)
        return {"pin": pin, "freq": p.get("freq", 440)}

    def _cmd_tone_stop(self, p):
        pin = self._pin(p)
        return {"pin": pin, "stopped": True}

    def _cmd_i2c_scan(self, p):
        self.i2c_last_sda = p.get("sda", 21)
        self.i2c_last_scl = p.get("scl", 22)
        return {"sda": self.i2c_last_sda, "scl": self.i2c_last_scl,
                "addresses": sorted(self.i2c_devices)}

    def _cmd_i2c_read(self, p):
        addr = p.get("address", -1)
        if not isinstance(addr, int) or addr < 1 or addr > 127:
            raise _CmdError("bad_address", "address must be 1..127")
        length = p.get("length", 1)
        if addr not in self.i2c_devices:
            raise _CmdError("i2c_error", "device did not acknowledge")
        reg = p.get("register", 0)
        data = [(addr + i + reg) & 0xFF for i in range(length)]
        return {"sda": p.get("sda", 21), "scl": p.get("scl", 22), "address": addr,
                "data": data, "read": len(data)}

    def _cmd_i2c_write(self, p):
        addr = p.get("address", -1)
        if not isinstance(addr, int) or addr < 1 or addr > 127:
            raise _CmdError("bad_address", "address must be 1..127")
        if addr not in self.i2c_devices:
            raise _CmdError("i2c_error", "device did not acknowledge")
        return {"address": addr, "bytes": len(p.get("data", []))}

    def _cmd_reboot(self, p):
        def _later():
            time.sleep(0.1)
            self.emit_ready()
        threading.Thread(target=_later, daemon=True).start()
        return {"rebooting": True}

    # -- test hooks --------------------------------------------------------

    def _emit_change(self, pin: int, value: int) -> None:
        self._write({"event": "gpio.change", "data": {
            "pin": pin, "value": value,
            "edge": "rising" if value else "falling",
            "uptime_ms": int((time.time() - self.start_time) * 1000)}})

    def inject_change(self, pin: int, value: int, respect_edge: bool = True) -> bool:
        """Simulate an external change on a pin (a button, a sensor)."""
        self.pins[pin] = value
        if pin not in self.watched:
            return False
        w = self.watched[pin]
        edge = "rising" if value else "falling"
        if respect_edge and w["edge"] not in ("change", edge):
            return False
        w["last"] = value
        self._emit_change(pin, value)
        return True


class _CmdError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


_CAPS = ["ping", "info", "gpio.mode", "gpio.write", "gpio.read", "gpio.watch",
         "adc.read", "pwm.write", "pwm.stop", "servo.write", "tone.play",
         "tone.stop", "i2c.scan", "i2c.read", "i2c.write", "reboot", "caps"]


def main() -> int:
    ap = argparse.ArgumentParser(description="Simulated ESP32 for esp32-mcp")
    ap.add_argument("--port", help="pty path to serve (default: create a new pty pair)")
    ap.add_argument("--chip", default="esp32", help="esp32, esp32-s3, esp32-c3, esp32-s2")
    ap.add_argument("--baud", type=int, default=115200)
    args = ap.parse_args()

    if args.port:
        fd = os.open(args.port, os.O_RDWR | os.O_NOCTTY)
        _raw(fd)
        sim = SimulatedESP32(fd, chip=args.chip, baud=args.baud)
        sim.start()
        sim.emit_ready()
        name = args.port
    else:
        sim, name = SimulatedESP32.create_pair(chip=args.chip)

    print(f"Simulated ESP32 ({args.chip}) on: {name}", flush=True)
    print("Point ESP32_MCP_PORT at it, or let the server auto-detect it.", flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        sim.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
