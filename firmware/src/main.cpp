/*
 * esp32-mcp firmware — ESP32 Control Protocol (ECP)
 * -------------------------------------------------
 * A tiny, dependency-light command server that lets a host computer (and the
 * MCP bridge in ../server) drive an ESP32 over USB serial.
 *
 * Wire format: newline-delimited JSON, one message per line, 115200 8N1.
 *
 *   request   {"id":1,"cmd":"gpio.write","params":{"pin":2,"value":1}}
 *   response  {"id":1,"ok":true,"result":{"pin":2,"value":1}}
 *   error     {"id":1,"ok":false,"error":{"code":"bad_pin","message":"..."}}
 *   event     {"event":"gpio.change","data":{"pin":4,"value":0}}
 *
 * Build: PlatformIO (see ../platformio.ini) or the Arduino IDE
 *        (board "ESP32 Dev Module", library: ArduinoJson >= 7).
 */

#include <Arduino.h>
#include <ArduinoJson.h>
#include <Wire.h>

#if __has_include(<esp_arduino_version.h>)
#include <esp_arduino_version.h>
#endif

#define ECP_FW_VERSION "1.0.0"
#define ECP_PROTO_VERSION 1

#ifndef ECP_SERIAL_BAUD
#define ECP_SERIAL_BAUD 115200
#endif

// Allow writing/reading pins that are normally reserved (flash, strapping).
// Off by default: a stray write to a flash pin can hang the chip.
#ifndef ECP_ALLOW_RESTRICTED_PINS
#define ECP_ALLOW_RESTRICTED_PINS 0
#endif

#define ECP_MAX_LINE 1024
#define ECP_MAX_PWM 16
#define ECP_MAX_WATCH 16
#define ECP_WATCH_POLL_MS 5

// --------------------------------------------------------------------------
// Pin helpers
// --------------------------------------------------------------------------

static const int ECP_PIN_MAX = 48;

static bool isRestrictedPin(int pin) {
  if (pin < 0 || pin > ECP_PIN_MAX) return true;
#if CONFIG_IDF_TARGET_ESP32
  if (pin >= 6 && pin <= 11) return true;  // SPI flash
#elif CONFIG_IDF_TARGET_ESP32S3
  if (pin >= 26 && pin <= 32) return true; // SPI flash / PSRAM
#ifdef ECP_PSRAM_OCTAL
  if (pin >= 33 && pin <= 37) return true; // extra octal PSRAM data lines
#endif
#elif CONFIG_IDF_TARGET_ESP32C3
  if (pin >= 11 && pin <= 17) return true; // SPI flash
#elif CONFIG_IDF_TARGET_ESP32S2
  if (pin >= 26 && pin <= 32) return true; // SPI flash
#endif
  return false;
}

static bool checkPin(JsonObjectConst params, const char *key, int *out, const char **errCode, const char **errMsg) {
  if (!params[key].is<int>()) {
    *errCode = "missing_pin";
    *errMsg = "a numeric 'pin' is required";
    return false;
  }
  int pin = params[key].as<int>();
  if (pin < 0 || pin > ECP_PIN_MAX) {
    *errCode = "bad_pin";
    *errMsg = "pin out of range";
    return false;
  }
#if !ECP_ALLOW_RESTRICTED_PINS
  if (isRestrictedPin(pin)) {
    *errCode = "restricted_pin";
    *errMsg = "pin is reserved (flash/PSRAM); enable ECP_ALLOW_RESTRICTED_PINS to override";
    return false;
  }
#endif
  *out = pin;
  return true;
}

// --------------------------------------------------------------------------
// PWM (LEDC) slots
// --------------------------------------------------------------------------

struct PwmSlot {
  int pin = -1;
  int channel = -1;
  int resolution = 0;
  bool active = false;
};

static PwmSlot pwmSlots[ECP_MAX_PWM];

static PwmSlot *findPwm(int pin) {
  for (int i = 0; i < ECP_MAX_PWM; i++)
    if (pwmSlots[i].active && pwmSlots[i].pin == pin) return &pwmSlots[i];
  return nullptr;
}

static PwmSlot *freePwm() {
  for (int i = 0; i < ECP_MAX_PWM; i++)
    if (!pwmSlots[i].active) return &pwmSlots[i];
  return nullptr;
}

static int freqToResolution(int freq) {
  // LEDC source clock: 80 MHz. Largest resolution whose max frequency >= freq.
  double maxFreq = 80000000.0 / (double)freq;
  int res = 0;
  while (res < 16 && ((1u << (res + 1)) <= (uint32_t)maxFreq)) res++;
  if (res < 1) res = 1;
  return res;
}

static bool ledcAttachCompat(PwmSlot *s, int freq, int resolution) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  if (!ledcAttach(s->pin, freq, resolution)) return false;
  s->channel = -1;
#else
  if (s->channel < 0) return false;
  ledcSetup(s->channel, freq, resolution);
  ledcAttachPin(s->pin, s->channel);
#endif
  s->resolution = resolution;
  s->active = true;
  return true;
}

static void ledcWriteCompat(PwmSlot *s, uint32_t duty) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcWrite(s->pin, duty);
#else
  ledcWrite(s->channel, duty);
#endif
}

static void ledcDetachCompat(PwmSlot *s) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcDetach(s->pin);
#else
  ledcDetachPin(s->pin);
#endif
  s->active = false;
  s->pin = -1;
  s->channel = -1;
}

static int allocChannel() {
  static int next = 0;
  int ch = next;
  next = (next + 1) % ECP_MAX_PWM;
  return ch;
}

// --------------------------------------------------------------------------
// Pin watch (polled)
// --------------------------------------------------------------------------

struct WatchSlot {
  int pin = -1;
  int last = -1;
  const char *edge = "change";  // rising|falling|change
  bool active = false;
};

static WatchSlot watchSlots[ECP_MAX_WATCH];
static unsigned long lastWatchPoll = 0;
static bool booted = false;

// --------------------------------------------------------------------------
// Output helpers
// --------------------------------------------------------------------------

static void sendEvent(const char *event, JsonObjectConst data) {
  JsonDocument doc;
  doc["event"] = event;
  doc["data"].set(data);
  serializeJson(doc, Serial);
  Serial.print('\n');
}

static void sendOk(JsonVariant id, JsonObjectConst result) {
  JsonDocument doc;
  if (!id.isNull()) doc["id"].set(id); else doc["id"] = (const char *)nullptr;
  doc["ok"] = true;
  if (result.isNull()) doc["result"] = JsonObject();
  else doc["result"].set(result);
  serializeJson(doc, Serial);
  Serial.print('\n');
}

static void sendError(JsonVariant id, const char *code, const char *message) {
  JsonDocument doc;
  if (!id.isNull()) doc["id"].set(id); else doc["id"] = (const char *)nullptr;
  doc["ok"] = false;
  doc["error"]["code"] = code;
  doc["error"]["message"] = message;
  serializeJson(doc, Serial);
  Serial.print('\n');
}

// --------------------------------------------------------------------------
// Commands
// --------------------------------------------------------------------------

typedef void (*Handler)(JsonVariant id, JsonObjectConst params);

static void handlePing(JsonVariant id, JsonObjectConst params) {
  JsonDocument r;
  r["pong"] = true;
  r["uptime_ms"] = millis();
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleInfo(JsonVariant id, JsonObjectConst params) {
  JsonDocument r;
  r["firmware"] = ECP_FW_VERSION;
  r["protocol"] = ECP_PROTO_VERSION;
  r["chip"] = ESP.getChipModel();
  r["cores"] = ESP.getChipCores();
  r["cpu_mhz"] = ESP.getCpuFreqMHz();
  r["flash_bytes"] = (uint32_t)ESP.getFlashChipSize();
  r["free_heap"] = (uint32_t)ESP.getFreeHeap();
  r["sdk"] = ESP.getSdkVersion();
  r["baud"] = ECP_SERIAL_BAUD;
  JsonArray caps = r["capabilities"].to<JsonArray>();
  const char *names[] = {"ping", "info", "gpio.mode", "gpio.write", "gpio.read",
                         "gpio.watch", "adc.read", "pwm.write", "pwm.stop",
                         "servo.write", "tone.play", "tone.stop", "i2c.scan",
                         "i2c.read", "i2c.write", "reboot", "caps"};
  for (auto n : names) caps.add(n);
  JsonArray pins = r["digital_pins"].to<JsonArray>();
  for (int p = 0; p <= ECP_PIN_MAX; p++) {
    if (isRestrictedPin(p)) continue;
    pins.add(p);
  }
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleCaps(JsonVariant id, JsonObjectConst params) {
  JsonDocument r;
  JsonArray cmds = r["commands"].to<JsonArray>();
  const char *names[] = {"ping", "info", "gpio.mode", "gpio.write", "gpio.read",
                         "gpio.watch", "adc.read", "pwm.write", "pwm.stop",
                         "servo.write", "tone.play", "tone.stop", "i2c.scan",
                         "i2c.read", "i2c.write", "reboot", "caps"};
  for (auto n : names) cmds.add(n);
  r["protocol"] = ECP_PROTO_VERSION;
  r["firmware"] = ECP_FW_VERSION;
  r["restricted_pins_allowed"] = (bool)ECP_ALLOW_RESTRICTED_PINS;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleGpioMode(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  const char *mode = params["mode"] | "input";
  if (strcmp(mode, "output") == 0) pinMode(pin, OUTPUT);
  else if (strcmp(mode, "input") == 0) pinMode(pin, INPUT);
  else if (strcmp(mode, "input_pullup") == 0) pinMode(pin, INPUT_PULLUP);
  else if (strcmp(mode, "input_pulldown") == 0) pinMode(pin, INPUT_PULLDOWN);
  else if (strcmp(mode, "analog") == 0) pinMode(pin, ANALOG);
  else return sendError(id, "bad_mode", "mode is one of output,input,input_pullup,input_pulldown,analog");
  JsonDocument r;
  r["pin"] = pin;
  r["mode"] = mode;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleGpioWrite(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  if (!params["value"].is<int>()) return sendError(id, "missing_value", "a numeric 'value' (0 or 1) is required");
  int value = params["value"].as<int>() ? 1 : 0;
  pinMode(pin, OUTPUT);
  digitalWrite(pin, value);
  JsonDocument r;
  r["pin"] = pin;
  r["value"] = value;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleGpioRead(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  JsonDocument r;
  r["pin"] = pin;
  r["value"] = digitalRead(pin) ? 1 : 0;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleGpioWatch(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  bool enable = params["enable"] | true;
  const char *edge = params["edge"] | "change";

  // find existing
  WatchSlot *slot = nullptr;
  for (int i = 0; i < ECP_MAX_WATCH; i++)
    if (watchSlots[i].active && watchSlots[i].pin == pin) { slot = &watchSlots[i]; break; }
  if (!enable) {
    if (slot) { slot->active = false; slot->pin = -1; }
    JsonDocument r; r["pin"] = pin; r["watching"] = false;
    return sendOk(id, r.as<JsonObjectConst>());
  }
  if (!slot) {
    for (int i = 0; i < ECP_MAX_WATCH; i++)
      if (!watchSlots[i].active) { slot = &watchSlots[i]; break; }
  }
  if (!slot) return sendError(id, "watch_full", "too many watched pins");
  pinMode(pin, INPUT_PULLUP);
  slot->pin = pin;
  slot->edge = edge;
  slot->last = digitalRead(pin);
  slot->active = true;
  JsonDocument r; r["pin"] = pin; r["watching"] = true; r["edge"] = edge;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleAdcRead(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  int raw = analogRead(pin);
  JsonDocument r;
  r["pin"] = pin;
  r["raw"] = raw;
  r["millivolts"] = analogReadMilliVolts(pin);
  sendOk(id, r.as<JsonObjectConst>());
}

static void handlePwmWrite(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  int freq = params["freq"] | 5000;
  if (freq < 1 || freq > 40000000) return sendError(id, "bad_freq", "freq must be 1..40000000 Hz");
  int resolution = params["resolution"] | freqToResolution(freq);
  if (resolution < 1 || resolution > 20) return sendError(id, "bad_resolution", "resolution must be 1..20 bits");

  PwmSlot *s = findPwm(pin);
  bool isNew = (s == nullptr);
  if (isNew) {
    s = freePwm();
    if (!s) return sendError(id, "pwm_full", "no free PWM channel");
    s->channel = allocChannel();
    s->pin = pin;
    if (!ledcAttachCompat(s, freq, resolution)) {
      s->active = false; s->pin = -1; s->channel = -1;
      return sendError(id, "pwm_attach_failed", "ledc attach failed (check the pin)");
    }
  } else if ((int)(params["freq"] | 0) != 0 || (int)(params["resolution"] | 0) != 0) {
    // reconfigure
    ledcDetachCompat(s);
    s->channel = allocChannel();
    s->pin = pin;
    if (!ledcAttachCompat(s, freq, resolution))
      return sendError(id, "pwm_attach_failed", "ledc attach failed (check the pin)");
  }

  uint32_t maxDuty = (1u << resolution) - 1;
  double duty = params["duty"] | 0.0;
  uint32_t dutyVal;
  if (duty <= 1.0 && duty >= 0.0 && !params["duty"].is<int>()) {
    dutyVal = (uint32_t)(duty * maxDuty);  // fractional = ratio
  } else {
    dutyVal = (uint32_t)duty;              // integer = raw count
  }
  if (dutyVal > maxDuty) dutyVal = maxDuty;
  ledcWriteCompat(s, dutyVal);

  JsonDocument r;
  r["pin"] = pin;
  r["freq"] = freq;
  r["resolution"] = resolution;
  r["duty"] = dutyVal;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handlePwmStop(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  PwmSlot *s = findPwm(pin);
  if (s) ledcDetachCompat(s);
  JsonDocument r; r["pin"] = pin; r["stopped"] = true;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleServoWrite(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  double angle = params["angle"] | 0.0;
  if (angle < 0) angle = 0;
  if (angle > 180) angle = 180;
  int minUs = params["min_us"] | 500;
  int maxUs = params["max_us"] | 2500;
  int pulseUs = minUs + (int)((maxUs - minUs) * (angle / 180.0));

  PwmSlot *s = findPwm(pin);
  if (!s) {
    s = freePwm();
    if (!s) return sendError(id, "pwm_full", "no free PWM channel");
    s->channel = allocChannel();
    s->pin = pin;
    if (!ledcAttachCompat(s, 50, 16))
      return sendError(id, "pwm_attach_failed", "ledc attach failed (check the pin)");
  }
  uint32_t duty = (uint32_t)((double)pulseUs / 20000.0 * 65535.0);
  ledcWriteCompat(s, duty);
  JsonDocument r; r["pin"] = pin; r["angle"] = angle; r["pulse_us"] = pulseUs;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleTonePlay(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  int freq = params["freq"] | 440;
  if (freq < 20 || freq > 20000) return sendError(id, "bad_freq", "freq must be 20..20000 Hz");
  PwmSlot *s = findPwm(pin);
  if (!s) {
    s = freePwm();
    if (!s) return sendError(id, "pwm_full", "no free PWM channel");
    s->channel = allocChannel();
    s->pin = pin;
    if (!ledcAttachCompat(s, freq, freqToResolution(freq)))
      return sendError(id, "pwm_attach_failed", "ledc attach failed (check the pin)");
  }
  uint32_t maxDuty = (1u << s->resolution) - 1;
  ledcWriteCompat(s, maxDuty / 2);
  JsonDocument r; r["pin"] = pin; r["freq"] = freq;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleToneStop(JsonVariant id, JsonObjectConst params) {
  const char *code = nullptr, *msg = nullptr;
  int pin;
  if (!checkPin(params, "pin", &pin, &code, &msg)) return sendError(id, code, msg);
  PwmSlot *s = findPwm(pin);
  if (s) ledcDetachCompat(s);
  JsonDocument r; r["pin"] = pin; r["stopped"] = true;
  sendOk(id, r.as<JsonObjectConst>());
}

static bool beginI2c(int sda, int scl) {
  static int curSda = -1, curScl = -1;
  if (sda == curSda && scl == curScl) return true;
  Wire.end();
  if (!Wire.begin(sda, scl)) return false;
  curSda = sda; curScl = scl;
  return true;
}

static void handleI2cScan(JsonVariant id, JsonObjectConst params) {
  int sda = params["sda"] | 21;
  int scl = params["scl"] | 22;
  if (!beginI2c(sda, scl)) return sendError(id, "i2c_begin_failed", "could not start I2C on those pins");
  JsonDocument r;
  r["sda"] = sda; r["scl"] = scl;
  JsonArray found = r["addresses"].to<JsonArray>();
  for (uint8_t addr = 1; addr < 127; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) found.add(addr);
  }
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleI2cRead(JsonVariant id, JsonObjectConst params) {
  int sda = params["sda"] | 21;
  int scl = params["scl"] | 22;
  int addr = params["address"] | -1;
  int len = params["length"] | 1;
  if (addr < 0 || addr > 127) return sendError(id, "bad_address", "address must be 1..127");
  if (len < 1 || len > 128) return sendError(id, "bad_length", "length must be 1..128");
  if (!beginI2c(sda, scl)) return sendError(id, "i2c_begin_failed", "could not start I2C");
  if (params["register"].is<int>()) {
    Wire.beginTransmission(addr);
    Wire.write((uint8_t)params["register"].as<int>());
    Wire.endTransmission(false);
  }
  int got = Wire.requestFrom(addr, len);
  JsonDocument r;
  r["sda"] = sda; r["scl"] = scl; r["address"] = addr;
  JsonArray data = r["data"].to<JsonArray>();
  for (int i = 0; i < got; i++) data.add(Wire.read() & 0xFF);
  r["read"] = got;
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleI2cWrite(JsonVariant id, JsonObjectConst params) {
  int sda = params["sda"] | 21;
  int scl = params["scl"] | 22;
  int addr = params["address"] | -1;
  if (addr < 0 || addr > 127) return sendError(id, "bad_address", "address must be 1..127");
  if (!params["data"].is<JsonArrayConst>()) return sendError(id, "missing_data", "'data' must be an array of bytes");
  if (!beginI2c(sda, scl)) return sendError(id, "i2c_begin_failed", "could not start I2C");
  JsonArrayConst data = params["data"].as<JsonArrayConst>();
  if (data.size() > 128) return sendError(id, "bad_data", "at most 128 bytes");
  Wire.beginTransmission(addr);
  if (params["register"].is<int>()) Wire.write((uint8_t)params["register"].as<int>());
  for (JsonVariantConst v : data) Wire.write((uint8_t)v.as<int>());
  uint8_t err = Wire.endTransmission();
  if (err != 0) return sendError(id, "i2c_error", "device did not acknowledge");
  JsonDocument r; r["address"] = addr; r["bytes"] = (int)data.size();
  sendOk(id, r.as<JsonObjectConst>());
}

static void handleReboot(JsonVariant id, JsonObjectConst params) {
  JsonDocument r; r["rebooting"] = true;
  sendOk(id, r.as<JsonObjectConst>());
  Serial.flush();
  delay(150);
  ESP.restart();
}

// --------------------------------------------------------------------------
// Dispatch
// --------------------------------------------------------------------------

static void dispatch(const char *cmd, JsonVariant id, JsonObjectConst params) {
  struct Entry { const char *name; Handler fn; };
  static const Entry table[] = {
      {"ping", handlePing},       {"info", handleInfo},         {"caps", handleCaps},
      {"gpio.mode", handleGpioMode}, {"gpio.write", handleGpioWrite}, {"gpio.read", handleGpioRead},
      {"gpio.watch", handleGpioWatch}, {"adc.read", handleAdcRead},
      {"pwm.write", handlePwmWrite}, {"pwm.stop", handlePwmStop},
      {"servo.write", handleServoWrite}, {"tone.play", handleTonePlay},
      {"tone.stop", handleToneStop}, {"i2c.scan", handleI2cScan},
      {"i2c.read", handleI2cRead},   {"i2c.write", handleI2cWrite},
      {"reboot", handleReboot},
  };
  for (const auto &e : table) {
    if (strcmp(e.name, cmd) == 0) { e.fn(id, params); return; }
  }
  sendError(id, "unknown_command", "no such command; call 'caps' for the list");
}

// --------------------------------------------------------------------------
// Setup / loop
// --------------------------------------------------------------------------

static String lineBuf;

static void pollWatches() {
  if (millis() - lastWatchPoll < ECP_WATCH_POLL_MS) return;
  lastWatchPoll = millis();
  for (int i = 0; i < ECP_MAX_WATCH; i++) {
    WatchSlot &w = watchSlots[i];
    if (!w.active) continue;
    int v = digitalRead(w.pin) ? 1 : 0;
    if (v == w.last) continue;
    bool rising = (v == 1 && w.last == 0);
    bool falling = (v == 0 && w.last == 1);
    bool report = (strcmp(w.edge, "change") == 0) ||
                  (strcmp(w.edge, "rising") == 0 && rising) ||
                  (strcmp(w.edge, "falling") == 0 && falling);
    w.last = v;
    if (report) {
      JsonDocument d;
      d["pin"] = w.pin;
      d["value"] = v;
      d["edge"] = rising ? "rising" : "falling";
      d["uptime_ms"] = millis();
      sendEvent("gpio.change", d.as<JsonObjectConst>());
    }
  }
}

void setup() {
  Serial.begin(ECP_SERIAL_BAUD);
  lineBuf.reserve(ECP_MAX_LINE);
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR < 3
  analogReadResolution(12);
#endif
  delay(50);
  JsonDocument hello;
  hello["firmware"] = ECP_FW_VERSION;
  hello["protocol"] = ECP_PROTO_VERSION;
  hello["chip"] = ESP.getChipModel();
  hello["baud"] = ECP_SERIAL_BAUD;
  sendEvent("ready", hello.as<JsonObjectConst>());
  booted = true;
}

void loop() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (lineBuf.length() == 0) continue;
      JsonDocument doc;
      DeserializationError err = deserializeJson(doc, lineBuf);
      lineBuf = "";
      if (err) { sendError(JsonVariant(), "bad_json", err.c_str()); continue; }
      JsonVariant id = doc["id"];
      const char *cmd = doc["cmd"] | "";
      if (strlen(cmd) == 0) { sendError(id, "missing_cmd", "a 'cmd' string is required"); continue; }
      JsonObjectConst params = doc["params"].as<JsonObjectConst>();
      JsonDocument pdoc;
      if (params.isNull()) { pdoc.to<JsonObject>(); params = pdoc.as<JsonObjectConst>(); }
      dispatch(cmd, id, params);
    } else if (lineBuf.length() < ECP_MAX_LINE - 1) {
      lineBuf += c;
    } else {
      lineBuf = "";
      sendError(JsonVariant(), "line_too_long", "request exceeded the maximum line length");
    }
  }
  pollWatches();
}
