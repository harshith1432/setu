#pragma once

#include <Arduino.h>

// ============================================================================
// Setu / SeriCare ESP32 DevKit v1 (esp32dev, CP2102 USB-UART) Hardware Pinout
// ============================================================================
// Strapping pins AVOIDED for relays: GPIO 0, 5, 12, 15 are NOT used.
// USB UART0 (CP2102 bridge): TX0 = GPIO 1, RX0 = GPIO 3 (115200 baud).

// --- Actuator Outputs ---
constexpr uint8_t PIN_HEATER       = 25;  // Heater relay (interlocked against cooling)
// Cooling = water pump wetting the cooler pads + ventilation fan. The cooler itself takes no
// power, so it has no relay and GPIO 26 is free. "cooler" in the protocol means cooling.
constexpr uint8_t PIN_COOLER_MOTOR = 19;  // Water pump relay (ON while cooling)
constexpr uint8_t PIN_FAN          = 27;  // Ventilation / exhaust fan relay
// GPIO32 is now free: the bulb's old separate ON/OFF relay was merged into
// PIN_LIGHT_PWM alone -- 0% duty IS off, no second pin needed.
constexpr uint8_t PIN_LIGHT_PWM    = 33;  // Bulb: single pin, both on/off and dimming (5 kHz PWM, 8-bit 0..255). 0% = off.

// --- Onboard Status LED ---
constexpr uint8_t PIN_STATUS_LED   = 2;   // ESP32 DevKit v1 onboard blue LED

// --- Environmental Sensors ---
constexpr uint8_t PIN_DHT          = 4;   // DHT11 data pin: temperature & humidity
constexpr uint8_t DHT_SENSOR_TYPE  = 11;  // 11 = DHT11 (blue module). Change to 22 for a DHT22 / AM2302.
constexpr uint8_t PIN_I2C_SDA      = 21;  // Optional I2C SDA (SHT31 0x44, BH1750 0x23)
constexpr uint8_t PIN_I2C_SCL      = 22;  // Optional I2C SCL (SHT31 0x44, BH1750 0x23)
constexpr uint8_t PIN_MQ_ADC       = 34;  // ADC1_CH6 input-only (Wi-Fi safe): MQ gas sensor AO through a 10k/20k divider
constexpr uint8_t PIN_LDR_ADC      = 35;  // ADC1_CH7 input-only (Wi-Fi safe): LDR to 3V3 with a 10k pulldown

// --- MQ Gas Sensor Circuit ---
// The module runs from 5 V and its AO pin can reach 5 V, but an ESP32 pin may
// never see more than 3.3 V. AO -> 10k -> GPIO34 -> 20k -> GND scales it by 2/3.
constexpr float    MQ_SUPPLY_MV          = 5000.0f;
constexpr float    MQ_DIVIDER_RATIO      = 1.5f;     // AO voltage = GPIO34 voltage * 1.5
constexpr uint32_t MQ_WARMUP_MS          = 180000;   // Heater needs ~3 min after power-up before readings mean anything
constexpr uint32_t MQ_LOW_RANGE_MV       = 800;      // Below this, re-read on the ADC's more sensitive 0 dB range
constexpr uint32_t MQ_BASELINE_SAVE_MS   = 3600000;  // Save a drifted clean-air baseline at most once an hour

// --- LDR Circuit ---
constexpr float LDR_SUPPLY_MV    = 3300.0f;
constexpr float LDR_PULLDOWN_OHM = 10000.0f;
constexpr float LDR_R10_OHM      = 15000.0f;  // Typical GL55xx resistance at 10 lux
constexpr float LDR_GAMMA        = 0.7f;
constexpr float MAX_LUX          = 500.0f;

// --- DHT Failure Handling ---
constexpr uint8_t DHT_MAX_FAILED_POLLS = 6;  // ~15 s without a good read -> heater and water pump are switched OFF

// --- LEDC PWM Configuration ---
constexpr uint8_t  LIGHT_PWM_CHANNEL    = 0;
constexpr uint32_t LIGHT_PWM_FREQ_HZ    = 5000;
constexpr uint8_t  LIGHT_PWM_RES_BITS   = 8;
constexpr int      DEFAULT_LIGHT_PWM    = 35;  // Matches Setu app default bulb brightness (%)

// --- Serial, Timing & Cloud WebSocket Constants ---
constexpr uint32_t SERIAL_BAUD_RATE         = 115200;
constexpr size_t   SERIAL_LINE_MAX_LEN      = 512;
constexpr uint32_t SENSOR_POLL_INTERVAL_MS  = 2500;
constexpr uint32_t SERIAL_TELEM_INTERVAL_MS = 3000;
constexpr uint32_t WIFI_RETRY_INTERVAL_MS   = 15000;
constexpr uint32_t SOFTAP_FALLBACK_DELAY_MS = 30000;
constexpr uint32_t WS_HEARTBEAT_PING_MS     = 35000;
constexpr uint32_t WS_HEARTBEAT_TIMEOUT_MS  = 10000;
constexpr uint8_t  WS_HEARTBEAT_FAIL_COUNT  = 3;
constexpr uint32_t WS_RECONNECT_INTERVAL_MS = 5000;
constexpr uint32_t WS_TELEM_MIN_INTERVAL_MS = 10000;  // At most one changed reading per 10 s
constexpr uint32_t WS_TELEM_RELAY_INTERVAL_MS = 3000; // Sooner when automatic control switched something
constexpr uint32_t WS_TELEM_HEARTBEAT_MS    = 60000;  // Always report at least once a minute
constexpr uint32_t INTERLOCK_DEADTIME_MS    = 20;

// --- Cloud Endpoint & SoftAP Defaults (Public Non-Secret Values) ---
constexpr const char* DEFAULT_API_BASE_URL = "https://setu-8vh9.onrender.com";
constexpr const char* WS_ENDPOINT_PATH     = "/api/v1/iot/ws";
constexpr const char* SOFTAP_SSID          = "Setu-ESP32-Setup";

// --- Automatic Control Defaults (used until the app sends thresholds) ---
constexpr float DEFAULT_TEMP_TARGET_C   = 26.0f;
constexpr float DEFAULT_HUMIDITY_TARGET = 75.0f;
constexpr float DEFAULT_AIR_TARGET      = 80.0f;
constexpr float DEFAULT_LUX_TARGET      = 20.0f;

// --- Firmware & Schema Metadata ---
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "1.1.0"
#endif
constexpr const char* SCHEMA_VERSION = "1.0";
constexpr const char* NVS_NAMESPACE  = "setu_cfg";
