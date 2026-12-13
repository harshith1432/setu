#pragma once

#include <Arduino.h>

// ============================================================================
// Setu / SeriCare ESP32 DevKit v1 (esp32dev, CP2102 USB-UART) Hardware Pinout
// ============================================================================
// Strapping pins AVOIDED for relays: GPIO 0, 5, 12, 15 are NOT used.
// USB UART0 (CP2102 bridge): TX0 = GPIO 1, RX0 = GPIO 3 (115200 baud).

// --- Actuator Outputs ---
constexpr uint8_t PIN_HEATER       = 25;  // Heater relay (interlocked against cooler)
constexpr uint8_t PIN_COOLER       = 26;  // Cooler relay (coupled with PIN_COOLER_MOTOR)
constexpr uint8_t PIN_COOLER_MOTOR = 19;  // Cooler pump/motor relay (always mirrors PIN_COOLER)
constexpr uint8_t PIN_FAN          = 27;  // Ventilation / exhaust fan relay
// GPIO32 is now free: the bulb's old separate ON/OFF relay was merged into
// PIN_LIGHT_PWM alone -- 0% duty IS off, no second pin needed.
constexpr uint8_t PIN_LIGHT_PWM    = 33;  // Bulb: single pin, both on/off and dimming (5 kHz PWM, 8-bit 0..255). 0% = off.

// --- Onboard Status LED ---
constexpr uint8_t PIN_STATUS_LED   = 2;   // ESP32 DevKit v1 onboard blue LED

// --- Environmental Sensors ---
constexpr uint8_t PIN_DHT22        = 4;   // DHT22 / AM2302 1-Wire temperature & humidity
constexpr uint8_t PIN_I2C_SDA      = 21;  // I2C SDA (SHT31 0x44, BH1750 0x23)
constexpr uint8_t PIN_I2C_SCL      = 22;  // I2C SCL (SHT31 0x44, BH1750 0x23)
constexpr uint8_t PIN_MQ135_ADC    = 34;  // ADC1_CH6 input-only (Wi-Fi safe) for MQ-135 AQI
constexpr uint8_t PIN_LDR_ADC      = 35;  // ADC1_CH7 input-only (Wi-Fi safe) for LDR fallback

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
constexpr uint32_t WS_TELEM_MIN_INTERVAL_MS = 30000;
constexpr uint32_t INTERLOCK_DEADTIME_MS    = 20;

// --- Cloud Endpoint & SoftAP Defaults (Public Non-Secret Values) ---
constexpr const char* DEFAULT_API_BASE_URL = "https://setu-8vh9.onrender.com";
constexpr const char* WS_ENDPOINT_PATH     = "/api/v1/iot/ws";
constexpr const char* SOFTAP_SSID          = "Setu-ESP32-Setup";

// --- Sensor Safe Fallbacks (when sensors are disconnected) ---
constexpr float FALLBACK_TEMP_C       = 26.0f;
constexpr float FALLBACK_HUMIDITY_PCT = 75.0f;
constexpr float FALLBACK_AIR_QUALITY  = 88.0f;
constexpr float FALLBACK_LIGHT_LUX    = 22.0f;

// --- Firmware & Schema Metadata ---
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "1.0.0"
#endif
constexpr const char* SCHEMA_VERSION = "1.0";
constexpr const char* NVS_NAMESPACE  = "setu_cfg";
