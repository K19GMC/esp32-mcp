/* esp32-mcp — browser flasher
 * Wraps esptool-js (bundled as the global `ESPTool`) in a small UI.
 * All firmware images are served from ./firmware and verified by SHA-256
 * before anything is written to the board.
 */
(function () {
  "use strict";

  // ---------------------------------------------------------------------------
  // Board catalogue. `files` are written in order; addresses are the standard
  // ESP-IDF / Arduino partition offsets for each chip family.
  //   classic ESP32 : bootloader @ 0x1000
  //   ESP32-S3 / C3 : bootloader @ 0x0
  // ---------------------------------------------------------------------------
  var BOARDS = {
    esp32dev: {
      label: "ESP32 DevKit",
      chip: "ESP32",
      chipLabel: "ESP32 (WROOM-32)",
      note: "CP2102 · CH340 · FTDI",
      led: 2,
      size: 4 * 1024 * 1024,
      files: [
        { name: "bootloader.bin", url: "firmware/esp32dev/bootloader.bin", address: 0x1000, sha256: "f7ec7b7d9026e12dd3616bf79cee0e78974a2605afbc2863fcfb0ac9aeb159d4" },
        { name: "partitions.bin", url: "firmware/esp32dev/partitions.bin", address: 0x8000, sha256: "148b959cbff1c38aa8e1d5c0ba9d612c54997b945e56a63f41223eef650653a1" },
        { name: "firmware.bin", url: "firmware/esp32dev/firmware.bin", address: 0x10000, sha256: "e56dc98df25227031cba30291ad61ff43d1cd3efe03ca7acc54d4cec873ac43d" }
      ]
    },
    "esp32-s3-devkitc-1": {
      label: "ESP32-S3 DevKitC-1",
      chip: "ESP32-S3",
      chipLabel: "ESP32-S3 (N8)",
      note: "8 MB flash · native USB",
      led: 48,
      size: 8 * 1024 * 1024,
      files: [
        { name: "bootloader.bin", url: "firmware/esp32-s3-devkitc-1/bootloader.bin", address: 0x0, sha256: "883bb1e4765f12902e56b4bb901d0504df2ea2396bba8d79a7b29ae87d4b3658" },
        { name: "partitions.bin", url: "firmware/esp32-s3-devkitc-1/partitions.bin", address: 0x8000, sha256: "1d9cca96de0fe07ad7fc0648b9878ddecd9ce565e38b589ad20fea698ed4c80c" },
        { name: "firmware.bin", url: "firmware/esp32-s3-devkitc-1/firmware.bin", address: 0x10000, sha256: "31e1c1797d1813e6f90e17d3c5c7a28e4e6520bc2caf1dbf965c0ffde0257330" }
      ]
    },
    "esp32-s3-supermini": {
      label: "ESP32-S3 SuperMini",
      chip: "ESP32-S3",
      chipLabel: "ESP32-S3 (FH4R2)",
      note: "4 MB flash · native USB",
      led: 48,
      size: 4 * 1024 * 1024,
      files: [
        { name: "bootloader.bin", url: "firmware/esp32-s3-supermini/bootloader.bin", address: 0x0, sha256: "66cf6c060fc857c8ea6d6812aab8e9b27448431846426218b6fb81526b31e564" },
        { name: "partitions.bin", url: "firmware/esp32-s3-supermini/partitions.bin", address: 0x8000, sha256: "148b959cbff1c38aa8e1d5c0ba9d612c54997b945e56a63f41223eef650653a1" },
        { name: "firmware.bin", url: "firmware/esp32-s3-supermini/firmware.bin", address: 0x10000, sha256: "1244ec881492a08f66df92ff576857cbaeac12a8a2bd325d39201905df5f3256" }
      ]
    },
    "esp32-c3-devkitm-1": {
      label: "ESP32-C3 DevKitM-1",
      chip: "ESP32-C3",
      chipLabel: "ESP32-C3 (RISC-V)",
      note: "4 MB flash · native USB",
      led: 8,
      size: 4 * 1024 * 1024,
      files: [
        { name: "bootloader.bin", url: "firmware/esp32-c3-devkitm-1/bootloader.bin", address: 0x0, sha256: "9b2fa5e4af7cf282b2db5ed726b26bcca0aec7946eb3fdacc14444195ba754b3" },
        { name: "partitions.bin", url: "firmware/esp32-c3-devkitm-1/partitions.bin", address: 0x8000, sha256: "148b959cbff1c38aa8e1d5c0ba9d612c54997b945e56a63f41223eef650653a1" },
        { name: "firmware.bin", url: "firmware/esp32-c3-devkitm-1/firmware.bin", address: 0x10000, sha256: "034a0b469b54683e37844d1815718a16ea50adc8f4bf6c98275b8e51dd205665" }
      ]
    },
    "m5stack-sticks3": {
      label: "M5StickC S3",
      chip: "ESP32-S3",
      chipLabel: "ESP32-S3 (N8R8)",
      note: "8 MB flash · 8 MB PSRAM",
      size: 8 * 1024 * 1024,
      files: [
        { name: "bootloader.bin", url: "firmware/m5stack-sticks3/bootloader.bin", address: 0x0, sha256: "883bb1e4765f12902e56b4bb901d0504df2ea2396bba8d79a7b29ae87d4b3658" },
        { name: "partitions.bin", url: "firmware/m5stack-sticks3/partitions.bin", address: 0x8000, sha256: "1d9cca96de0fe07ad7fc0648b9878ddecd9ce565e38b589ad20fea698ed4c80c" },
        { name: "firmware.bin", url: "firmware/m5stack-sticks3/firmware.bin", address: 0x10000, sha256: "36e49a2904d85d0a77462e587e5934c90579245e08de4bbcfbfaa7a8f9ef9ebb" }
      ]
    }
  };

  // ---------------------------------------------------------------------------
  // DOM
  // ---------------------------------------------------------------------------
  var $ = function (id) { return document.getElementById(id); };
  var boardsEl = $("boards");
  var fileListEl = $("fileList");
  var logEl = $("log");
  var supportEl = $("support");
  var connectBtn = $("connectBtn");
  var disconnectBtn = $("disconnectBtn");
  var flashBtn = $("flashBtn");
  var verifyBtn = $("verifyBtn");
  var clearBtn = $("clearBtn");
  var eraseAllEl = $("eraseAll");
  var baudEl = $("baud");
  var connStatusEl = $("connStatus");
  var flashStatusEl = $("flashStatus");
  var overallBar = $("overallBar");
  var overallPct = $("overallPct");
  var overallLabel = $("overallLabel");
  var sizeHint = $("sizeHint");
  var hashNote = $("hashNote");

  // ---------------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------------
  var selected = "esp32dev";
  var grantedPort = null;
  var transport = null;
  var loader = null;
  var chipName = null;
  var busy = false;
  var mismatch = false;
  var fileEls = [];

  var supported = typeof navigator !== "undefined" && "serial" in navigator &&
    typeof window !== "undefined" && !!window.ESPTool;

  // ---------------------------------------------------------------------------
  // Logging
  // ---------------------------------------------------------------------------
  function escapeHtml(s) {
    return s.replace(/[&<>]/g, function (c) {
      return c === "&" ? "&amp;" : c === "<" ? "&lt;" : "&gt;";
    });
  }

  function log(text, cls) {
    if (text === undefined || text === null) return;
    var str = String(text);
    if (str.endsWith("\n")) str = str.slice(0, -1);
    str.split("\n").forEach(function (line) {
      var span = document.createElement("span");
      span.className = "ln" + (cls ? " " + cls : "");
      span.innerHTML = escapeHtml(line) || "&nbsp;";
      logEl.appendChild(span);
    });
    logEl.scrollTop = logEl.scrollHeight;
    // keep the console from growing without bound
    while (logEl.childElementCount > 800) logEl.removeChild(logEl.firstChild);
  }

  // Terminal interface handed to ESPLoader so its own messages land in our console.
  var terminal = {
    clean: function () { logEl.innerHTML = ""; },
    writeLine: function (data) { log(data, "dim"); },
    write: function (data) { log(data, "dim"); }
  };

  function setStatus(el, state, text) {
    el.setAttribute("data-state", state);
    el.querySelector(".label").textContent = text;
  }

  // ---------------------------------------------------------------------------
  // Render boards
  // ---------------------------------------------------------------------------
  function renderBoards() {
    boardsEl.innerHTML = "";
    Object.keys(BOARDS).forEach(function (key) {
      var b = BOARDS[key];
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "board";
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-pressed", key === selected ? "true" : "false");
      btn.dataset.key = key;
      btn.innerHTML =
        '<span class="check"><svg width="11" height="11" viewBox="0 0 24 24" fill="none">' +
        '<path d="M5 13l4 4L19 7" stroke="#05210f" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg></span>' +
        '<div class="b-name">' + b.label + "</div>" +
        '<div class="b-chip">' + b.chipLabel + "</div>" +
        '<div class="b-note">' + b.note + "</div>";
      btn.addEventListener("click", function () { selectBoard(key); });
      boardsEl.appendChild(btn);
    });
  }

  function selectBoard(key) {
    if (busy) return;
    selected = key;
    Array.prototype.forEach.call(boardsEl.children, function (el) {
      el.setAttribute("aria-pressed", el.dataset.key === key ? "true" : "false");
    });
    renderFiles();
    sizeHint.textContent = BOARDS[key].size / (1024 * 1024) + " MB flash";
    updateMismatch();
  }

  // ---------------------------------------------------------------------------
  // Render the file/progress rows
  // ---------------------------------------------------------------------------
  function renderFiles() {
    var board = BOARDS[selected];
    fileListEl.innerHTML = "";
    fileEls = [];
    board.files.forEach(function (f) {
      var row = document.createElement("div");
      row.className = "file";
      row.innerHTML =
        '<span class="f-name">' + f.name + '</span>' +
        '<span class="f-pct">0%</span>' +
        '<span class="f-addr">@ ' + "0x" + f.address.toString(16) + '</span>' +
        '<span class="f-bar"><i></i></span>';
      fileListEl.appendChild(row);
      fileEls.push({
        row: row,
        bar: row.querySelector(".f-bar i"),
        pct: row.querySelector(".f-pct")
      });
    });
    fileListEl.setAttribute("aria-hidden", "false");
    resetProgress();
  }

  function resetProgress() {
    fileEls.forEach(function (fe) {
      fe.row.classList.remove("done");
      fe.bar.style.width = "0%";
      fe.pct.textContent = "0%";
    });
    overallBar.style.width = "0%";
    overallPct.textContent = "0%";
    overallLabel.textContent = "Ready";
  }

  function setOverall(pct, label) {
    overallBar.style.width = pct.toFixed(1) + "%";
    overallPct.textContent = Math.round(pct) + "%";
    if (label) overallLabel.textContent = label;
  }

  // ---------------------------------------------------------------------------
  // Helpers
  // ---------------------------------------------------------------------------
  function fetchBin(url) {
    return fetch(url, { cache: "no-cache" }).then(function (r) {
      if (!r.ok) throw new Error("Could not load " + url + " (HTTP " + r.status + ")");
      return r.arrayBuffer();
    }).then(function (buf) { return new Uint8Array(buf); });
  }

  function sha256hex(bytes) {
    if (!(window.crypto && window.crypto.subtle)) return Promise.resolve(null);
    return window.crypto.subtle.digest("SHA-256", bytes).then(function (h) {
      return Array.prototype.map.call(new Uint8Array(h), function (b) {
        return ("0" + b.toString(16)).slice(-2);
      }).join("");
    });
  }

  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  function setBusy(v) {
    busy = v;
    flashBtn.disabled = v || !loader;
    connectBtn.disabled = v;
    disconnectBtn.disabled = v || !loader;
    verifyBtn.disabled = v;
    Array.prototype.forEach.call(boardsEl.children, function (el) { el.style.pointerEvents = v ? "none" : ""; });
  }

  function updateMismatch() {
    if (!chipName) return;
    var expected = BOARDS[selected].chip;
    mismatch = chipName !== expected;
    flashBtn.innerHTML = mismatch
      ? '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 8v5m0 3.5v.01M10.3 3.9 2.4 17.6a2 2 0 0 0 1.7 3h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg> Flash anyway'
      : '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M13 2 4.5 13H11l-1 9 8.5-11H12l1-9Z" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg> Flash firmware';
    flashBtn.disabled = !loader || busy;
  }

  function getPort() {
    if (grantedPort) return Promise.resolve(grantedPort);
    return navigator.serial.requestPort().then(function (p) { grantedPort = p; return p; });
  }

  // ---------------------------------------------------------------------------
  // Connect
  // ---------------------------------------------------------------------------
  function connect() {
    if (busy || !supported) return;
    log("Requesting serial port…", "in");
    setBusy(true);
    setStatus(connStatusEl, "busy", "Opening port…");

    getPort().then(function (port) {
      transport = new window.ESPTool.Transport(port, false);
      loader = new window.ESPTool.ESPLoader({
        transport: transport,
        baudrate: parseInt(baudEl.value, 10) || 460800,
        terminal: terminal,
        debugLogging: false
      });
      setStatus(connStatusEl, "busy", "Detecting chip…");
      return loader.main("default_reset");
    }).then(function (desc) {
      chipName = (loader && loader.chip && loader.chip.CHIP_NAME) || desc;
      log("Connected: " + chipName, "ok");
      setStatus(connStatusEl, "ok", "Connected · " + chipName);
      setStatus(flashStatusEl, "idle", "Ready to flash");
      updateMismatch();
      if (chipName !== BOARDS[selected].chip) {
        log("Warning: selected profile is " + BOARDS[selected].label + " (" + BOARDS[selected].chip +
            ") but the board reports " + chipName + ". Pick the matching board, or use “Flash anyway”.", "warn");
      }
    }).catch(function (err) {
      log("Connect failed: " + (err && err.message ? err.message : err), "err");
      setStatus(connStatusEl, "err", "Could not connect");
      teardown();
    }).then(function () {
      setBusy(false);
      flushButtons();
    });
  }

  // ---------------------------------------------------------------------------
  // Flash
  // ---------------------------------------------------------------------------
  function flash() {
    if (busy) return;
    if (!loader) { log("Connect the board first.", "err"); return; }
    if (!supported) { log("Web Serial is not available in this browser.", "err"); return; }

    var board = BOARDS[selected];
    setBusy(true);
    resetProgress();
    setStatus(flashStatusEl, "busy", "Preparing images…");
    log("Flash started — " + board.label + " (" + board.chip + ")", "in");

    var sizes = [];
    var fileArray = [];

    // Load + verify every image before writing anything.
    var chain = Promise.resolve();
    board.files.forEach(function (f) {
      chain = chain.then(function () {
        log("Loading " + f.name + " …", "dim");
        return fetchBin(f.url).then(function (bytes) {
          return sha256hex(bytes).then(function (hash) {
            if (hash && hash !== f.sha256) {
              throw new Error("Integrity check failed for " + f.name + " (expected " + f.sha256.slice(0, 12) + "…, got " + hash.slice(0, 12) + "…)");
            }
            if (hash) log("  ✓ " + f.name + "  sha256 " + hash.slice(0, 16) + "…  (" + bytes.length + " bytes)", "ok");
            else log("  · " + f.name + "  (" + bytes.length + " bytes)", "dim");
            fileArray.push({ data: bytes, address: f.address });
            sizes.push(bytes.length);
          });
        });
      });
    });

    chain.then(function () {
      var total = sizes.reduce(function (a, b) { return a + b; }, 0);
      setStatus(flashStatusEl, "busy", "Writing " + (total / 1024).toFixed(0) + " KB…");
      log("Writing to flash at " + parseInt(baudEl.value, 10) + " baud" + (eraseAllEl.checked ? " (full erase)" : "") + " …", "in");
      var nFiles = board.files.length;
      return loader.writeFlash({
        fileArray: fileArray,
        flashMode: "keep",
        flashFreq: "keep",
        flashSize: "keep",
        eraseAll: !!eraseAllEl.checked,
        compress: true,
        reportProgress: function (fileIndex, written, fileTotal) {
          var fe = fileEls[fileIndex];
          if (!fe) return;
          var frac = fileTotal ? Math.min(1, written / fileTotal) : 0;
          fe.bar.style.width = (frac * 100).toFixed(1) + "%";
          fe.pct.textContent = Math.round(frac * 100) + "%";
          if (frac >= 1 && !fe.row.classList.contains("done")) {
            fe.row.classList.add("done");
            log("  ✓ wrote " + board.files[fileIndex].name, "ok");
          }
          setOverall(((fileIndex + frac) / nFiles) * 100, "Writing " + board.files[fileIndex].name);
        }
      });
    }).then(function () {
      fileEls.forEach(function (fe) { fe.row.classList.add("done"); fe.bar.style.width = "100%"; fe.pct.textContent = "100%"; });
      setOverall(100, "Flash complete");
      setStatus(flashStatusEl, "busy", "Resetting board…");
      log("Flash complete — resetting board.", "ok");
      // A board on native USB (S3/C3) can refuse the RTS reset. The flash itself
      // already succeeded, so a reset error must not be reported as a failure.
      return loader.after("hard_reset").catch(function (err) {
        log("  (reset failed: " + (err && err.message ? err.message : err) + " — unplug and replug the board)", "warn");
      });
    }).then(function () {
      return transport.disconnect().catch(function () {});
    }).then(function () {
      loader = null;
      transport = null;
      setStatus(flashStatusEl, "ok", "Done — firmware running");
      setStatus(connStatusEl, "idle", "Port released");
      log("Board reset. Click “Verify board” to read its boot banner, or open the agent setup below.", "ok");
      setBusy(false);
      flushButtons();
    }).catch(function (err) {
      log("Flash failed: " + (err && err.message ? err.message : err), "err");
      setStatus(flashStatusEl, "err", "Flash failed");
      setBusy(false);
      flushButtons();
      teardown();
    });
  }

  function flushButtons() {
    connectBtn.disabled = busy;
    disconnectBtn.disabled = busy || !loader;
    flashBtn.disabled = busy || !loader;
    verifyBtn.disabled = busy;
    if (loader) updateMismatch();
  }

  // ---------------------------------------------------------------------------
  // Verify — reopen at 115200 and listen for the firmware's ready banner
  // ---------------------------------------------------------------------------
  function verify() {
    if (busy) return;
    setBusy(true);
    setStatus(flashStatusEl, "busy", "Listening…");
    log("Opening 115200 8N1 and listening for the boot banner…", "in");

    var port;
    getPort().then(function (p) {
      port = p;
      if (port.readable || port.writable) {
        // still held by a previous transport — nothing to do but try again
        throw new Error("port is still open; press Disconnect, then try again");
      }
      // Try to reset the board so it re-emits its ready line (classic boards only).
      return port.open({ baudRate: 115200, dataBits: 8, stopBits: 1, parity: "none", flowControl: "none" })
        .then(function () {
          return port.setSignals({ dataTerminalReady: false, requestToSend: true });
        }).then(function () { return sleep(120); })
        .then(function () { return port.setSignals({ requestToSend: false }); })
        .catch(function (e) { log("  (reset not supported on this port: " + (e.message || e) + ")", "dim"); });
    }).then(function () {
      var reader = port.readable.getReader();
      var decoder = new TextDecoder();
      var buf = "";
      var deadline = Date.now() + 5000;
      function pump() {
        if (Date.now() > deadline) return Promise.resolve(false);
        return reader.read().then(function (res) {
          if (res.done) return false;
          if (res.value) {
            var text = decoder.decode(res.value, { stream: true });
            buf += text;
            log(text.replace(/\n+$/, ""), "in");
            if (/"event"\s*:\s*"ready"/.test(buf)) return "ready";
          }
          return pump();
        });
      }
      return pump().then(function (r) {
        try { reader.releaseLock(); } catch (e) {}
        return r;
      });
    }).then(function (result) {
      if (result === "ready") {
        log("Board replied with a ready event — the firmware is running.", "ok");
        setStatus(flashStatusEl, "ok", "Verified — firmware running");
      } else {
        log("No ready banner within 5 s. The board may already be running (no reboot) or wired to the other USB port.", "warn");
        setStatus(flashStatusEl, "idle", "No banner seen");
      }
      return port.close().catch(function () {});
    }).catch(function (err) {
      log("Verify: " + (err && err.message ? err.message : err), "err");
      setStatus(flashStatusEl, "err", "Verify failed");
      if (port && port.readable) { try { port.close(); } catch (e) {} }
    }).then(function () {
      setBusy(false);
      flushButtons();
    });
  }

  // ---------------------------------------------------------------------------
  // Teardown
  // ---------------------------------------------------------------------------
  function teardown() {
    if (loader) {
      try { loader = null; } catch (e) {}
    }
    if (transport) {
      var t = transport; transport = null;
      try { t.disconnect(); } catch (e) {}
    }
  }

  function disconnect() {
    if (busy) return;
    setStatus(connStatusEl, "busy", "Closing…");
    var t = transport;
    transport = null; loader = null;
    Promise.resolve(t ? t.disconnect() : null).catch(function () {}).then(function () {
      setStatus(connStatusEl, "idle", "Not connected");
      setStatus(flashStatusEl, "idle", "Idle");
      flashBtn.disabled = true;
      verifyBtn.disabled = false;
      log("Disconnected.", "dim");
    });
  }

  // ---------------------------------------------------------------------------
  // Wire up
  // ---------------------------------------------------------------------------
  connectBtn.addEventListener("click", connect);
  disconnectBtn.addEventListener("click", disconnect);
  flashBtn.addEventListener("click", flash);
  verifyBtn.addEventListener("click", verify);
  clearBtn.addEventListener("click", function () { logEl.innerHTML = ""; });

  if (typeof navigator !== "undefined" && "serial" in navigator) {
    navigator.serial.addEventListener("disconnect", function () {
      if (busy) return;
      log("Device unplugged.", "warn");
      teardown();
      setStatus(connStatusEl, "idle", "Not connected");
      flashBtn.disabled = true;
      setBusy(false);
      flushButtons();
    });
  }

  renderBoards();
  renderFiles();
  sizeHint.textContent = BOARDS[selected].size / (1024 * 1024) + " MB flash";
  hashNote.textContent = "each image is verified by SHA-256 before writing";

  if (!supported) {
    supportEl.classList.add("show");
    connectBtn.disabled = true;
    flashBtn.disabled = true;
    verifyBtn.disabled = true;
    log("Web Serial unavailable — open this page in Chrome or Edge on desktop.", "err");
  } else {
    verifyBtn.disabled = false;
    log("esp32-mcp browser flasher ready.", "ok");
    log("1 · pick a board   2 · Connect   3 · Flash firmware", "dim");
  }
})();
