#!/usr/bin/env python3
"""
esp32_mcp.py — MCP server that lets an agent control an ESP32 over USB serial.

The ESP32 runs the esp32-mcp firmware (../firmware). Plug the board into the
computer that runs the agent, register this server with the agent, and the
agent gets tools for pins, PWM, ADC, servos, I2C and GPIO-change events.

Run:

    python esp32_mcp.py                 # stdio (how agents launch it)
    python esp32_mcp.py --list          # list serial ports and exit
    ESP32_MCP_PORT=/dev/ttyUSB0 python esp32_mcp.py

The port is auto-detected when ESP32_MCP_PORT is unset. If no board is
attached, the tools still load; each call explains how to connect one.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import secrets
import sys
import threading
import time
from typing import Any, Dict, List, Optional

# Support both the mcp 2.x SDK (MCPServer) and 1.x (FastMCP).
try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except Exception:  # noqa: BLE001 - mcp < 2
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore

try:  # raise a clean tool error (isError + plain reason) in both SDKs
    from mcp.server.mcpserver.exceptions import ToolError
except Exception:  # noqa: BLE001
    try:
        from mcp.server.fastmcp.exceptions import ToolError  # type: ignore
    except Exception:  # noqa: BLE001
        class ToolError(RuntimeError):  # type: ignore
            pass

try:
    from .ecp import (ECPError, ECPNotConnected, ECPTimeout, ESP32Device,
                      list_candidate_ports)
except ImportError:  # run as a plain script
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ecp import (ECPError, ECPNotConnected, ECPTimeout, ESP32Device,
                     list_candidate_ports)

VERSION = "1.0.0"
DEFAULT_BAUD = int(os.environ.get("ESP32_MCP_BAUD", "115200"))


class BearerAuth:
    """ASGI guard for the HTTP transports: require `Authorization: Bearer <token>`."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            headers = dict(scope.get("headers") or [])
            got = headers.get(b"authorization", b"")
            if not secrets.compare_digest(got, self._expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"www-authenticate", b'Bearer realm="esp32-mcp"')]})
                await send({"type": "http.response.body",
                            "body": b'{"error":"unauthorized"}'})
                return
        await self.app(scope, receive, send)



class NoDevice(RuntimeError):
    pass


class Bridge:
    """Holds the single device connection and the event queue."""

    def __init__(self) -> None:
        self.device: Optional[ESP32Device] = None
        self.events: "queue.Queue[dict]" = queue.Queue(maxsize=1000)
        self._lock = threading.Lock()

    # -- connection --------------------------------------------------------

    def connect(self, port: Optional[str] = None, baud: int = DEFAULT_BAUD) -> dict:
        with self._lock:
            if self.device and self.device.is_open:
                return {"connected": True, "port": self.device.port,
                        "already": True, "identity": self.device.identity}
            dev = ESP32Device(port, baud=baud)
            dev.add_listener(self._on_event)
            dev.open()
            identity = dev.wait_ready(timeout=5.0)
            self.device = dev
            return {"connected": True, "port": dev.port, "identity": identity}

    def _on_event(self, msg: dict) -> None:
        try:
            self.events.put_nowait(msg)
        except queue.Full:
            try:
                self.events.get_nowait()
                self.events.put_nowait(msg)
            except queue.Empty:
                pass

    def disconnect(self) -> dict:
        with self._lock:
            if self.device:
                self.device.close()
                self.device = None
            return {"connected": False}

    def require(self) -> ESP32Device:
        if self.device and self.device.is_open:
            return self.device
        # Try a lazy auto-connect so the first tool call just works.
        try:
            self.connect()
            return self.device  # type: ignore[return-value]
        except (ECPNotConnected, ECPTimeout) as exc:
            raise NoDevice(
                "No ESP32 connected. Plug the board in over USB, flash the "
                "esp32-mcp firmware, then call connect (or set ESP32_MCP_PORT). "
                f"Autodetect said: {exc}"
            ) from exc

    def call(self, cmd: str, params: Optional[dict] = None, timeout: float = 5.0) -> dict:
        try:
            return self.require().request(cmd, params, timeout=timeout)
        except NoDevice as exc:
            raise ToolError(str(exc)) from exc
        except ECPError as exc:
            raise ToolError(f"{exc.code}: {exc.message}") from exc
        except (ECPNotConnected, ECPTimeout) as exc:
            raise ToolError(str(exc)) from exc


bridge = Bridge()


def _server() -> _Server:
    s = _Server(
        name="esp32-mcp",
        title="ESP32 controller",
        version=VERSION,
        instructions=(
            "Control an ESP32 plugged into this computer over USB serial. "
            "Call list_serial_ports then connect to attach a board, then use "
            "the gpio/adc/pwm/servo/tone/i2c tools. Use get_events or "
            "wait_for_event to react to pin changes (buttons, sensors)."
        ),
    )

    # -- discovery & connection -------------------------------------------

    @s.tool()
    def list_serial_ports() -> Dict[str, Any]:
        """List serial ports on this computer, ESP32-like boards first."""
        ports = [p.as_dict() for p in list_candidate_ports(include_all=False)]
        return {"ports": ports, "count": len(ports),
                "likely": [p["device"] for p in ports if p["likely_esp32"]]}

    @s.tool()
    def connect(port: Optional[str] = None) -> Dict[str, Any]:
        """Connect to the ESP32. Omit `port` to auto-detect (or use ESP32_MCP_PORT)."""
        try:
            return bridge.connect(port)
        except (ECPNotConnected, ECPTimeout) as exc:
            return {"connected": False, "error": str(exc)}

    @s.tool()
    def disconnect() -> Dict[str, Any]:
        """Close the serial connection to the ESP32."""
        return bridge.disconnect()

    @s.tool()
    def connection_status() -> Dict[str, Any]:
        """Report whether a board is connected, on which port, and its identity."""
        dev = bridge.device
        if dev and dev.is_open:
            return {"connected": True, "port": dev.port, "identity": dev.identity}
        return {"connected": False}

    # -- device ------------------------------------------------------------

    @s.tool()
    def device_info() -> Dict[str, Any]:
        """Chip model, firmware version, heap, SDK and supported commands."""
        return bridge.call("info")

    @s.tool()
    def ping() -> Dict[str, Any]:
        """Round-trip check that the board is alive."""
        return bridge.call("ping")

    @s.tool()
    def capabilities() -> Dict[str, Any]:
        """The command list this firmware supports."""
        return bridge.call("caps")

    # -- GPIO --------------------------------------------------------------

    @s.tool()
    def gpio_set_mode(pin: int, mode: str = "input") -> Dict[str, Any]:
        """Set a pin's mode: output, input, input_pullup, input_pulldown or analog."""
        return bridge.call("gpio.mode", {"pin": pin, "mode": mode})

    @s.tool()
    def gpio_write(pin: int, value: int) -> Dict[str, Any]:
        """Drive a digital pin high (1) or low (0)."""
        return bridge.call("gpio.write", {"pin": pin, "value": 1 if value else 0})

    @s.tool()
    def gpio_read(pin: int) -> Dict[str, Any]:
        """Read a digital pin's value (0 or 1)."""
        return bridge.call("gpio.read", {"pin": pin})

    @s.tool()
    def gpio_watch(pin: int, edge: str = "change", enable: bool = True) -> Dict[str, Any]:
        """Watch a pin for changes and emit events (edge: change, rising, falling)."""
        return bridge.call("gpio.watch", {"pin": pin, "edge": edge, "enable": enable})

    # -- analog / pwm / servo / tone --------------------------------------

    @s.tool()
    def adc_read(pin: int) -> Dict[str, Any]:
        """Read an analog pin: raw counts and millivolts."""
        return bridge.call("adc.read", {"pin": pin})

    @s.tool()
    def pwm_write(pin: int, freq: int = 5000, duty: float = 0.0,
                  resolution: Optional[int] = None, raw: bool = False) -> Dict[str, Any]:
        """Start PWM on a pin.

        `duty` is a fraction 0..1 by default; set `raw=True` to pass a raw
        duty count instead. `resolution` is bits (default: largest that fits
        `freq`)."""
        params: Dict[str, Any] = {"pin": pin, "freq": freq}
        params["duty"] = duty if raw else max(0.0, min(1.0, float(duty)))
        if resolution is not None:
            params["resolution"] = resolution
        return bridge.call("pwm.write", params)

    @s.tool()
    def pwm_stop(pin: int) -> Dict[str, Any]:
        """Stop PWM on a pin."""
        return bridge.call("pwm.stop", {"pin": pin})

    @s.tool()
    def servo_write(pin: int, angle: float) -> Dict[str, Any]:
        """Position a hobby servo on a pin (0..180 degrees)."""
        return bridge.call("servo.write", {"pin": pin, "angle": angle})

    @s.tool()
    def tone_play(pin: int, freq: int = 440) -> Dict[str, Any]:
        """Play a square-wave tone on a pin at `freq` Hz (use tone_stop to stop)."""
        return bridge.call("tone.play", {"pin": pin, "freq": freq})

    @s.tool()
    def tone_stop(pin: int) -> Dict[str, Any]:
        """Stop a tone on a pin."""
        return bridge.call("tone.stop", {"pin": pin})

    # -- I2C ---------------------------------------------------------------

    @s.tool()
    def i2c_scan(sda: int = 21, scl: int = 22) -> Dict[str, Any]:
        """Scan an I2C bus for device addresses."""
        return bridge.call("i2c.scan", {"sda": sda, "scl": scl})

    @s.tool()
    def i2c_read(address: int, length: int = 1, register: Optional[int] = None,
                 sda: int = 21, scl: int = 22) -> Dict[str, Any]:
        """Read bytes from an I2C device, optionally after writing a register byte."""
        params: Dict[str, Any] = {"address": address, "length": length, "sda": sda, "scl": scl}
        if register is not None:
            params["register"] = register
        return bridge.call("i2c.read", params)

    @s.tool()
    def i2c_write(address: int, data: List[int], register: Optional[int] = None,
                  sda: int = 21, scl: int = 22) -> Dict[str, Any]:
        """Write bytes to an I2C device, optionally after a register byte."""
        params: Dict[str, Any] = {"address": address, "data": data, "sda": sda, "scl": scl}
        if register is not None:
            params["register"] = register
        return bridge.call("i2c.write", params)

    # -- events ------------------------------------------------------------

    @s.tool()
    def get_events(clear: bool = True) -> Dict[str, Any]:
        """Return buffered events (pin changes, ready, ...) since the last call."""
        out: List[dict] = []
        while True:
            try:
                out.append(bridge.events.get_nowait())
            except queue.Empty:
                break
        return {"events": out, "count": len(out)}

    @s.tool()
    def wait_for_event(pin: Optional[int] = None, timeout_ms: int = 5000) -> Dict[str, Any]:
        """Wait for a gpio.change event (optionally for a specific pin)."""
        deadline = time.time() + max(0, timeout_ms) / 1000.0
        held: List[dict] = []
        try:
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return {"event": None, "timeout": True, "timeout_ms": timeout_ms}
                try:
                    ev = bridge.events.get(timeout=remaining)
                except queue.Empty:
                    return {"event": None, "timeout": True, "timeout_ms": timeout_ms}
                if ev.get("event") != "gpio.change":
                    held.append(ev)
                    continue
                if pin is None or ev.get("data", {}).get("pin") == pin:
                    return {"event": ev, "timeout": False}
                held.append(ev)
        finally:
            for ev in held:
                bridge._on_event(ev)

    # -- misc --------------------------------------------------------------

    @s.tool()
    def reboot() -> Dict[str, Any]:
        """Reboot the ESP32 (the serial link drops for a moment)."""
        try:
            return bridge.call("reboot")
        except ECPTimeout:
            return {"rebooting": True, "note": "no reply before reboot; expected sometimes"}

    @s.tool()
    def raw_request(command: str, params_json: str = "{}") -> Dict[str, Any]:
        """Escape hatch: send any ECP command with a JSON object of params."""
        try:
            params = json.loads(params_json) if params_json else {}
        except json.JSONDecodeError as exc:
            return {"error": f"params_json is not valid JSON: {exc}"}
        return bridge.call(command, params)

    return s


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="MCP server for ESP32 control")
    ap.add_argument("--list", action="store_true", help="list serial ports and exit")
    ap.add_argument("--all", action="store_true", help="with --list, include built-in UARTs")
    ap.add_argument("--port", help="serial port (default: ESP32_MCP_PORT or auto)")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    ap.add_argument("--transport", default="stdio",
                    choices=["stdio", "sse", "streamable-http"])
    ap.add_argument("--host", default=os.environ.get("ESP32_MCP_HOST", "127.0.0.1"),
                    help="HTTP bind address (default 127.0.0.1)")
    ap.add_argument("--http-port", type=int,
                    default=int(os.environ.get("ESP32_MCP_HTTP_PORT", "8765")),
                    help="HTTP port (default 8765)")
    ap.add_argument("--path", default=os.environ.get("ESP32_MCP_PATH", "/mcp"),
                    help="streamable-http endpoint path (default /mcp)")
    ap.add_argument("--token", default=os.environ.get("ESP32_MCP_TOKEN", ""),
                    help="require 'Authorization: Bearer <token>' on HTTP requests "
                         "(or set ESP32_MCP_TOKEN)")
    args = ap.parse_args(argv)

    if args.list:
        rows = list_candidate_ports(include_all=args.all)
        if not rows:
            print("No USB-serial ports found. Plug in the ESP32 (try --all to see every port).")
        for p in rows:
            print(f"{p.device:24} {p.description:32} {p.bridge or ''}")
        return 0

    if args.port and not os.environ.get("ESP32_MCP_PORT"):
        os.environ["ESP32_MCP_PORT"] = args.port
    if args.baud:
        os.environ["ESP32_MCP_BAUD"] = str(args.baud)

    server = _server()
    if args.transport == "stdio":
        server.run(transport="stdio")
        return 0

    _serve_http(server, args)
    return 0


def _serve_http(server: Any, args: argparse.Namespace) -> None:
    """Serve the MCP endpoint over HTTP, optionally behind a bearer token."""
    import uvicorn

    security = None
    try:
        from mcp.server.transport_security import TransportSecuritySettings
        # A tunnel forwards a Host header we cannot know in advance. Access is
        # guarded by the bind address, the URL path, and an optional bearer
        # token, so the localhost-only Host check is off for HTTP mode.
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    except Exception:  # noqa: BLE001 - older SDK
        security = None

    if args.transport == "sse":
        app = server.sse_app(host=args.host, transport_security=security)
        public_path = "/sse"
    else:
        app = server.streamable_http_app(streamable_http_path=args.path,
                                         host=args.host,
                                         transport_security=security)
        public_path = args.path

    if args.token:
        app.add_middleware(BearerAuth, token=args.token)

    auth = "bearer token required" if args.token else "NO AUTH - trusted networks only"
    print(f"esp32-mcp on http://{args.host}:{args.http_port}{public_path} ({auth})",
          flush=True)
    uvicorn.run(app, host=args.host, port=args.http_port, log_level="info")


if __name__ == "__main__":
    sys.exit(main())
