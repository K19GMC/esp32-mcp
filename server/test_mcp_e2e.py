#!/usr/bin/env python3
"""
End-to-end test: a real MCP client talks to the esp32-mcp server, which talks
to the simulated ESP32 over a pseudo-terminal. No hardware needed.

    ../.venv/bin/python test_mcp_e2e.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from sim import SimulatedESP32  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "esp32_mcp.py")

_passed = 0
_failed = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed += 1
        print(f"  FAIL  {label} {detail}")


def payload(result) -> dict:
    sc = getattr(result, "structuredContent", None)
    if sc:
        return sc
    for c in getattr(result, "content", []) or []:
        text = getattr(c, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"_text": text}
    return {}


async def run() -> int:
    sim, path = SimulatedESP32.create_pair(chip="esp32")
    print(f"simulated ESP32 on {path}\n")

    env = dict(os.environ)
    env["ESP32_MCP_PORT"] = path
    env["ESP32_MCP_BAUD"] = "115200"
    params = StdioServerParameters(command=sys.executable, args=[SERVER], env=env)

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            print(f"tools exposed ({len(names)}): {', '.join(sorted(names))}\n")

            for want in ("list_serial_ports", "connect", "gpio_write", "gpio_read",
                         "adc_read", "pwm_write", "servo_write", "i2c_scan",
                         "gpio_watch", "wait_for_event", "get_events", "device_info"):
                check(f"tool present: {want}", want in names)

            st = payload(await session.call_tool("connection_status", {}))
            check("starts disconnected", st.get("connected") is False, str(st))

            pong = payload(await session.call_tool("ping", {}))
            check("ping auto-connects", pong.get("pong") is True, str(pong))

            info = payload(await session.call_tool("device_info", {}))
            check("device_info reports firmware", info.get("firmware") == "1.0.0", str(info))

            w = payload(await session.call_tool("gpio_write", {"pin": 2, "value": 1}))
            check("gpio_write", w.get("value") == 1, str(w))
            r = payload(await session.call_tool("gpio_read", {"pin": 2}))
            check("gpio_read sees write", r.get("value") == 1, str(r))

            adc = payload(await session.call_tool("adc_read", {"pin": 34}))
            check("adc_read returns millivolts", "millivolts" in adc, str(adc))

            pwm = payload(await session.call_tool(
                "pwm_write", {"pin": 5, "freq": 1000, "duty": 0.5}))
            check("pwm_write 50%", pwm.get("duty") == 511, str(pwm))

            servo = payload(await session.call_tool("servo_write", {"pin": 13, "angle": 90}))
            check("servo_write 90deg", servo.get("pulse_us") == 1500, str(servo))

            scan = payload(await session.call_tool("i2c_scan", {"sda": 21, "scl": 22}))
            check("i2c_scan finds devices", 104 in scan.get("addresses", []), str(scan))

            # events: watch a pin, inject a change, receive it over MCP
            payload(await session.call_tool("gpio_watch", {"pin": 4, "edge": "change"}))
            payload(await session.call_tool("get_events", {"clear": True}))
            sim.inject_change(4, 1)
            ev = payload(await session.call_tool(
                "wait_for_event", {"pin": 4, "timeout_ms": 3000}))
            got = ev.get("event") or {}
            check("wait_for_event receives gpio.change",
                  got.get("event") == "gpio.change"
                  and got.get("data", {}).get("value") == 1, str(ev))

            err = await session.call_tool("gpio_write", {"pin": 7, "value": 1})
            ep = payload(err)
            check("restricted pin is refused",
                  str(ep.get("code", ep)).lower().find("restricted") >= 0
                  or "restricted" in json.dumps(ep).lower(), str(ep))

            disc = payload(await session.call_tool("disconnect", {}))
            check("disconnect", disc.get("connected") is False, str(disc))

    sim.stop()
    print(f"\n{_passed} passed, {_failed} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
