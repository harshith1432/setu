#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <WiFiClient.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <ArduinoJson.h>
#include <DHT.h>
#include <Adafruit_SHT31.h>
#include <BH1750.h>
#include <math.h>

#include "config.h"

#if defined(__has_include)
#  if __has_include("secrets.h")
#    include "secrets.h"
#  endif
#endif

#ifndef SETU_WIFI_SSID
#  define SETU_WIFI_SSID ""
#endif
#ifndef SETU_WIFI_PASSWORD
#  define SETU_WIFI_PASSWORD ""
#endif
#ifndef SETU_API_BASE_URL
#  define SETU_API_BASE_URL ""
#endif
#ifndef SETU_SHED_ID
#  define SETU_SHED_ID "shed_01"
#endif
#ifndef SETU_DEVICE_KEY
#  define SETU_DEVICE_KEY ""
#endif

// ============================================================================
// Data Models & Global State
// ============================================================================

struct ActuatorState {
    bool cooler = false;
    bool fan = false;
    bool heater = false;
    bool light = false;
    int lightBrightness = 0;  // 0..100% PWM
};

struct SensorReading {
    bool sht31Ok = false;
    bool dhtOk = false;
    bool bh1750Ok = false;
    bool mq135Ok = false;
    bool ldrOk = false;
    bool sensorsConnected = false;
    float temperature = FALLBACK_TEMP_C;
    float humidity = FALLBACK_HUMIDITY_PCT;
    float airQuality = FALLBACK_AIR_QUALITY;
    float lightLux = FALLBACK_LIGHT_LUX;
};

struct DeviceConfig {
    String wifiSsid;
    String wifiPass;
    String apiBase;
    String shedId;
    String deviceKey;
    bool relayActiveLow = false;
};

static Preferences g_prefs;
static DeviceConfig g_cfg;
static ActuatorState g_actuators;
static SensorReading g_sensors;

static DHT g_dht(PIN_DHT22, DHT22);
static Adafruit_SHT31 g_sht31 = Adafruit_SHT31();
static BH1750 g_bh1750(0x23);

static bool g_sht31Init = false;
static uint8_t g_sht31Addr = 0x44;
static bool g_bh1750Init = false;
static uint8_t g_bh1750Addr = 0x23;

static char g_serialBuf[SERIAL_LINE_MAX_LEN];
static size_t g_serialLen = 0;

static uint32_t g_seqNum = 0;
static uint32_t g_lastSensorMs = 0;
static uint32_t g_lastSerialTelemMs = 0;
static uint32_t g_lastHttpPollMs = 0;
static uint32_t g_lastHttpPostMs = 0;
static uint32_t g_lastWifiAttemptMs = 0;
static uint32_t g_ledFlashUntilMs = 0;
static uint32_t g_lastInterlockMs = 0;
static bool g_ledState = false;
static bool g_wifiConnectedPrev = false;
static int g_lastPollErrorCode = 0;
static int g_lastPostErrorCode = 0;

// Non-blocking relay self-test state machine
static uint8_t g_testStep = 0;
static uint32_t g_testStepStartMs = 0;
static constexpr uint32_t TEST_STEP_DURATION_MS = 650;

// ============================================================================
// Utility & Hardware Helpers
// ============================================================================

inline uint8_t relayLevel(bool on) {
    return g_cfg.relayActiveLow ? (on ? LOW : HIGH) : (on ? HIGH : LOW);
}

void writeLightPwmDuty(uint8_t duty) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
    ledcWrite(PIN_LIGHT_PWM, duty);
#else
    ledcWrite(LIGHT_PWM_CHANNEL, duty);
#endif
}

void triggerLedPulse(uint32_t durationMs = 120) {
    g_ledFlashUntilMs = millis() + durationMs;
    digitalWrite(PIN_STATUS_LED, HIGH);
}

String normalizeApiBase(String url) {
    url.trim();
    while (url.endsWith("/")) {
        url.remove(url.length() - 1);
    }
    if (url.endsWith("/api/v1")) {
        url.remove(url.length() - 7);
    }
    return url;
}

String buildDeviceId() {
    return String("esp32_") + g_cfg.shedId;
}

bool isPlaceholderValue(const String& v) {
    return v.length() == 0 ||
           v == "YOUR_WIFI_SSID" ||
           v == "YOUR_WIFI_PASSWORD" ||
           v == "REPLACE_WITH_WIFI_SSID";
}

// ============================================================================
// Relay Initialization & Safe Interlocked Actuator Control
// ============================================================================

void writePhysicalOutputs(const ActuatorState& st) {
    const uint8_t coolerLvl = relayLevel(st.cooler);
    digitalWrite(PIN_HEATER, relayLevel(st.heater));
    digitalWrite(PIN_COOLER, coolerLvl);
    digitalWrite(PIN_COOLER_MOTOR, coolerLvl);
    digitalWrite(PIN_FAN, relayLevel(st.fan));
    digitalWrite(PIN_LIGHT_RELAY, relayLevel(st.light));

    const uint8_t duty = st.light
        ? static_cast<uint8_t>((constrain(st.lightBrightness, 0, 100) * 255 + 50) / 100)
        : 0;
    writeLightPwmDuty(duty);
}

void initHardwarePins() {
    const uint8_t offLvl = relayLevel(false);
    const uint8_t relayPins[] = {
        PIN_HEATER,
        PIN_COOLER,
        PIN_COOLER_MOTOR,
        PIN_FAN,
        PIN_LIGHT_RELAY
    };
    for (uint8_t pin : relayPins) {
        digitalWrite(pin, offLvl);
        pinMode(pin, OUTPUT);
        digitalWrite(pin, offLvl);
    }

#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
    ledcAttach(PIN_LIGHT_PWM, LIGHT_PWM_FREQ_HZ, LIGHT_PWM_RES_BITS);
#else
    ledcSetup(LIGHT_PWM_CHANNEL, LIGHT_PWM_FREQ_HZ, LIGHT_PWM_RES_BITS);
    ledcAttachPin(PIN_LIGHT_PWM, LIGHT_PWM_CHANNEL);
#endif
    writeLightPwmDuty(0);

    pinMode(PIN_STATUS_LED, OUTPUT);
    digitalWrite(PIN_STATUS_LED, LOW);

    pinMode(PIN_MQ135_ADC, INPUT);
    pinMode(PIN_LDR_ADC, INPUT);
    analogReadResolution(12);
}

bool applyActuatorState(ActuatorState next, const char* sourceTag, bool* outInterlockTriggered = nullptr) {
    bool interlockTriggered = false;

    next.lightBrightness = constrain(next.lightBrightness, 0, 100);
    if (next.light && next.lightBrightness == 0) {
        next.lightBrightness = DEFAULT_LIGHT_PWM;
    } else if (!next.light) {
        next.lightBrightness = 0;
    }

    // Hard firmware safety interlock: Heater and Cooler(+Motor) can NEVER run together.
    if (next.heater && next.cooler) {
        next.heater = false;
        next.cooler = false;
        interlockTriggered = true;
        g_lastInterlockMs = millis();
        Serial.printf("# [SAFETY:%s] Interlock violation prevented: heater & cooler both requested ON -> forced BOTH OFF\n", sourceTag);
    }

    // Break-before-make dead-time when reversing between heating and cooling.
    if ((g_actuators.heater && next.cooler) || (g_actuators.cooler && next.heater)) {
        const uint8_t offLvl = relayLevel(false);
        digitalWrite(PIN_HEATER, offLvl);
        digitalWrite(PIN_COOLER, offLvl);
        digitalWrite(PIN_COOLER_MOTOR, offLvl);
        delay(INTERLOCK_DEADTIME_MS);
    }

    const bool changed = (next.cooler != g_actuators.cooler) ||
                         (next.fan != g_actuators.fan) ||
                         (next.heater != g_actuators.heater) ||
                         (next.light != g_actuators.light) ||
                         (next.lightBrightness != g_actuators.lightBrightness);

    g_actuators = next;
    writePhysicalOutputs(g_actuators);
    triggerLedPulse(90);

    if (outInterlockTriggered != nullptr) {
        *outInterlockTriggered = interlockTriggered;
    }
    return changed;
}

bool setSingleActuator(
    const String& rawName,
    bool state,
    int value,
    bool hasValue,
    const char* sourceTag,
    bool* outInterlockTriggered = nullptr
) {
    String name = rawName;
    name.trim();
    name.toLowerCase();

    ActuatorState next = g_actuators;
    bool interlock = false;

    if (name == "cooler") {
        next.cooler = state;
        if (state && next.heater) {
            next.heater = false;
            interlock = true;
            g_lastInterlockMs = millis();
            Serial.printf("# [SAFETY:%s] Interlock: turning Cooler ON forcibly turned Heater OFF\n", sourceTag);
        }
    } else if (name == "heater") {
        next.heater = state;
        if (state && next.cooler) {
            next.cooler = false;
            interlock = true;
            g_lastInterlockMs = millis();
            Serial.printf("# [SAFETY:%s] Interlock: turning Heater ON forcibly turned Cooler + Motor OFF\n", sourceTag);
        }
    } else if (name == "fan") {
        next.fan = state;
    } else if (name == "light" || name == "bulb") {
        next.light = state;
        if (!state) {
            next.lightBrightness = 0;
        } else if (hasValue) {
            int clamped = constrain(value, 0, 100);
            next.lightBrightness = (clamped > 0) ? clamped : DEFAULT_LIGHT_PWM;
        } else if (next.lightBrightness == 0) {
            next.lightBrightness = DEFAULT_LIGHT_PWM;
        }
    } else if (name == "light_brightness" || name == "light_pwm") {
        int clamped = constrain(value, 0, 100);
        next.lightBrightness = clamped;
        next.light = (clamped > 0);
    } else {
        return false;
    }

    bool nestedInterlock = false;
    applyActuatorState(next, sourceTag, &nestedInterlock);
    if (outInterlockTriggered != nullptr) {
        *outInterlockTriggered = interlock || nestedInterlock;
    }
    return true;
}

// ============================================================================
// NVS Preferences Persistence
// ============================================================================

void loadConfigFromNvs() {
    g_prefs.begin(NVS_NAMESPACE, true);
    String nvsSsid = g_prefs.getString("wifi_ssid", "");
    String nvsPass = g_prefs.getString("wifi_pass", "");
    String nvsApi  = g_prefs.getString("api_base", "");
    String nvsShed = g_prefs.getString("shed_id", "");
    String nvsKey  = g_prefs.getString("device_key", "");
    g_cfg.relayActiveLow = g_prefs.getBool("active_low", false);
    g_prefs.end();

    g_cfg.wifiSsid  = !isPlaceholderValue(nvsSsid) ? nvsSsid : String(SETU_WIFI_SSID);
    g_cfg.wifiPass  = (nvsPass.length() > 0 || !isPlaceholderValue(nvsSsid)) ? nvsPass : String(SETU_WIFI_PASSWORD);
    g_cfg.apiBase   = normalizeApiBase(nvsApi.length() > 0 ? nvsApi : String(SETU_API_BASE_URL));
    g_cfg.shedId    = nvsShed.length() > 0 ? nvsShed : String(SETU_SHED_ID);
    g_cfg.deviceKey = nvsKey.length() > 0 ? nvsKey : String(SETU_DEVICE_KEY);

    if (g_cfg.shedId.length() == 0) {
        g_cfg.shedId = "shed_01";
    }
}

void saveStringPref(const char* key, const String& value) {
    g_prefs.begin(NVS_NAMESPACE, false);
    g_prefs.putString(key, value);
    g_prefs.end();
}

void saveBoolPref(const char* key, bool value) {
    g_prefs.begin(NVS_NAMESPACE, false);
    g_prefs.putBool(key, value);
    g_prefs.end();
}

// ============================================================================
// Sensor Drivers & Safe Probe
// ============================================================================

bool i2cDevicePresent(uint8_t addr) {
    Wire.beginTransmission(addr);
    return Wire.endTransmission() == 0;
}

uint16_t readAdcAveraged(uint8_t pin, uint8_t samples = 8) {
    uint32_t sum = 0;
    for (uint8_t i = 0; i < samples; ++i) {
        sum += analogRead(pin);
        delayMicroseconds(150);
    }
    return static_cast<uint16_t>(sum / samples);
}

void initSensors() {
    Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL);
    Wire.setTimeOut(50);
    g_dht.begin();

    if (i2cDevicePresent(0x44)) {
        g_sht31Addr = 0x44;
        g_sht31Init = g_sht31.begin(0x44);
    } else if (i2cDevicePresent(0x45)) {
        g_sht31Addr = 0x45;
        g_sht31Init = g_sht31.begin(0x45);
    }

    if (i2cDevicePresent(0x23)) {
        g_bh1750Addr = 0x23;
        g_bh1750Init = g_bh1750.begin(BH1750::CONTINUOUS_HIGH_RES_MODE, 0x23, &Wire);
    } else if (i2cDevicePresent(0x5C)) {
        g_bh1750Addr = 0x5C;
        g_bh1750Init = g_bh1750.begin(BH1750::CONTINUOUS_HIGH_RES_MODE, 0x5C, &Wire);
    }
}

void pollSensors() {
    SensorReading next;

    // 1. SHT31 (I2C)
    if (i2cDevicePresent(g_sht31Addr)) {
        if (!g_sht31Init) {
            g_sht31Init = g_sht31.begin(g_sht31Addr);
        }
        if (g_sht31Init) {
            float t = g_sht31.readTemperature();
            float h = g_sht31.readHumidity();
            if (!isnan(t) && !isnan(h) && t >= -10.0f && t <= 80.0f && h >= 0.0f && h <= 100.0f) {
                next.sht31Ok = true;
                next.temperature = constrain(t, 0.0f, 60.0f);
                next.humidity = constrain(h, 0.0f, 100.0f);
            }
        }
    } else if (i2cDevicePresent(0x44)) {
        g_sht31Addr = 0x44;
        g_sht31Init = g_sht31.begin(0x44);
    } else {
        g_sht31Init = false;
    }

    // 2. DHT22 (GPIO 4) fallback if SHT31 absent
    float dhtT = g_dht.readTemperature();
    float dhtH = g_dht.readHumidity();
    if (!isnan(dhtT) && !isnan(dhtH) && dhtT >= -10.0f && dhtT <= 80.0f && dhtH >= 0.0f && dhtH <= 100.0f) {
        next.dhtOk = true;
        if (!next.sht31Ok) {
            next.temperature = constrain(dhtT, 0.0f, 60.0f);
            next.humidity = constrain(dhtH, 0.0f, 100.0f);
        }
    }

    // 3. BH1750 (I2C) light lux
    if (i2cDevicePresent(g_bh1750Addr)) {
        if (!g_bh1750Init) {
            g_bh1750Init = g_bh1750.begin(BH1750::CONTINUOUS_HIGH_RES_MODE, g_bh1750Addr, &Wire);
        }
        if (g_bh1750Init) {
            float lux = g_bh1750.readLightLevel();
            if (!isnan(lux) && lux >= 0.0f) {
                next.bh1750Ok = true;
                next.lightLux = constrain(lux, 0.0f, 500.0f);
            }
        }
    } else {
        g_bh1750Init = false;
    }

    // 4. Analog MQ-135 (GPIO 34) & LDR (GPIO 35)
    // Only trust analog rails when not floating/railed near 0 or 4095 AND digital bus/DHT confirms a wired harness,
    // or within valid sensor divider window (300..3850 ADC counts).
    uint16_t mqRaw = readAdcAveraged(PIN_MQ135_ADC);
    if ((next.sht31Ok || next.dhtOk || next.bh1750Ok) && mqRaw >= 200 && mqRaw <= 3950) {
        next.mq135Ok = true;
        float aqi = 100.0f - ((static_cast<float>(mqRaw) - 350.0f) / (3600.0f - 350.0f)) * 100.0f;
        next.airQuality = constrain(aqi, 0.0f, 100.0f);
    }

    uint16_t ldrRaw = readAdcAveraged(PIN_LDR_ADC);
    if (!next.bh1750Ok && (next.sht31Ok || next.dhtOk) && ldrRaw >= 150 && ldrRaw <= 3950) {
        next.ldrOk = true;
        next.lightLux = constrain((static_cast<float>(ldrRaw) / 4095.0f) * 500.0f, 0.0f, 500.0f);
    }

    next.sensorsConnected = next.sht31Ok || next.dhtOk || next.bh1750Ok;
    g_sensors = next;
}

// ============================================================================
// Structured JSON Serialization (USB Serial & HTTP)
// ============================================================================

void populateActuatorsJson(JsonObject obj) {
    obj["cooler"] = g_actuators.cooler;
    obj["cooler_motor"] = g_actuators.cooler;
    obj["fan"] = g_actuators.fan;
    obj["heater"] = g_actuators.heater;
    obj["light"] = g_actuators.light;
    obj["light_brightness"] = g_actuators.lightBrightness;
}

void emitAck(const char* cmdName, bool ok, bool interlockTriggered, const char* message = nullptr, const char* cmdId = nullptr) {
    JsonDocument doc;
    doc["type"] = "ack";
    doc["ok"] = ok;
    doc["cmd"] = cmdName;
    if (cmdId != nullptr && cmdId[0] != '\0') {
        doc["cmd_id"] = cmdId;
    }
    doc["interlock_triggered"] = interlockTriggered;
    doc["relay_active_low"] = g_cfg.relayActiveLow;
    if (message != nullptr && message[0] != '\0') {
        doc["message"] = message;
    }
    JsonObject act = doc["actuators"].to<JsonObject>();
    populateActuatorsJson(act);
    serializeJson(doc, Serial);
    Serial.println();
}

void emitSerialTelemetry() {
    g_seqNum++;
    JsonDocument doc;
    doc["type"] = "telemetry";
    doc["shed_id"] = g_cfg.shedId;
    doc["device_id"] = buildDeviceId();
    doc["seq"] = g_seqNum;
    doc["sensors_connected"] = g_sensors.sensorsConnected;
    doc["dht_ok"] = g_sensors.dhtOk;
    doc["sht31_ok"] = g_sensors.sht31Ok;
    doc["bh1750_ok"] = g_sensors.bh1750Ok;
    doc["mq135_ok"] = g_sensors.mq135Ok;
    doc["ldr_ok"] = g_sensors.ldrOk;
    doc["temperature"] = roundf(g_sensors.temperature * 10.0f) / 10.0f;
    doc["humidity"] = roundf(g_sensors.humidity * 10.0f) / 10.0f;
    doc["air_quality"] = roundf(g_sensors.airQuality * 10.0f) / 10.0f;
    doc["light_lux"] = roundf(g_sensors.lightLux * 10.0f) / 10.0f;
    doc["wifi_connected"] = (WiFi.status() == WL_CONNECTED);
    doc["relay_active_low"] = g_cfg.relayActiveLow;
    doc["firmware_version"] = FIRMWARE_VERSION;
    doc["uptime_ms"] = millis();

    JsonObject act = doc["actuators"].to<JsonObject>();
    populateActuatorsJson(act);

    serializeJson(doc, Serial);
    Serial.println();
}

// ============================================================================
// Channel 1: USB Serial Command Handlers (JSON + Human CLI)
// ============================================================================

void printHelp() {
    Serial.println(F("# === Setu ESP32 Hardware Controller (115200 baud) ==="));
    Serial.println(F("# Outputs: Cooler=GPIO26 + Motor=GPIO19 | Fan=GPIO27 | Heater=GPIO25 | LightRelay=GPIO32 | LightPWM=GPIO33"));
    Serial.println(F("# Sensors: DHT22=GPIO4 | I2C(SHT31/BH1750)=SDA21/SCL22 | MQ135=GPIO34 | LDR=GPIO35 | LED=GPIO2"));
    Serial.println(F("# Human Commands:"));
    Serial.println(F("#   COOLER ON | COOLER OFF        (Controls GPIO 26 + GPIO 19 together; turns Heater OFF)"));
    Serial.println(F("#   FAN ON | FAN OFF              (Controls GPIO 27)"));
    Serial.println(F("#   HEATER ON | HEATER OFF        (Controls GPIO 25; turns Cooler + Motor OFF)"));
    Serial.println(F("#   LIGHT ON | LIGHT OFF          (Controls GPIO 32 relay + GPIO 33 PWM)"));
    Serial.println(F("#   LIGHT <0-100>                 (Sets bulb PWM brightness 0..100%)"));
    Serial.println(F("#   ALL OFF                       (Forces all actuators OFF)"));
    Serial.println(F("#   TEST                          (Sequential safe relay self-test)"));
    Serial.println(F("#   STATUS                        (Prints state & emits telemetry JSON)"));
    Serial.println(F("#   ACTIVE_LOW 1 | ACTIVE_LOW 0   (1=Active-LOW optocoupler, 0=Active-HIGH; saved in NVS)"));
    Serial.println(F("#   SET_WIFI <ssid> <pass>        (Save Wi-Fi in NVS and connect)"));
    Serial.println(F("#   SET_API <base_url>            (Save API base URL in NVS, e.g. https://host)"));
    Serial.println(F("#   SET_SHED <shed_id>            (Save shed ID in NVS, default shed_01)"));
    Serial.println(F("#   SET_KEY <device_key>          (Save X-Device-Key in NVS)"));
    Serial.println(F("#   CLEAR_WIFI                    (Erase saved Wi-Fi credentials in NVS)"));
    Serial.println(F("#   HELP                          (Show this help)"));
}

void printStatus() {
    Serial.printf(
        "# STATUS | fw=%s | shed=%s | active_low=%d | wifi=%s (%s) | api=%s\n",
        FIRMWARE_VERSION,
        g_cfg.shedId.c_str(),
        g_cfg.relayActiveLow ? 1 : 0,
        (WiFi.status() == WL_CONNECTED) ? "CONNECTED" : (isPlaceholderValue(g_cfg.wifiSsid) ? "UNCONFIGURED" : "DISCONNECTED"),
        (WiFi.status() == WL_CONNECTED) ? WiFi.localIP().toString().c_str() : "-",
        g_cfg.apiBase.length() > 0 ? g_cfg.apiBase.c_str() : "-"
    );
    Serial.printf(
        "# RELAYS | cooler=%d (GPIO26+19) | fan=%d (GPIO27) | heater=%d (GPIO25) | light=%d (GPIO32) pwm=%d%% (GPIO33)\n",
        g_actuators.cooler ? 1 : 0,
        g_actuators.fan ? 1 : 0,
        g_actuators.heater ? 1 : 0,
        g_actuators.light ? 1 : 0,
        g_actuators.lightBrightness
    );
    Serial.printf(
        "# SENSORS | connected=%d (sht31=%d dht22=%d bh1750=%d mq135=%d ldr=%d) | T=%.1fC H=%.1f%% AQI=%.1f%% Lux=%.1f\n",
        g_sensors.sensorsConnected ? 1 : 0,
        g_sensors.sht31Ok ? 1 : 0,
        g_sensors.dhtOk ? 1 : 0,
        g_sensors.bh1750Ok ? 1 : 0,
        g_sensors.mq135Ok ? 1 : 0,
        g_sensors.ldrOk ? 1 : 0,
        g_sensors.temperature,
        g_sensors.humidity,
        g_sensors.airQuality,
        g_sensors.lightLux
    );
    emitSerialTelemetry();
}

void startSelfTest() {
    ActuatorState offState;
    applyActuatorState(offState, "self_test");
    g_testStep = 1;
    g_testStepStartMs = millis();
    Serial.println(F("# [TEST] Starting sequential safe relay test (interlock verified)..."));
    setSingleActuator("cooler", true, 0, false, "self_test");
    Serial.println(F("# [TEST] Step 1/5: COOLER + COOLER_MOTOR ON (GPIO 26 + GPIO 19)"));
}

void updateSelfTest() {
    if (g_testStep == 0) {
        return;
    }
    if (millis() - g_testStepStartMs < TEST_STEP_DURATION_MS) {
        return;
    }
    g_testStepStartMs = millis();
    g_testStep++;

    if (g_testStep == 2) {
        setSingleActuator("cooler", false, 0, false, "self_test");
        setSingleActuator("fan", true, 0, false, "self_test");
        Serial.println(F("# [TEST] Step 2/5: COOLER OFF, FAN ON (GPIO 27)"));
    } else if (g_testStep == 3) {
        setSingleActuator("fan", false, 0, false, "self_test");
        setSingleActuator("heater", true, 0, false, "self_test");
        Serial.println(F("# [TEST] Step 3/5: FAN OFF, HEATER ON (GPIO 25)"));
    } else if (g_testStep == 4) {
        setSingleActuator("heater", false, 0, false, "self_test");
        setSingleActuator("light", true, 25, true, "self_test");
        Serial.println(F("# [TEST] Step 4/5: HEATER OFF, LIGHT ON 25% PWM (GPIO 32 + GPIO 33)"));
    } else if (g_testStep == 5) {
        setSingleActuator("light", true, 100, true, "self_test");
        Serial.println(F("# [TEST] Step 5/5: LIGHT ON 100% PWM (GPIO 32 + GPIO 33)"));
    } else {
        ActuatorState offState;
        applyActuatorState(offState, "self_test");
        g_testStep = 0;
        Serial.println(F("# [TEST] Complete: ALL actuators restored OFF."));
        emitAck("TEST", true, false, "self_test_complete");
    }
}

void handleJsonCommand(const char* line) {
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, line);
    if (err) {
        emitAck("PARSE_ERROR", false, false, err.c_str());
        return;
    }

    const char* cmdId = doc["cmd_id"] | "";
    String cmd = doc["cmd"] | "";
    cmd.trim();
    cmd.toUpperCase();

    if (cmd == "SET_STATE") {
        g_testStep = 0;
        JsonObject src = doc["actuators"].is<JsonObject>()
            ? doc["actuators"].as<JsonObject>()
            : doc.as<JsonObject>();

        ActuatorState next = g_actuators;
        if (src["cooler"].is<bool>()) next.cooler = src["cooler"].as<bool>();
        if (src["fan"].is<bool>()) next.fan = src["fan"].as<bool>();
        if (src["heater"].is<bool>()) next.heater = src["heater"].as<bool>();

        const bool hasLightBool = src["light"].is<bool>();
        const bool hasBrightness = src["light_brightness"].is<int>();
        if (hasLightBool) next.light = src["light"].as<bool>();
        if (hasBrightness) {
            next.lightBrightness = src["light_brightness"].as<int>();
            if (!hasLightBool) {
                next.light = (next.lightBrightness > 0);
            }
        }

        bool interlock = false;
        applyActuatorState(next, "serial_json", &interlock);
        emitAck("SET_STATE", true, interlock, nullptr, cmdId);
    } else if (cmd == "SET_ACTUATOR") {
        g_testStep = 0;
        String actuator = doc["actuator"] | "";
        bool state = doc["state"] | false;
        bool hasVal = doc["value"].is<int>();
        int value = hasVal ? doc["value"].as<int>() : 0;

        bool interlock = false;
        bool ok = setSingleActuator(actuator, state, value, hasVal, "serial_json", &interlock);
        emitAck("SET_ACTUATOR", ok, interlock, ok ? nullptr : "unknown_actuator", cmdId);
    } else if (cmd == "GET_STATE") {
        emitSerialTelemetry();
        emitAck("GET_STATE", true, false, nullptr, cmdId);
    } else if (cmd == "ALL_OFF") {
        g_testStep = 0;
        ActuatorState offState;
        applyActuatorState(offState, "serial_json");
        emitAck("ALL_OFF", true, false, nullptr, cmdId);
    } else {
        emitAck(cmd.length() > 0 ? cmd.c_str() : "UNKNOWN", false, false, "unsupported_cmd", cmdId);
    }
}

bool extractTwoArgs(const String& rest, String& arg1, String& arg2) {
    String s = rest;
    s.trim();
    if (s.length() == 0) {
        return false;
    }

    if (s.startsWith("\"")) {
        int closeIdx = s.indexOf('"', 1);
        if (closeIdx <= 1) return false;
        arg1 = s.substring(1, closeIdx);
        arg2 = s.substring(closeIdx + 1);
        arg2.trim();
        if (arg2.startsWith("\"") && arg2.endsWith("\"") && arg2.length() >= 2) {
            arg2 = arg2.substring(1, arg2.length() - 1);
        }
        return true;
    }

    int spaceIdx = s.indexOf(' ');
    if (spaceIdx < 0) {
        arg1 = s;
        arg2 = "";
        return true;
    }
    arg1 = s.substring(0, spaceIdx);
    arg2 = s.substring(spaceIdx + 1);
    arg2.trim();
    return arg1.length() > 0;
}

void triggerWifiReconnect();

void handleTextCommand(const String& rawLine) {
    String upper = rawLine;
    upper.trim();
    upper.toUpperCase();

    bool interlock = false;
    if (upper == "COOLER ON") {
        g_testStep = 0;
        setSingleActuator("cooler", true, 0, false, "serial_cli", &interlock);
        emitAck("COOLER_ON", true, interlock);
    } else if (upper == "COOLER OFF") {
        g_testStep = 0;
        setSingleActuator("cooler", false, 0, false, "serial_cli", &interlock);
        emitAck("COOLER_OFF", true, interlock);
    } else if (upper == "FAN ON") {
        g_testStep = 0;
        setSingleActuator("fan", true, 0, false, "serial_cli", &interlock);
        emitAck("FAN_ON", true, interlock);
    } else if (upper == "FAN OFF") {
        g_testStep = 0;
        setSingleActuator("fan", false, 0, false, "serial_cli", &interlock);
        emitAck("FAN_OFF", true, interlock);
    } else if (upper == "HEATER ON") {
        g_testStep = 0;
        setSingleActuator("heater", true, 0, false, "serial_cli", &interlock);
        emitAck("HEATER_ON", true, interlock);
    } else if (upper == "HEATER OFF") {
        g_testStep = 0;
        setSingleActuator("heater", false, 0, false, "serial_cli", &interlock);
        emitAck("HEATER_OFF", true, interlock);
    } else if (upper == "LIGHT ON") {
        g_testStep = 0;
        setSingleActuator("light", true, 0, false, "serial_cli", &interlock);
        emitAck("LIGHT_ON", true, interlock);
    } else if (upper == "LIGHT OFF") {
        g_testStep = 0;
        setSingleActuator("light", false, 0, false, "serial_cli", &interlock);
        emitAck("LIGHT_OFF", true, interlock);
    } else if (upper.startsWith("LIGHT ")) {
        g_testStep = 0;
        String arg = upper.substring(6);
        arg.trim();
        bool isDigits = arg.length() > 0;
        for (size_t i = 0; i < arg.length(); ++i) {
            if (!isDigit(arg[i])) isDigits = false;
        }
        if (isDigits) {
            int pct = constrain(arg.toInt(), 0, 100);
            setSingleActuator("light_brightness", pct > 0, pct, true, "serial_cli", &interlock);
            emitAck("LIGHT_PWM", true, interlock);
        } else {
            emitAck("LIGHT", false, false, "usage: LIGHT <0-100|ON|OFF>");
        }
    } else if (upper == "ALL OFF") {
        g_testStep = 0;
        ActuatorState offState;
        applyActuatorState(offState, "serial_cli");
        emitAck("ALL_OFF", true, false);
    } else if (upper == "STATUS") {
        printStatus();
    } else if (upper == "TEST") {
        startSelfTest();
    } else if (upper == "HELP" || upper == "?") {
        printHelp();
    } else if (upper == "ACTIVE_LOW 1" || upper == "ACTIVE_LOW 0") {
        g_cfg.relayActiveLow = upper.endsWith("1");
        saveBoolPref("active_low", g_cfg.relayActiveLow);
        writePhysicalOutputs(g_actuators);
        Serial.printf("# [CONFIG] relayActiveLow=%d saved to NVS\n", g_cfg.relayActiveLow ? 1 : 0);
        emitAck("ACTIVE_LOW", true, false);
    } else if (upper.startsWith("SET_WIFI ")) {
        String ssid, pass;
        if (extractTwoArgs(rawLine.substring(9), ssid, pass)) {
            g_cfg.wifiSsid = ssid;
            g_cfg.wifiPass = pass;
            saveStringPref("wifi_ssid", ssid);
            saveStringPref("wifi_pass", pass);
            Serial.printf("# [CONFIG] Wi-Fi SSID '%s' saved to NVS\n", ssid.c_str());
            triggerWifiReconnect();
            emitAck("SET_WIFI", true, false);
        } else {
            emitAck("SET_WIFI", false, false, "usage: SET_WIFI <ssid> <pass>");
        }
    } else if (upper.startsWith("SET_API ")) {
        String api = normalizeApiBase(rawLine.substring(8));
        g_cfg.apiBase = api;
        saveStringPref("api_base", api);
        Serial.printf("# [CONFIG] API base '%s' saved to NVS\n", api.c_str());
        emitAck("SET_API", true, false);
    } else if (upper.startsWith("SET_SHED ")) {
        String shed = rawLine.substring(9);
        shed.trim();
        if (shed.length() > 0) {
            g_cfg.shedId = shed;
            saveStringPref("shed_id", shed);
            Serial.printf("# [CONFIG] Shed ID '%s' saved to NVS\n", shed.c_str());
            emitAck("SET_SHED", true, false);
        } else {
            emitAck("SET_SHED", false, false, "usage: SET_SHED <shed_id>");
        }
    } else if (upper.startsWith("SET_KEY ")) {
        String key = rawLine.substring(8);
        key.trim();
        g_cfg.deviceKey = key;
        saveStringPref("device_key", key);
        Serial.println(F("# [CONFIG] Device key saved to NVS"));
        emitAck("SET_KEY", true, false);
    } else if (upper == "CLEAR_WIFI") {
        g_cfg.wifiSsid = "";
        g_cfg.wifiPass = "";
        saveStringPref("wifi_ssid", "");
        saveStringPref("wifi_pass", "");
        WiFi.disconnect(true);
        Serial.println(F("# [CONFIG] Wi-Fi credentials cleared from NVS"));
        emitAck("CLEAR_WIFI", true, false);
    } else {
        Serial.printf("# [WARN] Unknown command '%s'. Type HELP.\n", rawLine.c_str());
        emitAck("UNKNOWN_CMD", false, false, "unknown_command");
    }
}

void pollSerialCommands() {
    while (Serial.available() > 0) {
        char c = static_cast<char>(Serial.read());
        if (c == '\r') {
            continue;
        }
        if (c == '\n') {
            g_serialBuf[g_serialLen] = '\0';
            String line = String(g_serialBuf);
            line.trim();
            g_serialLen = 0;

            if (line.length() > 0) {
                if (line.startsWith("{")) {
                    handleJsonCommand(line.c_str());
                } else {
                    handleTextCommand(line);
                }
            }
        } else if (g_serialLen < SERIAL_LINE_MAX_LEN - 1) {
            g_serialBuf[g_serialLen++] = c;
        }
    }
}

// ============================================================================
// Channel 2: Non-Blocking Wi-Fi + HTTP REST Polling
// ============================================================================

void triggerWifiReconnect() {
    if (isPlaceholderValue(g_cfg.wifiSsid)) {
        return;
    }
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.disconnect(false);
    WiFi.begin(g_cfg.wifiSsid.c_str(), g_cfg.wifiPass.c_str());
    g_lastWifiAttemptMs = millis();
    Serial.printf("# [WIFI] Connecting to '%s'...\n", g_cfg.wifiSsid.c_str());
}

void maintainWifi() {
    if (isPlaceholderValue(g_cfg.wifiSsid)) {
        return;
    }
    const bool connected = (WiFi.status() == WL_CONNECTED);
    if (connected && !g_wifiConnectedPrev) {
        g_wifiConnectedPrev = true;
        Serial.printf("# [WIFI] Connected! IP=%s RSSI=%d dBm\n",
                      WiFi.localIP().toString().c_str(), WiFi.RSSI());
    } else if (!connected && g_wifiConnectedPrev) {
        g_wifiConnectedPrev = false;
        Serial.println(F("# [WIFI] Disconnected; continuing USB Serial operation."));
    }

    if (!connected && (millis() - g_lastWifiAttemptMs >= WIFI_RETRY_INTERVAL_MS)) {
        triggerWifiReconnect();
    }
}

bool executeHttpRequest(const char* method, const String& url, const String& body, int& outCode, String& outResp) {
    HTTPClient http;
    http.setTimeout(HTTP_TIMEOUT_MS);
    http.setConnectTimeout(HTTP_TIMEOUT_MS);
    http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);

    bool begun = false;
    WiFiClient plainClient;
    WiFiClientSecure secureClient;
    if (url.startsWith("https://")) {
        // Allows connecting to cloud HTTPS backends without embedding rotating root CAs in flash.
        secureClient.setInsecure();
        begun = http.begin(secureClient, url);
    } else {
        begun = http.begin(plainClient, url);
    }

    if (!begun) {
        outCode = -1;
        return false;
    }

    if (g_cfg.deviceKey.length() > 0) {
        http.addHeader("X-Device-Key", g_cfg.deviceKey);
    }
    if (body.length() > 0) {
        http.addHeader("Content-Type", "application/json");
    }

    if (strcmp(method, "POST") == 0) {
        outCode = http.POST(body);
    } else {
        outCode = http.GET();
    }

    if (outCode > 0) {
        outResp = http.getString();
    }
    http.end();
    return outCode >= 200 && outCode < 300;
}

void pollBackendDeviceState() {
    if (WiFi.status() != WL_CONNECTED || g_cfg.apiBase.length() == 0) {
        return;
    }
    const String url = g_cfg.apiBase + "/api/v1/control/" + g_cfg.shedId + "/device-state";
    int code = 0;
    String resp;
    if (!executeHttpRequest("GET", url, "", code, resp)) {
        if (code != g_lastPollErrorCode) {
            g_lastPollErrorCode = code;
            Serial.printf("# [HTTP] device-state poll failed (code=%d)\n", code);
        }
        return;
    }
    g_lastPollErrorCode = 0;

    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, resp);
    if (err) {
        return;
    }

    JsonObject src = doc["actuators"].is<JsonObject>()
        ? doc["actuators"].as<JsonObject>()
        : doc.as<JsonObject>();

    ActuatorState next = g_actuators;
    if (src["cooler"].is<bool>()) next.cooler = src["cooler"].as<bool>();
    if (src["fan"].is<bool>()) next.fan = src["fan"].as<bool>();
    if (src["heater"].is<bool>()) next.heater = src["heater"].as<bool>();
    const bool hasLight = src["light"].is<bool>();
    const bool hasBright = src["light_brightness"].is<int>();
    if (hasLight) next.light = src["light"].as<bool>();
    if (hasBright) {
        next.lightBrightness = src["light_brightness"].as<int>();
        if (!hasLight) {
            next.light = (next.lightBrightness > 0);
        }
    }

    bool interlock = false;
    if (applyActuatorState(next, "http_poll", &interlock)) {
        emitAck("HTTP_SYNC", true, interlock);
    }
}

void postBackendTelemetry() {
    if (WiFi.status() != WL_CONNECTED || g_cfg.apiBase.length() == 0) {
        return;
    }
    const String url = g_cfg.apiBase + "/api/v1/telemetry/record";

    JsonDocument doc;
    doc["shed_id"] = g_cfg.shedId;
    doc["device_id"] = buildDeviceId();
    doc["temperature"] = constrain(roundf(g_sensors.temperature * 10.0f) / 10.0f, 0.0f, 60.0f);
    doc["humidity"] = constrain(roundf(g_sensors.humidity * 10.0f) / 10.0f, 0.0f, 100.0f);
    doc["air_quality"] = constrain(roundf(g_sensors.airQuality * 10.0f) / 10.0f, 0.0f, 100.0f);
    doc["light_lux"] = constrain(roundf(g_sensors.lightLux * 10.0f) / 10.0f, 0.0f, 500.0f);
    doc["sensors_connected"] = g_sensors.sensorsConnected;
    doc["sequence_number"] = g_seqNum;
    doc["firmware_version"] = FIRMWARE_VERSION;
    doc["schema_version"] = SCHEMA_VERSION;
    doc["quality_status"] = g_sensors.sensorsConnected ? "GOOD" : "SIMULATED";

    String body;
    serializeJson(doc, body);

    int code = 0;
    String resp;
    if (!executeHttpRequest("POST", url, body, code, resp)) {
        if (code != g_lastPostErrorCode) {
            g_lastPostErrorCode = code;
            Serial.printf("# [HTTP] telemetry POST failed (code=%d)\n", code);
        }
        return;
    }
    g_lastPostErrorCode = 0;
}

// ============================================================================
// Status LED Heartbeat
// ============================================================================

void updateStatusLed() {
    const uint32_t now = millis();
    if (now < g_ledFlashUntilMs) {
        return;
    }

    uint32_t periodMs = 2000;
    uint32_t onMs = 150;
    if (g_testStep > 0 || (g_lastInterlockMs > 0 && now - g_lastInterlockMs < 3000)) {
        periodMs = 200;
        onMs = 100;
    } else if (WiFi.status() == WL_CONNECTED) {
        periodMs = 1000;
        onMs = 800;
    }

    const uint32_t phase = now % periodMs;
    const bool desired = (phase < onMs);
    if (desired != g_ledState) {
        g_ledState = desired;
        digitalWrite(PIN_STATUS_LED, desired ? HIGH : LOW);
    }
}

// ============================================================================
// Arduino Entry Points
// ============================================================================

void setup() {
    loadConfigFromNvs();
    initHardwarePins();

    Serial.begin(SERIAL_BAUD_RATE);
    delay(100);
    Serial.printf("\n# Setu / SeriCare ESP32 Firmware v%s booted (shed=%s, active_low=%d)\n",
                  FIRMWARE_VERSION, g_cfg.shedId.c_str(), g_cfg.relayActiveLow ? 1 : 0);
    Serial.println(F("# Channel 1: USB Serial (115200 baud) ready. Type HELP for commands."));

    initSensors();
    pollSensors();

    if (!isPlaceholderValue(g_cfg.wifiSsid)) {
        triggerWifiReconnect();
    } else {
        Serial.println(F("# Channel 2: Wi-Fi unconfigured (running in USB-Serial mode; use SET_WIFI/SET_API/SET_KEY to enable)."));
    }

    emitSerialTelemetry();
}

void loop() {
    pollSerialCommands();
    updateSelfTest();
    maintainWifi();
    updateStatusLed();

    const uint32_t now = millis();

    if (now - g_lastSensorMs >= SENSOR_POLL_INTERVAL_MS) {
        g_lastSensorMs = now;
        pollSensors();
    }

    if (now - g_lastSerialTelemMs >= SERIAL_TELEM_INTERVAL_MS) {
        g_lastSerialTelemMs = now;
        emitSerialTelemetry();
    }

    if (now - g_lastHttpPollMs >= HTTP_STATE_POLL_MS) {
        g_lastHttpPollMs = now;
        pollBackendDeviceState();
    }

    if (now - g_lastHttpPostMs >= HTTP_TELEM_POST_MS) {
        g_lastHttpPostMs = now;
        postBackendTelemetry();
    }
}
