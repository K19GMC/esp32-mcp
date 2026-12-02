# esp32-mcp

Let an AI agent control an ESP32 over USB.

Plug an ESP32 into the computer that runs your agent, flash this firmware, and
register the MCP server. The agent then gets tools to read and write pins, drive
PWM/servos/tone, read analog inputs, scan and talk to I²C devices, and react to
button or sensor changes as events.

```
┌────────────┐   MCP (stdio)   ┌──────────────┐   USB serial    ┌────────────┐
│   Agent    │ ───────────────►│  esp32-mcp   │ ───────────────►│   ESP32    │
│ (OpenCode, │                 │  MCP server  │  JSON lines     │  firmware  │
│ Claude Code)│◄─────────────── │  (Python)    │ ◄───────────────│  (ECP)     │
└────────────┘   tool results  └──────────────┘    115200 8N1   └────────────┘
```

Two halves:

- **`firmware/`** — an Arduino sketch for any ESP32 (classic, S3, C3, S2) that
  speaks **ECP**, a tiny newline-delimited JSON protocol over the serial port.
- **`server/`** — a Python **MCP server** that finds the board, translates MCP
  tool calls into ECP commands, and streams pin-change events back to the agent.

No ESP32 drivers beyond the usual USB-serial bridge (CP210x, CH340, FTDI, or the
chip's native USB) are needed.

---

## 1. Hardware

Any ESP32 dev board with a USB port. You need a **data** USB cable (some are
charge-only).

| board | flash env | notes |
|---|---|---|
| ESP32 DevKit (WROOM-32) | `esp32dev` | most common, CP2102/CH340 UART bridge |
| ESP32-S3-DevKitC-1 | `esp32-s3-devkitc-1` | native USB, no bridge chip |
| ESP32-S3 SuperMini | `esp32-s3-supermini` | 4 MB flash, native USB only (USB CDC on boot), LED on GPIO48 |
| ESP32-C3-DevKitM-1 | `esp32-c3-devkitm-1` | native USB |
| M5StickC S3 (StickS3) | `m5stack-sticks3` | 8 MB flash + 8 MB octal PSRAM, native USB only — flashed with USB CDC on boot |
| anything else ESP32 | your own env | set `board = ...` in `platformio.ini` |

Typical wiring for the examples below:

| use | pin | detail |
|---|---|---|
| status LED (built-in) | `2` on most devkits | or `48` on S3, `8` on C3 |
| PWM / LED dimming | `5` | any output-capable pin |
| servo | `13` | signal wire; power the servo separately |
| analog input | `34` (input-only) | 0–3.3 V |
| I²C | `SDA 21`, `SCL 22` | plus `3V3` and `GND` |
| button / sensor | `4` | wire to GND, use `input_pullup` |

On the M5StickC S3 those same GPIO numbers are used; its Grove/expansion pins
are labelled on the board. GPIO33–37 are reserved there for octal PSRAM, and a
write to them is refused unless `ECP_ALLOW_RESTRICTED_PINS=1` is set.

On the ESP32-S3 SuperMini the side headers are GPIO1–13, 43 and 44; the rest sit
on the underside pads. Its 2 MB PSRAM is quad-SPI, so GPIO33–37 stay usable, and
the WS2812 RGB LED shares GPIO48 with a plain LED — driving 48 lights both.

---

## 2. Flash the firmware

### Browser flasher (no install)

If you have Chrome or Edge, you can flash straight from the web — no toolchain,
no PlatformIO, no `pip`:

**https://k19gmc.github.io/esp32-mcp/**

Pick your board, click *Connect*, then *Flash firmware*. The page loads the same
`bootloader` / `partitions` / `firmware` images from `docs/firmware/`, checks each
one's SHA-256, and writes them with Web Serial. Works over HTTPS only; Safari and
Firefox do not expose the serial port. If detection fails, hold **BOOT** while
plugging the board in to force download mode.

### PlatformIO (recommended for development)

```sh
cd firmware
pio run -e esp32dev -t upload        # match your board's env
```

PlatformIO fetches the toolchain and the one library dependency (ArduinoJson).
On first run this downloads a few hundred MB.

### Arduino IDE

1. Boards Manager → install **esp32** (Espressif).
2. Library Manager → install **ArduinoJson** (v7).
3. Open `firmware/src/main.cpp`, select your board, Upload.

Both baud rates are 115200 8N1.

---

## 3. Install the server

```sh
./scripts/setup.sh          # creates .venv and installs pyserial + mcp
```

Find the board (optional — the server auto-detects):

```sh
./scripts/run.sh --list
# /dev/ttyUSB0    CP2102 USB to UART Bridge Controller    CP2102/CP2104
```

---

## 4. Connect your agent

### OpenCode / Claude Code (stdio)

Add a local MCP server that runs `scripts/run.sh`. For OpenCode, that is an
entry in `opencode.json`:

```json
{
  "mcp": {
    "esp32": {
      "type": "local",
      "command": ["/absolute/path/to/esp32-mcp/scripts/run.sh"],
      "enabled": true
    }
  }
}
```

Claude Code:

```sh
claude mcp add esp32 -- /absolute/path/to/esp32-mcp/scripts/run.sh
```

The tools appear on the agent's next turn. If the board is not attached yet, the
tools still load; each call tells the agent to plug one in.

### Remote (HTTP)

For an agent on another machine — including a hosted agent that cannot see
your USB ports — run the server on the computer with the board and give the
agent a URL it can reach.

The easy path is the tunnel helper:

```sh
./scripts/share.sh            # random private URL, no token
./scripts/share.sh --token    # also require a bearer token
```

It starts the server on `127.0.0.1:8765`, opens a Cloudflare quick tunnel
(no account needed) and prints something like:

```
URL: https://monster-this-label-likewise.trycloudflare.com/mcp-a523420f...
```

Register that as a remote MCP server:

```json
{
  "mcp": {
    "esp32": {
      "type": "remote",
      "url": "https://monster-this-label-likewise.trycloudflare.com/mcp-a523420f...",
      "enabled": true
    }
  }
}
```

With `--token`, add the header `Authorization: Bearer <token>` (the token is
created once in `.esp32-token`).

Things to know:

- **The URL is the credential.** The random path is what keeps strangers out;
  treat the whole URL like a password. Anyone who has it can drive the board.
- **TLS ends at Cloudflare**, so Cloudflare can see the traffic. Use a named
  tunnel with Cloudflare Access, or a VPN, if that matters.
- **The quick-tunnel hostname changes every run.** Keep the window open; for a
  stable address use `cloudflared tunnel` with your own domain, or ngrok with a
  reserved domain, pointed at `http://127.0.0.1:8765`.
- **Best option when you can choose:** run the agent on the same computer as the
  board and use stdio. No tunnel, no URL, nothing exposed.

Raw server form, without the helper:

```sh
./scripts/run.sh --transport streamable-http --host 127.0.0.1 --http-port 8765 \
  --path /mcp --token "$(cat .esp32-token)"
```

`--transport sse` is still available for older clients. Never bind `0.0.0.0`
without a token on an untrusted network: the HTTP transport can drive real
hardware.


---

## 5. Tools the agent gets

| tool | does |
|---|---|
| `list_serial_ports` | find boards (ESP32-like ports first) |
| `connect` / `disconnect` / `connection_status` | manage the link |
| `device_info` / `ping` / `capabilities` | chip, firmware, heap, command list |
| `gpio_set_mode` | `output`, `input`, `input_pullup`, `input_pulldown`, `analog` |
| `gpio_write` / `gpio_read` | drive or read a digital pin |
| `gpio_watch` | emit events on a pin's `change` / `rising` / `falling` edge |
| `adc_read` | analog read: raw counts + millivolts |
| `pwm_write` / `pwm_stop` | LEDC PWM, `duty` as a 0–1 fraction (or `raw=True`) |
| `servo_write` | hobby servo 0–180° |
| `tone_play` / `tone_stop` | square-wave tone on a pin |
| `i2c_scan` / `i2c_read` / `i2c_write` | find and talk to I²C devices |
| `get_events` / `wait_for_event` | collect or wait for pin-change events |
| `reboot` | restart the board |
| `raw_request` | send any ECP command with raw JSON params |

A quick session looks like:

```
gpio_set_mode(pin=2, mode="output")
gpio_write(pin=2, value=1)            -> {"pin": 2, "value": 1}
pwm_write(pin=5, freq=1000, duty=0.5) -> {"freq": 1000, "duty": 511, ...}
i2c_scan(sda=21, scl=22)              -> {"addresses": [104, 118]}
gpio_watch(pin=4, edge="falling")     # a button to GND
wait_for_event(pin=4, timeout_ms=10000) -> gpio.change event
```

---

## 6. The ECP protocol

One JSON message per line, `\n` terminated, at 115200 baud.

```
-> {"id":1,"cmd":"gpio.write","params":{"pin":2,"value":1}}
<- {"id":1,"ok":true,"result":{"pin":2,"value":1}}
<- {"id":2,"ok":false,"error":{"code":"restricted_pin","message":"..."}}
<- {"event":"gpio.change","data":{"pin":4,"value":0,"edge":"falling"}}
```

On boot the board emits `{"event":"ready", ...}` with its identity. Requests are
matched to responses by `id`; events arrive at any time.

Commands: `ping`, `info`, `caps`, `gpio.mode`, `gpio.write`, `gpio.read`,
`gpio.watch`, `adc.read`, `pwm.write`, `pwm.stop`, `servo.write`, `tone.play`,
`tone.stop`, `i2c.scan`, `i2c.read`, `i2c.write`, `reboot`.

The `server/ecp.py` client is a small, standalone implementation of this protocol
if you want to drive the board from your own Python.

---

## 7. Safety

- **Reserved pins are refused.** Pins wired to SPI flash/PSRAM (e.g. GPIO 6–11 on
  the classic ESP32) are rejected by default; writing one can hang the chip.
  Override with `-DECP_ALLOW_RESTRICTED_PINS=1` only if you know why.
- **The agent can drive real hardware.** A GPIO can switch a relay or motor
  driver. Keep high-voltage or mains loads behind proper isolation and review
  what the agent is about to do.
- **Local by default.** The server speaks stdio; it opens no network port unless
  you ask for `--transport streamable-http`, which has no authentication.

---

## 8. Test it without hardware

The whole stack runs against a simulated ESP32 on a pseudo-terminal:

```sh
./scripts/test.sh
# tools exposed (24): adc_read, capabilities, connect, ...
# 24 passed, 0 failed
```

Or run the simulator standalone and point the server at it:

```sh
./scripts/sim.sh                 # prints: Simulated ESP32 (esp32) on: /dev/pts/3
ESP32_MCP_PORT=/dev/pts/3 ./scripts/run.sh --port /dev/pts/3
```

---

## 9. Troubleshooting

| symptom | fix |
|---|---|
| `no serial port found` | check the cable is data-capable; `./scripts/run.sh --list` |
| permission denied on the port (Linux) | add yourself to the `dialout` group and log back in: `sudo usermod -aG dialout $USER` |
| board reboots when the agent connects | normal on auto-reset boards; the server waits for `ready` |
| no reply / timeouts | wrong port, or another program (serial monitor) holds it |
| S3/C3 not detected | use a data cable on the **native USB** port; some boards need `USB CDC On Boot` enabled |
| `restricted_pin` error | that pin is reserved; pick another or enable the override |

## Layout

```
esp32-mcp/
├── firmware/            # Arduino sketch + PlatformIO project (ECP)
│   ├── platformio.ini
│   └── src/main.cpp
├── server/
│   ├── esp32_mcp.py     # MCP server (stdio/HTTP)
│   ├── ecp.py           # host client for the ECP protocol
│   ├── sim.py           # simulated ESP32 (pseudo-terminal)
│   ├── test_mcp_e2e.py  # end-to-end test, no hardware
│   └── requirements.txt
└── scripts/             # setup.sh, run.sh, share.sh, sim.sh, test.sh
```

## License

MIT — see [LICENSE](LICENSE).
