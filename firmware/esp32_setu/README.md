# Setu / SeriCare ESP32 Firmware (`esp32dev`)

Production firmware for the **ESP32 DevKit v1 (CP2102 USB-to-UART)** controlling the 4 Setu silkworm-shed actuators over **USB Serial (zero Wi-Fi required)** and **Direct Cloud Wi-Fi WebSocket Push (`wss://` / `ws://`, zero HTTP polling)**.

---

## 1. Hardware Pinout (`esp32dev`)

> **Strapping Pin Safety:** `GPIO 0`, `GPIO 5`, `GPIO 12`, and `GPIO 15` are deliberately **NOT** used for relays so boot/flash modes and flash voltage strapping are never affected.

### USB UART0 (Data + Power over USB Cable)

| Signal | ESP32 GPIO | Purpose |
| :--- | :--- | :--- |
| `TX0` | **GPIO 1** | CP2102 USB-to-UART transmit (`115200` baud) |
| `RX0` | **GPIO 3** | CP2102 USB-to-UART receive (`115200` baud) |
| Status LED | **GPIO 2** | Onboard blue LED status/heartbeat/interlock indicator |

### Actuators (Matched 1:1 with Mobile App Controls)

| Mobile App Actuator | ESP32 Pin(s) | Signal Type | Notes |
| :--- | :--- | :--- | :--- |
| `cooler` (`💧 Water Pump`) | **GPIO 19** (`PIN_COOLER_MOTOR`) | Digital Relay Output | Cooling: the water pump wets the cooler pads and the fan runs with it. The cooler itself takes no power, so it has no relay and **GPIO 26 is free**. The protocol keeps the name `cooler` for cooling. |
| `fan` (`🌀 Fan`) | **GPIO 27** (`PIN_FAN`) | Digital Relay Output | Exhaust / ventilation fan relay. |
| `heater` (`🔥 Heater`) | **GPIO 25** (`PIN_HEATER`) | Digital Relay Output | **Interlocked** against the water pump. |
| `light` + `light_brightness` (`💡 Bulb`, `0–100%`) | **GPIO 33** (`PIN_LIGHT_PWM`) | LEDC PWM (`5 kHz`, 8-bit `0–255`) | Single pin for both on/off and dimming — `0%` duty IS off, no separate relay pin. Dimmable LED / logic-level MOSFET dimmer driver (`0%` = `0`, `100%` = `255`). GPIO32 (formerly a dedicated ON/OFF relay) is now free for other use. |
| `light` in relay mode (`LIGHT_MODE RELAY`) | **GPIO 33** to relay `IN4` (K4) | Digital Relay Output | On/off only, honours `ACTIVE_LOW`; brightness reads `100%` when on. Default is PWM. |

### Sensors

![Sensor wiring](sensor_wiring.png)

| Sensor | Sensor pin | Connect to | Extra parts |
| :--- | :--- | :--- | :--- |
| **DHT11** (3-pin module) | `S` | **GPIO 4** (`G4`) | none |
| | middle (VCC) | `3V3` | |
| | `−` | `GND` | |
| **MQ gas sensor** (LM393 board) | `VCC` | `V5` (5 V) | |
| | `GND` | `GND` | |
| | `AO` | 10 kΩ, then **GPIO 34** (`G34`) | 20 kΩ (two 10 kΩ in series) from `G34` to `GND` |
| | `DO` | not used | |
| **LDR** | one leg | `3V3` | |
| | other leg | **GPIO 35** (`G35`) | 10 kΩ from `G35` to `GND` |

> **Warning:** `AO` can reach 5 V and an ESP32 pin allows 3.3 V at most. Never connect `AO` to `G34` without the resistors.

- For a DHT22, set `DHT_SENSOR_TYPE` to `22` in `include/config.h`.
- An SHT31 or BH1750 on I2C (`GPIO 21` SDA, `GPIO 22` SCL) is still detected and preferred when present.
- A sensor that does not answer is left out of the telemetry. The firmware never sends a made-up value.
- The MQ sensor needs 3 minutes to warm up after each power-on, and 24-48 hours of first use before its readings settle.
  Its value is an air quality index (100 % = the clean air it was calibrated in), not a CO₂ or ppm measurement.
  In fresh air, send `CAL_AIR` over serial to calibrate again.
- Lux from an LDR is approximate. `CAL_LUX <lux>` matches it to a reference meter.

### Automatic Control

The ESP32 applies the thresholds itself, so control continues when the internet is down. The app sets them.

| Reading | Action |
| :--- | :--- |
| Temperature more than 0.5 °C above target | water pump and fan ON (OFF within 0.2 °C of target) |
| Temperature more than 0.5 °C below target | heater ON (OFF within 0.2 °C of target) |
| Humidity more than 5 % above target | fan ON (OFF at target) |
| Air quality below target | fan ON (OFF 4 % above target) |
| Light below target | light ON, dimmed until the LDR reads the target |
| Light above target | light dimmed, then OFF |
| Relay light (`LIGHT_MODE RELAY`) | ON below target; OFF once the room alone is above target |

A relay waits at least 10 s between switches. If the DHT11 stops answering, heater and water pump turn OFF.
The rules are in `include/control_logic.h`, with PC tests in `test/host/test_control_logic.cpp`.

---

## 2. Relay Polarity & Hardware Safety Interlock

- **Boot & Power-Cut Safety:** On power-on or reboot, all actuator GPIOs (`25, 19, 27, 33`) initialize **safely OFF** and remain OFF until the cloud pushes `SYNC_STATE` / `ASSIGNED` (or a local Serial command is issued).
- **Default Polarity (`Active-HIGH`):** `relayActiveLow = false` (`HIGH` = Relay ON, `LOW` = Relay OFF).
- **Optocoupler Modules (`Active-LOW`):** Many 4-channel optocoupler boards trigger on `LOW`. Toggle at runtime via USB Serial (persisted in ESP32 NVS `Preferences`):
  - `ACTIVE_LOW 1` -> `LOW = ON`, `HIGH = OFF`
  - `ACTIVE_LOW 0` -> `HIGH = ON`, `LOW = OFF`
- **Hard Safety Interlock:**
  - `heater` (`GPIO 25`) and the water pump (`cooler`, `GPIO 19`) can **never** be active simultaneously.
  - Turning `heater` ON forcibly turns the water pump OFF first (with a `20 ms` break-before-make dead-time).
  - Turning the water pump (`cooler`) ON forcibly turns `heater` OFF first.
  - If any JSON payload requests both `heater: true` and `cooler: true` at the same time, the firmware forces **both OFF** and logs a safety interlock alert.

---

## 3. Building & Flashing (Windows / PlatformIO)

### Prerequisites
1. **PlatformIO CLI** (`pio`), e.g. `python -m pip install -U platformio`.
2. **Silicon Labs CP210x Windows Driver** (if your DevKit v1 shows `CP2102 USB to UART Bridge Controller` with a warning icon in Device Manager):
   - Download the **CP210x Universal Windows Driver** from [Silicon Labs](https://www.silabs.com/developers/usb-to-uart-bridge-vcp-drivers).
   - Extract the archive, right-click `silabser.inf`, select **Install**, and replug the USB cable.

### One-Click Install

Double-click **`Flash-New-Device.bat`**. It installs PlatformIO if it is missing, builds the firmware, waits until the
ESP32 is plugged in, **erases everything on it** and installs the new firmware. The build runs before the erase, so a
failed build changes nothing. Afterwards, enter the Wi-Fi again through the `Setu-ESP32-Setup` hotspot. The device ID
comes from the chip, so the farmer and shed assignment stays.

### Build & Flash Commands

From `firmware/esp32_setu/`:

```powershell
# Auto-detect CP2102/CH340/CH9102 COM port, build, and flash
.\flash.ps1

# Build, flash, and open 115200 baud serial monitor
.\flash.ps1 -Monitor

# Specify a COM port manually
.\flash.ps1 -Port COM10 -Monitor

# Compile only (no hardware required)
.\flash.ps1 -BuildOnly
```

Or directly with PlatformIO:

```powershell
pio run
pio run -t upload
pio device monitor -b 115200
```

---

## 4. Channel 1: USB Serial (`115200` baud — Works Immediately Without Wi-Fi)

### JSON Line Protocol (for `scripts/esp32_usb_bridge.py` / automated tools)
Send newline-terminated JSON objects:
```json
{"cmd":"SET_STATE","cooler":true,"fan":false,"heater":false,"light":true,"light_brightness":35}
{"cmd":"SET_ACTUATOR","actuator":"heater","state":true,"value":100}
{"cmd":"GET_STATE"}
```

The ESP32 responds with single-line JSON acknowledgements and periodic Serial telemetry (every `3 s`):
```json
{"type":"ack","ok":true,"cmd":"SET_STATE","interlock_triggered":false,"relay_active_low":false,"actuators":{"cooler":true,"cooler_motor":true,"fan":false,"heater":false,"light":true,"light_brightness":35}}
```

### Human Serial Monitor Commands
Open a Serial Monitor at `115200` baud (Newline / LF or CRLF):
- `PUMP ON` / `PUMP OFF` (also `COOLER ON` / `COOLER OFF`)
- `FAN ON` / `FAN OFF`
- `HEATER ON` / `HEATER OFF`
- `LIGHT ON` / `LIGHT OFF`
- `LIGHT 50` (0–100% PWM dimmer)
- `ALL OFF`
- `TEST` (safe sequential test of every relay + PWM channel)
- `STATUS` (shows hardware `device_id`, MAC, assignment state, Wi-Fi/WS status, pins, sensors)
- `AUTO ON` / `AUTO OFF`
- `SET_TEMP <°C>`, `SET_HUM <%>`, `SET_AIR <%>`, `SET_LUX <lux>` (thresholds)
- `CAL_AIR` (in fresh air), `CAL_LUX <lux>` (sensor calibration)
- `ACTIVE_LOW 1` / `ACTIVE_LOW 0`
- `LIGHT_MODE RELAY` / `LIGHT_MODE PWM` (saved, then reboots: relay on/off on K4, or LED dimming)
- `SET_WIFI <ssid> <password>`
- `SET_API <base_url>` (defaults to `https://setu-8vh9.onrender.com`; supports LAN `http://192.168.x.x:8000` -> `ws://`)
- `SET_KEY <device_key>` (optional `X-Device-Key` override)
- `SET_SHED <shed_id>` (optional offline USB Serial shed tag)
- `SET_DEVICE_ID <id|AUTO>` (defaults to eFuse MAC `ESP32-XXXXXXXXXXXX`)
- `START_AP` / `STOP_AP` (toggle SoftAP Wi-Fi setup portal manually)
- `CLEAR_WIFI` (erase saved Wi-Fi and open SoftAP portal)
- `HELP`

---

## 5. Channel 2: Direct Wi-Fi Cloud WebSocket Push (Zero Polling)

### Step A — Provision Wi-Fi (Choose Any 1 Method)
1. **Phone SoftAP Portal (No USB Cable Needed, Opens Automatically):**
   - When Wi-Fi is unconfigured (or stays disconnected for `30 s`), the ESP32 starts a setup Wi-Fi network named **`Setu-ESP32-Setup`**.
   - Connect from your phone — a built-in **captive-portal DNS server** (wildcard `DNSServer` on port `53`, resolving every hostname to `192.168.4.1`) makes the phone's own "no internet, sign in?" check hit the ESP32, so Android/iOS/Windows automatically pop the setup page open, the same way airport/cafe Wi-Fi works. No manual browser/IP entry needed.
   - If your phone doesn't auto-prompt, open **`http://192.168.4.1`** manually as a fallback.
   - Enter your **Wi-Fi SSID**, **Wi-Fi Password**, and optional **Backend URL** (defaults to `https://setu-8vh9.onrender.com`), then tap **Save & Connect**.
2. **USB Serial CLI:** Run `SET_WIFI <ssid> <password>` (and optionally `SET_API <url>`, `SET_KEY <key>`).
3. **Compile-Time Local Override:** Copy `include/secrets.h.example` to gitignored `include/secrets.h` before flashing.

### Step B — Auto-Registration & Admin Dashboard Assignment
1. Each ESP32 derives a globally unique hardware **`device_id`** from its factory eFuse MAC (`ESP.getEfuseMac()`, formatted as `ESP32-246F28AABBCC`) and `mac_address` (`24:6F:28:AA:BB:CC`).
2. As soon as Wi-Fi connects, the ESP32 opens a persistent WebSocket connection (`wss://` on port `443` or `ws://` on LAN) to **`/api/v1/iot/ws`** with `X-Device-Key` and RFC6455 TCP keepalive (`35 s` ping / `10 s` pong timeout / `3` retries — **zero HTTP or JSON polling loops**).
3. On connect (`WStype_CONNECTED`), the ESP32 sends **one `ONLINE`** packet:
   ```json
   {"type":"ONLINE","device_id":"ESP32-246F28AABBCC","mac_address":"24:6F:28:AA:BB:CC","firmware_version":"1.1.0","edge_control":true,"ip_address":"192.168.1.42","device_key":"..."}
   ```
4. **Unassigned State (`REGISTERED`):** If the device is not yet assigned to a farmer, the cloud replies `{"type":"REGISTERED","assigned":false}`. The ESP32 forces all relays OFF and waits silently until an Admin assigns that Device ID to a specific **`farmer_id`** and **`shed_id`** in the **Setu Admin Dashboard**.
5. **Assigned & Power-Cut Recovery (`SYNC_STATE` / `ASSIGNED`):** When assigned (or after any power-cut reboot reconnect), the cloud immediately pushes `SYNC_STATE` / `ASSIGNED` with `{assigned: true, farmer_id, shed_id, actuators}`. The ESP32 applies the authoritative state with hardware interlock protection and sends a single `ACK`.
6. **Strict Farmer Ownership Enforcement:** For every cloud `SET_STATE` or `SET_ACTUATOR` frame, the ESP32 verifies `assigned == true` and `frame.farmer_id == assigned_farmer_id`. Mismatched or unassigned commands are rejected with `{"type":"ACK","status":"REJECTED","error_message":"unassigned_or_farmer_mismatch"}`.
7. **Sensor Telemetry:** When assigned, the ESP32 sends a `TELEMETRY` frame when readings change (at most every `10 s`, or `3 s` after a relay switches) and at least once per minute. It carries the readings, relay states, thresholds and `metrics` (sensor health, heat index, dew point, VPD, absolute humidity, gas sensor mV, light level, Wi-Fi signal, uptime).

> **Security Note:** Never commit `include/secrets.h` or place real Wi-Fi passwords or private keys in tracked files. Runtime provisioning via SoftAP or USB Serial stores credentials strictly in ESP32 NVS flash.

## 4-channel 12 V relay module (JQC3F-12VDC, PC817 inputs)

The module is active-LOW: type `ACTIVE_LOW 1` once. Remove the `VCC`-`JD-VCC` jumper so the ESP32 stays isolated from 12 V.

| Module pin | Connect to |
|---|---|
| `VCC` (input row) | ESP32 **3V3** |
| `IN1` | **GPIO 19**, water pump (K1) |
| `IN2` | **GPIO 27**, ventilation fan (K2) |
| `IN3` | **GPIO 25**, heater (K3) |
| `IN4` | **GPIO 33**, light (K4), after `LIGHT_MODE RELAY` |
| `GND` (input row) | 12 V adapter **-** (not ESP32 GND) |
| `JD-VCC` | 12 V adapter **+** |

Wire each load through the relay's **COM** (middle screw) and **NO**. A 5 mm LED on K4 needs a 1 kΩ resistor in series on 12 V.
