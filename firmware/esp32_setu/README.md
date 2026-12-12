# Setu / SeriCare ESP32 Firmware (`esp32dev`)

Production firmware for the **ESP32 DevKit v1 (CP2102 USB-to-UART)** controlling the 4 Setu silkworm-shed actuators over **USB Serial (zero Wi-Fi required)** and/or **Wi-Fi HTTP REST**.

---

## 1. Hardware Pinout (`esp32dev`)

> **Strapping Pin Safety:** `GPIO 0`, `GPIO 5`, `GPIO 12`, and `GPIO 15` are deliberately **NOT** used for relays so boot/flash modes and flash voltage strapping are never affected.

### USB UART0 (Data + Power over USB Cable)

| Signal | ESP32 GPIO | Purpose |
| :--- | :--- | :--- |
| `TX0` | **GPIO 1** | CP2102 USB-to-UART transmit (`115200` baud) |
| `RX0` | **GPIO 3** | CP2102 USB-to-UART receive (`115200` baud) |
| Status LED | **GPIO 2** | Onboard blue LED heartbeat / command / interlock indicator |

### Actuators (Matched 1:1 with Mobile App Controls)

| Mobile App Actuator | ESP32 Pin(s) | Signal Type | Notes |
| :--- | :--- | :--- | :--- |
| `cooler` (`❄️ Cooler`) | **GPIO 26** (`PIN_COOLER`) + **GPIO 19** (`PIN_COOLER_MOTOR`) | Digital Relay Output | **Coupled:** Turning `cooler` ON or OFF drives **both** GPIO 26 (cooler) and GPIO 19 (cooler pump/motor) simultaneously. |
| `fan` (`🌀 Fan`) | **GPIO 27** (`PIN_FAN`) | Digital Relay Output | Exhaust / ventilation fan relay. |
| `heater` (`🔥 Heater`) | **GPIO 25** (`PIN_HEATER`) | Digital Relay Output | **Interlocked** against `cooler` + `cooler_motor`. |
| `light` (`💡 Bulb`) | **GPIO 32** (`PIN_LIGHT_RELAY`) | Digital Relay Output | Clean ON/OFF relay control (prevents mechanical relay chatter). |
| `light_brightness` (`0–100%`) | **GPIO 33** (`PIN_LIGHT_PWM`) | LEDC PWM (`5 kHz`, 8-bit `0–255`) | Dimmable LED / logic-level MOSFET dimmer driver (`0%` = `0`, `100%` = `255`). |

### Sensors (Optional — Safe Fallback When Unwired)

| Sensor | ESP32 Pin(s) | Protocol / Bus | Fallback When Disconnected |
| :--- | :--- | :--- | :--- |
| **DHT22** (Temp & Humidity) | **GPIO 4** (`PIN_DHT22`) | 1-Wire (10 kΩ pull-up recommended) | `26.0 °C`, `75.0 % RH` |
| **SHT31** (Temp & Humidity, preferred) | **GPIO 21** (`SDA`), **GPIO 22** (`SCL`) | I2C (`0x44` / `0x45`) | Falls back to DHT22, else `26.0 °C`, `75.0 % RH` |
| **BH1750** (Light Intensity) | **GPIO 21** (`SDA`), **GPIO 22** (`SCL`) | I2C (`0x23` / `0x5C`) | Falls back to LDR, else `22.0 Lux` |
| **MQ-135** (Air Quality / CO₂ proxy) | **GPIO 34** (`PIN_MQ135_ADC`) | ADC1 (Wi-Fi safe, 3.3 V max via divider) | `88.0 %` |
| **LDR** (Light Divider Fallback) | **GPIO 35** (`PIN_LDR_ADC`) | ADC1 (Wi-Fi safe, 3.3 V max) | `22.0 Lux` |

When no digital sensors (`SHT31`, `DHT22`, `BH1750`) are detected, telemetry explicitly reports `"sensors_connected": false` and `"quality_status": "SIMULATED"`.

---

## 2. Relay Polarity & Hardware Safety Interlock

- **Default Polarity (`Active-HIGH`):** `relayActiveLow = false` (`HIGH` = Relay ON, `LOW` = Relay OFF).
- **Optocoupler Modules (`Active-LOW`):** Many 4-channel optocoupler boards trigger on `LOW`. Toggle at runtime via USB Serial (persisted in ESP32 NVS `Preferences`):
  - `ACTIVE_LOW 1` -> `LOW = ON`, `HIGH = OFF`
  - `ACTIVE_LOW 0` -> `HIGH = ON`, `LOW = OFF`
- **Hard Safety Interlock:**
  - `heater` (`GPIO 25`) and `cooler` (`GPIO 26` + `GPIO 19`) can **never** be active simultaneously.
  - Turning `heater` ON forcibly turns `cooler` and `cooler_motor` OFF first (with a `20 ms` break-before-make dead-time).
  - Turning `cooler` ON forcibly turns `heater` OFF first.
  - If any JSON payload (`SET_STATE` or HTTP poll) requests both `heater: true` and `cooler: true` at the same time, the firmware forces **both OFF** and logs a safety interlock alert.

---

## 3. Building & Flashing (Windows / PlatformIO)

### Prerequisites
1. **PlatformIO CLI** (`pio`), e.g. `python -m pip install -U platformio`.
2. **Silicon Labs CP210x Windows Driver** (if your DevKit v1 shows `CP2102 USB to UART Bridge Controller` with a warning icon in Device Manager):
   - Download the **CP210x Universal Windows Driver** from [Silicon Labs](https://www.silabs.com/developers/usb-to-uart-bridge-vcp-drivers).
   - Extract the archive, right-click `silabser.inf`, select **Install**, and replug the USB cable.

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

## 4. Dual Communication Channels

### Channel 1: USB Serial (`115200` baud — Works Immediately Without Wi-Fi)

#### JSON Line Protocol (for `scripts/esp32_usb_bridge.py` / automated tools)
Send newline-terminated JSON objects:
```json
{"cmd":"SET_STATE","cooler":true,"fan":false,"heater":false,"light":true,"light_brightness":35}
{"cmd":"SET_ACTUATOR","actuator":"heater","state":true,"value":100}
{"cmd":"GET_STATE"}
```

The ESP32 responds with single-line JSON acknowledgements and periodic telemetry (every `3 s`):
```json
{"type":"ack","ok":true,"cmd":"SET_STATE","interlock_triggered":false,"relay_active_low":false,"actuators":{"cooler":true,"cooler_motor":true,"fan":false,"heater":false,"light":true,"light_brightness":35}}
{"type":"telemetry","shed_id":"shed_01","device_id":"esp32_shed_01","seq":1,"sensors_connected":false,"temperature":26.0,"humidity":75.0,"air_quality":88.0,"light_lux":22.0,"wifi_connected":false,"relay_active_low":false,"actuators":{"cooler":false,"cooler_motor":false,"fan":false,"heater":false,"light":false,"light_brightness":0},"uptime_ms":3012}
```

#### Human Serial Monitor Commands
Open a Serial Monitor at `115200` baud (Newline / LF or CRLF):
- `COOLER ON` / `COOLER OFF`
- `FAN ON` / `FAN OFF`
- `HEATER ON` / `HEATER OFF`
- `LIGHT ON` / `LIGHT OFF`
- `LIGHT 50` (0–100% PWM dimmer)
- `ALL OFF`
- `TEST` (safe sequential test of every relay + PWM channel)
- `STATUS`
- `ACTIVE_LOW 1` / `ACTIVE_LOW 0`
- `SET_WIFI <ssid> <password>`
- `SET_API <base_url>` (e.g., `https://setu-8vh9.onrender.com` or `http://192.168.1.50:8000`)
- `SET_SHED <shed_id>` (default `shed_01`)
- `SET_KEY <device_key>`
- `CLEAR_WIFI`
- `HELP`

### Channel 2: Direct Wi-Fi + HTTP REST Polling
Once `SET_WIFI`, `SET_API`, `SET_SHED`, and `SET_KEY` are saved to NVS (or placed locally in gitignored `include/secrets.h` copied from `include/secrets.h.example`):
- **Polls** `GET <api_base>/api/v1/control/<shed_id>/device-state` every `1.5 s` with `X-Device-Key: <device_key>` and updates relays immediately.
- **Posts** `POST <api_base>/api/v1/telemetry/record` every `5 s` with `X-Device-Key: <device_key>`.

> **Security Note:** Never commit `include/secrets.h` or place real Wi-Fi passwords or device keys in `src/main.cpp` or `platformio.ini`. Runtime provisioning via Serial stores credentials strictly in ESP32 NVS flash.
