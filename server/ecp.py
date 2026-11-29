"""
ecp.py — host-side client for the ESP32 Control Protocol (ECP).

Talks to an ESP32 running the esp32-mcp firmware over USB serial. Framing is
newline-delimited JSON: requests get a matching response by ``id``, and the
device can push unsolicited ``event`` messages at any time.

Only dependency: pyserial.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional

import serial
from serial.tools import list_ports

__all__ = [
    "ECPError",
    "ECPTimeout",
    "ECPNotConnected",
    "PortInfo",
    "list_candidate_ports",
    "ESP32Device",
]


class ECPError(Exception):
    """The device answered a request with an error."""

    def __init__(self, code: str, message: str, raw: Optional[dict] = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.raw = raw


class ECPTimeout(Exception):
    """No response arrived before the deadline."""


class ECPNotConnected(Exception):
    """The serial port is not open (or could not be opened)."""


# USB-serial bridges commonly found on ESP32 dev boards, and Espressif's own
# native USB. Used to rank auto-detection candidates.
KNOWN_BRIDGES = {
    (0x10C4, 0xEA60): "CP2102/CP2104",
    (0x10C4, 0xEA70): "CP2105",
    (0x10C4, 0xEA71): "CP2108",
    (0x1A86, 0x7523): "CH340",
    (0x1A86, 0x55D4): "CH9102",
    (0x1A86, 0x55D3): "CH9102F",
    (0x0403, 0x6001): "FTDI FT232",
    (0x0403, 0x6015): "FTDI FT231X",
    (0x303A, 0x1001): "Espressif USB-JTAG/Serial",
    (0x303A, 0x0002): "Espressif USB-CDC",
    (0x2341, 0x0043): "Arduino (USB-serial)",
}


class PortInfo:
    def __init__(self, device: str, description: str, hwid: str, vid: Optional[int],
                 pid: Optional[int], serial_number: Optional[str]):
        self.device = device
        self.description = description
        self.hwid = hwid
        self.vid = vid
        self.pid = pid
        self.serial_number = serial_number

    @property
    def is_known_bridge(self) -> bool:
        return (self.vid, self.pid) in KNOWN_BRIDGES

    @property
    def bridge(self) -> Optional[str]:
        return KNOWN_BRIDGES.get((self.vid, self.pid))

    def as_dict(self) -> dict:
        return {
            "device": self.device,
            "description": self.description,
            "hwid": self.hwid,
            "vid": None if self.vid is None else f"0x{self.vid:04x}",
            "pid": None if self.pid is None else f"0x{self.pid:04x}",
            "serial_number": self.serial_number,
            "bridge": self.bridge,
            "likely_esp32": self.is_known_bridge,
        }

    def __repr__(self) -> str:
        return f"<PortInfo {self.device} {self.description!r} bridge={self.bridge}>"


def list_candidate_ports(include_all: bool = False) -> List[PortInfo]:
    """Serial ports, likely ESP32 boards first.

    With ``include_all=False`` (default) only ports that look like a USB-serial
    bridge or a ttyACM/ttyUSB device are returned; built-in UARTs such as
    ``/dev/ttyS0`` or ``/dev/ttyAMA0`` are skipped.
    """
    out: List[PortInfo] = []
    for p in list_ports.comports():
        info = PortInfo(p.device, p.description or "", p.hwid or "", p.vid, p.pid,
                        p.serial_number)
        usb = info.is_known_bridge or "ttyUSB" in p.device or "ttyACM" in p.device
        builtin_uart = p.device.startswith(("/dev/ttyS", "/dev/ttyAMA"))
        if include_all or (usb and not builtin_uart):
            out.append(info)
    out.sort(key=lambda i: (not i.is_known_bridge, i.device))
    return out


class ESP32Device:
    """A connection to one ESP32 running the ECP firmware."""

    def __init__(self, port: Optional[str] = None, baud: int = 115200,
                 response_timeout: float = 3.0, event_buffer: int = 200):
        self.port = port
        self.baud = baud
        self.response_timeout = response_timeout
        self._ser: Optional[serial.Serial] = None
        self._reader: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._id = 0
        self._pending: Dict[int, "queue.Queue[dict]"] = {}
        self._events: Deque[dict] = deque(maxlen=event_buffer)
        self._listeners: List[Callable[[dict], None]] = []
        self._identity: Optional[dict] = None

    # -- lifecycle ---------------------------------------------------------

    @property
    def is_open(self) -> bool:
        return self._ser is not None and self._ser.is_open

    def open(self) -> "ESP32Device":
        if self.is_open:
            return self
        port = self.port or os.environ.get("ESP32_MCP_PORT")
        if not port or port == "auto":
            port = self._autodetect_port()
        self.port = port
        self._ser = serial.Serial()
        self._ser.port = port
        self._ser.baudrate = self.baud
        self._ser.timeout = 0.2
        # Don't hold the board in reset while idle on the auto-reset circuit.
        self._ser.dtr = False
        self._ser.rts = False
        try:
            self._ser.open()
        except serial.SerialException as exc:
            self._ser = None
            raise ECPNotConnected(str(exc)) from exc
        self._ser.reset_input_buffer()
        self._stop.clear()
        self._reader = threading.Thread(target=self._read_loop, name="ecp-reader", daemon=True)
        self._reader.start()
        return self

    def close(self) -> None:
        self._stop.set()
        if self._reader and self._reader.is_alive():
            self._reader.join(timeout=1.0)
        self._reader = None
        if self._ser:
            try:
                self._ser.close()
            except Exception:
                pass
        self._ser = None
        with self._lock:
            for q in self._pending.values():
                q.put({"_closed": True})
            self._pending.clear()

    def __enter__(self) -> "ESP32Device":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    def _autodetect_port(self) -> str:
        candidates = list_candidate_ports()
        if not candidates:
            raise ECPNotConnected(
                "no serial port found; plug in the ESP32 or set ESP32_MCP_PORT")
        # Try each candidate with a quick ping.
        errors = []
        for info in candidates:
            probe = ESP32Device(info.device, baud=self.baud, response_timeout=1.0)
            try:
                probe.open()
                probe.wait_ready(timeout=1.2)
                probe.close()
                return info.device
            except Exception as exc:  # noqa: BLE001 - probing, any failure moves on
                errors.append(f"{info.device}: {exc}")
                probe.close()
        raise ECPNotConnected("no ESP32 answered on any port. Tried: " + "; ".join(errors))

    # -- reader ------------------------------------------------------------

    def _read_loop(self) -> None:
        while not self._stop.is_set() and self._ser is not None and self._ser.is_open:
            try:
                raw = self._ser.readline()
            except (serial.SerialException, OSError):
                break
            if not raw:
                continue
            line = raw.decode("utf-8", "replace").strip()
            if not line or line[0] != "{":
                continue  # boot ROM chatter / partial junk
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "event" in msg:
                self._handle_event(msg)
            elif "id" in msg:
                mid = msg.get("id")
                with self._lock:
                    q = self._pending.get(mid) if isinstance(mid, int) else None
                if q is not None:
                    q.put(msg)
            # else: ignore

    def _handle_event(self, msg: dict) -> None:
        if "ready" in msg.get("event", "") and isinstance(msg.get("data"), dict):
            self._identity = msg["data"]
        self._events.append(msg)
        for fn in list(self._listeners):
            try:
                fn(msg)
            except Exception:  # noqa: BLE001 - a listener must not kill the reader
                pass

    # -- requests ----------------------------------------------------------

    def request(self, cmd: str, params: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        if not self.is_open:
            raise ECPNotConnected("device is not open")
        with self._lock:
            self._id += 1
            mid = self._id
            q: "queue.Queue[dict]" = queue.Queue()
            self._pending[mid] = q
        payload = json.dumps({"id": mid, "cmd": cmd, "params": params or {}},
                             separators=(",", ":")) + "\n"
        try:
            with self._write_lock:
                self._ser.write(payload.encode("utf-8"))
                self._ser.flush()
        except (serial.SerialException, OSError) as exc:
            with self._lock:
                self._pending.pop(mid, None)
            raise ECPNotConnected(str(exc)) from exc

        try:
            msg = q.get(timeout=timeout or self.response_timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(mid, None)
            raise ECPTimeout(f"no response to {cmd!r} within {timeout or self.response_timeout}s")
        finally:
            with self._lock:
                self._pending.pop(mid, None)

        if msg.get("_closed"):
            raise ECPNotConnected("connection closed while waiting for a response")
        if not msg.get("ok", False):
            err = msg.get("error") or {}
            raise ECPError(err.get("code", "error"), err.get("message", "unknown error"), msg)
        return msg.get("result", {})

    def wait_ready(self, timeout: float = 5.0) -> dict:
        """Wait for the device to answer a ping (and capture its identity)."""
        deadline = time.time() + timeout
        last_err: Optional[Exception] = None
        while time.time() < deadline:
            try:
                self.request("ping", timeout=min(1.0, max(0.2, deadline - time.time())))
                if self._identity is None:
                    try:
                        self._identity = self.request("info", timeout=1.0)
                    except (ECPTimeout, ECPError):
                        pass
                return self._identity or {}
            except (ECPTimeout, ECPNotConnected) as exc:
                last_err = exc
                time.sleep(0.2)
        raise ECPTimeout(f"device did not become ready: {last_err}")

    # -- events ------------------------------------------------------------

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        self._listeners.append(fn)

    def drain_events(self) -> List[dict]:
        items = list(self._events)
        self._events.clear()
        return items

    def peek_events(self) -> List[dict]:
        return list(self._events)

    @property
    def identity(self) -> Optional[dict]:
        return self._identity
