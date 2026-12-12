#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <WebServer.h>
#include <WebSocketsClient.h>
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
#  define SETU_SHED_ID ""
#endif
#ifndef SETU_DEVICE_KEY
#  define SETU_DEVICE_KEY ""
#endif
#ifndef SETU_DEFAULT_DEV_KEY
#  define SETU_DEFAULT_DEV_KEY "setu-iot-device-key-2026"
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
    String deviceIdOverride;
    bool relayActiveLow = false;
};

static Preferences g_prefs;
static DeviceConfig g_cfg;
static ActuatorState g_actuators;
static SensorReading g_sensors;

static WebSocketsClient g_ws;
static WebServer g_webServer(80);

static DHT g_dht(PIN_DHT22, DHT22);
static Adafruit_SHT31 g_sht31 = Adafruit_SHT31();
static BH1750 g_bh1750(0x23);

static bool g_sht31Init = false;
static uint8_t g_sht31Addr = 0x44;
static bool g_bh1750Init = false;
static uint8_t g_bh1750Addr = 0x23;

static char g_serialBuf[SERIAL_LINE_MAX_LEN];
static size_t g_serialLen = 0;

static String g_hardwareMac;
static String g_defaultDeviceId;

static bool g_assigned = false;
static String g_assignedFarmerId;

static bool g_wsInitialized = false;
static bool g_wsConnected = false;
static bool g_wsNeedsReinit = false;
static bool g_wsFirstTelemSent = false;
static uint32_t g_lastWsTelemMs = 0;
static float g_lastWsTemp = NAN;
static float g_lastWsHum = NAN;
static float g_lastWsAqi = NAN;
static float g_lastWsLux = NAN;

static bool g_apActive = false;
static bool g_webServerStarted = false;
static uint32_t g_pendingWifiApplyAtMs = 0;
static uint32_t g_wifiDisconnectedSinceMs = 0;

static uint32_t g_seqNum = 0;
static uint32_t g_lastSensorMs = 0;
static uint32_t g_lastSerialTelemMs = 0;
static uint32_t g_lastWifiAttemptMs = 0;
static uint32_t g_ledFlashUntilMs = 0;
static uint32_t g_lastInterlockMs = 0;
static bool g_ledState = false;
static bool g_wifiConnectedPrev = false;

// Non-blocking relay self-test state machine
static uint8_t g_testStep = 0;
static uint32_t g_testStepStartMs = 0;
static constexpr uint32_t TEST_STEP_DURATION_MS = 650;

// Forward declarations
void triggerWifiReconnect();
void startSoftApPortal(bool apOnly);
void stopSoftApPortal();

// ============================================================================
// Utility & Hardware Identity Helpers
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

void initHardwareIdentity() {
    const uint64_t efuseMac = ESP.getEfuseMac();
    uint8_t mac[6];
    for (int i = 0; i < 6; ++i) {
        mac[i] = static_cast<uint8_t>((efuseMac >> (8 * i)) & 0xFFU);
    }

    char macBuf[18];
    snprintf(macBuf, sizeof(macBuf), "%02X:%02X:%02X:%02X:%02X:%02X",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    g_hardwareMac = String(macBuf);

    char idBuf[20];
    snprintf(idBuf, sizeof(idBuf), "ESP32-%02X%02X%02X%02X%02X%02X",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    g_defaultDeviceId = String(idBuf);
}

String buildDeviceId() {
    if (g_cfg.deviceIdOverride.length() > 0) {
        return g_cfg.deviceIdOverride;
    }
    return g_defaultDeviceId;
}

String normalizeApiBase(String url) {
    url.trim();
    while (url.endsWith("/")) {
        url.remove(url.length() - 1);
    }
    if (url.endsWith("/api/v1/iot/ws")) {
        url.remove(url.length() - 15);
    } else if (url.endsWith("/api/v1")) {
        url.remove(url.length() - 7);
    }
    while (url.endsWith("/")) {
        url.remove(url.length() - 1);
    }
    return url;
}

bool parseWsEndpoint(const String& baseUrl, bool& outUseSsl, String& outHost, uint16_t& outPort, String& outPath) {
    String url = normalizeApiBase(baseUrl);
    if (url.length() == 0) {
        return false;
    }

    String lower = url;
    lower.toLowerCase();

    String rest;
    if (lower.startsWith("https://")) {
        outUseSsl = true;
        outPort = 443;
        rest = url.substring(8);
    } else if (lower.startsWith("wss://")) {
        outUseSsl = true;
        outPort = 443;
        rest = url.substring(6);
    } else if (lower.startsWith("http://")) {
        outUseSsl = false;
        outPort = 80;
        rest = url.substring(7);
    } else if (lower.startsWith("ws://")) {
        outUseSsl = false;
        outPort = 80;
        rest = url.substring(5);
    } else {
        const bool looksLocal = lower.startsWith("localhost") || isDigit(static_cast<unsigned char>(lower[0]));
        outUseSsl = !looksLocal;
        outPort = outUseSsl ? 443 : 80;
        rest = url;
    }

    String hostPort = rest;
    String basePath = "";
    const int slashIdx = rest.indexOf('/');
    if (slashIdx >= 0) {
        hostPort = rest.substring(0, slashIdx);
        basePath = rest.substring(slashIdx);
        while (basePath.endsWith("/")) {
            basePath.remove(basePath.length() - 1);
        }
    }

    const int colonIdx = hostPort.lastIndexOf(':');
    if (colonIdx > 0) {
        const String portStr = hostPort.substring(colonIdx + 1);
        const long parsedPort = portStr.toInt();
        if (parsedPort > 0 && parsedPort <= 65535) {
            outPort = static_cast<uint16_t>(parsedPort);
            hostPort = hostPort.substring(0, colonIdx);
        }
    }

    hostPort.trim();
    outHost = hostPort;
    outPath = basePath + WS_ENDPOINT_PATH;
    return outHost.length() > 0;
}

bool isPlaceholderValue(const String& v) {
    return v.length() == 0 ||
           v == "YOUR_WIFI_SSID" ||
           v == "YOUR_WIFI_PASSWORD" ||
           v == "REPLACE_WITH_WIFI_SSID";
}

String htmlEscape(const String& input) {
    String out;
    out.reserve(input.length() + 16);
    for (size_t i = 0; i < input.length(); ++i) {
        const char c = input[i];
        switch (c) {
            case '&': out += F("&amp;"); break;
            case '<': out += F("&lt;"); break;
            case '>': out += F("&gt;"); break;
            case '"': out += F("&quot;"); break;
            case '\'': out += F("&#39;"); break;
            default: out += c; break;
        }
    }
    return out;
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

ActuatorState extractActuatorStateFromJson(JsonObjectConst src, const ActuatorState& base) {
    ActuatorState next = base;
    if (src["cooler"].is<bool>()) {
        next.cooler = src["cooler"].as<bool>();
    } else if (src["cooler_motor"].is<bool>()) {
        next.cooler = src["cooler_motor"].as<bool>();
    } else if (src["motor"].is<bool>()) {
        next.cooler = src["motor"].as<bool>();
    }
    if (src["fan"].is<bool>()) {
        next.fan = src["fan"].as<bool>();
    }
    if (src["heater"].is<bool>()) {
        next.heater = src["heater"].as<bool>();
    }

    const bool hasLightBool = src["light"].is<bool>();
    const bool hasBrightness = src["light_brightness"].is<int>() || src["light_brightness"].is<float>();
    if (hasLightBool) {
        next.light = src["light"].as<bool>();
    }
    if (hasBrightness) {
        next.lightBrightness = static_cast<int>(roundf(src["light_brightness"].as<float>()));
        if (!hasLightBool) {
            next.light = (next.lightBrightness > 0);
        }
    }
    return next;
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
    String nvsSsid  = g_prefs.getString("wifi_ssid", "");
    String nvsPass  = g_prefs.getString("wifi_pass", "");
    String nvsApi   = g_prefs.getString("api_base", "");
    String nvsShed  = g_prefs.getString("shed_id", "");
    String nvsKey   = g_prefs.getString("device_key", "");
    String nvsDevId = g_prefs.getString("device_id", "");
    g_cfg.relayActiveLow = g_prefs.getBool("active_low", false);
    g_prefs.end();

    g_cfg.wifiSsid = !isPlaceholderValue(nvsSsid) ? nvsSsid : String(SETU_WIFI_SSID);
    g_cfg.wifiPass = (nvsPass.length() > 0 || !isPlaceholderValue(nvsSsid)) ? nvsPass : String(SETU_WIFI_PASSWORD);

    String apiFallback = String(SETU_API_BASE_URL);
    if (apiFallback.length() == 0) {
        apiFallback = DEFAULT_API_BASE_URL;
    }
    g_cfg.apiBase = normalizeApiBase(nvsApi.length() > 0 ? nvsApi : apiFallback);
    if (g_cfg.apiBase.length() == 0) {
        g_cfg.apiBase = DEFAULT_API_BASE_URL;
    }

    g_cfg.shedId = nvsShed.length() > 0 ? nvsShed : String(SETU_SHED_ID);

    String keyFallback = String(SETU_DEVICE_KEY);
    if (keyFallback.length() == 0) {
        keyFallback = SETU_DEFAULT_DEV_KEY;
    }
    g_cfg.deviceKey = nvsKey.length() > 0 ? nvsKey : keyFallback;

    nvsDevId.trim();
    g_cfg.deviceIdOverride = nvsDevId;

    // Cloud remains authoritative on boot after any power cut: start unassigned & OFF.
    g_assigned = false;
    g_assignedFarmerId = "";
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

void persistAssignmentHints(const String& farmerId, const String& shedId) {
    g_prefs.begin(NVS_NAMESPACE, false);
    if (g_prefs.getString("farmer_id", "") != farmerId) {
        g_prefs.putString("farmer_id", farmerId);
    }
    if (g_prefs.getString("shed_id", "") != shedId) {
        g_prefs.putString("shed_id", shedId);
    }
    g_prefs.end();
}

void clearCloudAssignment(const char* sourceTag, const char* logLine) {
    g_assigned = false;
    g_assignedFarmerId = "";
    g_cfg.shedId = "";
    persistAssignmentHints("", "");

    ActuatorState offState;
    applyActuatorState(offState, sourceTag);
    if (logLine != nullptr && logLine[0] != '\0') {
        Serial.println(logLine);
    }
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
// Structured JSON Serialization (USB Serial & Cloud WebSocket)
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
    doc["mac_address"] = g_hardwareMac;
    doc["assigned"] = g_assigned;
    if (g_assignedFarmerId.length() > 0) {
        doc["farmer_id"] = g_assignedFarmerId;
    }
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
    doc["ws_connected"] = g_wsConnected;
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
    Serial.printf("# Device ID: %s | MAC: %s\n", buildDeviceId().c_str(), g_hardwareMac.c_str());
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
    Serial.println(F("#   SET_API <base_url>            (Save API base URL in NVS, e.g. https://setu-8vh9.onrender.com)"));
    Serial.println(F("#   SET_KEY <device_key>          (Save X-Device-Key in NVS)"));
    Serial.println(F("#   SET_SHED <shed_id>            (Optional offline USB shed ID in NVS)"));
    Serial.println(F("#   SET_DEVICE_ID <id|AUTO>       (Override Device ID or AUTO for eFuse MAC)"));
    Serial.println(F("#   START_AP | STOP_AP            (Start/stop SoftAP 'Setu-ESP32-Setup' at 192.168.4.1)"));
    Serial.println(F("#   CLEAR_WIFI                    (Erase saved Wi-Fi credentials & start SoftAP setup)"));
    Serial.println(F("#   HELP                          (Show this help)"));
}

void printStatus() {
    const char* wifiStatus = (WiFi.status() == WL_CONNECTED)
        ? "CONNECTED"
        : (g_apActive ? "AP_SETUP" : (isPlaceholderValue(g_cfg.wifiSsid) ? "UNCONFIGURED" : "DISCONNECTED"));
    Serial.printf(
        "# STATUS | fw=%s | device=%s | mac=%s | assigned=%d | farmer=%s | shed=%s | active_low=%d | wifi=%s (%s) | ws=%s | api=%s\n",
        FIRMWARE_VERSION,
        buildDeviceId().c_str(),
        g_hardwareMac.c_str(),
        g_assigned ? 1 : 0,
        g_assignedFarmerId.length() > 0 ? g_assignedFarmerId.c_str() : "-",
        g_cfg.shedId.length() > 0 ? g_cfg.shedId.c_str() : "-",
        g_cfg.relayActiveLow ? 1 : 0,
        wifiStatus,
        (WiFi.status() == WL_CONNECTED) ? WiFi.localIP().toString().c_str() : (g_apActive ? "192.168.4.1" : "-"),
        g_wsConnected ? "CONNECTED" : "DISCONNECTED",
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

        ActuatorState next = extractActuatorStateFromJson(src, g_actuators);
        bool interlock = false;
        applyActuatorState(next, "serial_json", &interlock);
        emitAck("SET_STATE", true, interlock, nullptr, cmdId);
    } else if (cmd == "SET_ACTUATOR") {
        g_testStep = 0;
        String actuator = doc["actuator"] | "";
        bool state = doc["state"] | false;
        bool hasVal = doc["value"].is<int>() || doc["value"].is<float>();
        int value = hasVal ? static_cast<int>(roundf(doc["value"].as<float>())) : 0;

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
            if (!isDigit(static_cast<unsigned char>(arg[i]))) isDigits = false;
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
            stopSoftApPortal();
            triggerWifiReconnect();
            emitAck("SET_WIFI", true, false);
        } else {
            emitAck("SET_WIFI", false, false, "usage: SET_WIFI <ssid> <pass>");
        }
    } else if (upper.startsWith("SET_API ")) {
        String api = normalizeApiBase(rawLine.substring(8));
        if (api.length() == 0) {
            api = DEFAULT_API_BASE_URL;
        }
        g_cfg.apiBase = api;
        saveStringPref("api_base", api);
        g_wsNeedsReinit = true;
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
        g_wsNeedsReinit = true;
        Serial.println(F("# [CONFIG] Device key saved to NVS"));
        emitAck("SET_KEY", true, false);
    } else if (upper.startsWith("SET_DEVICE_ID ")) {
        String idArg = rawLine.substring(14);
        idArg.trim();
        String idUpper = idArg;
        idUpper.toUpperCase();
        if (idUpper == "AUTO" || idArg.length() == 0) {
            g_cfg.deviceIdOverride = "";
            saveStringPref("device_id", "");
        } else {
            g_cfg.deviceIdOverride = idArg;
            saveStringPref("device_id", idArg);
        }
        g_wsNeedsReinit = true;
        Serial.printf("# [CONFIG] Active Device ID = '%s'\n", buildDeviceId().c_str());
        emitAck("SET_DEVICE_ID", true, false);
    } else if (upper == "START_AP") {
        startSoftApPortal(isPlaceholderValue(g_cfg.wifiSsid));
        emitAck("START_AP", true, false);
    } else if (upper == "STOP_AP") {
        stopSoftApPortal();
        if (!isPlaceholderValue(g_cfg.wifiSsid)) {
            triggerWifiReconnect();
        }
        emitAck("STOP_AP", true, false);
    } else if (upper == "CLEAR_WIFI") {
        g_cfg.wifiSsid = "";
        g_cfg.wifiPass = "";
        saveStringPref("wifi_ssid", "");
        saveStringPref("wifi_pass", "");
        WiFi.disconnect(true);
        g_wifiConnectedPrev = false;
        g_wsNeedsReinit = true;
        Serial.println(F("# [CONFIG] Wi-Fi credentials cleared from NVS"));
        startSoftApPortal(true);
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
// Channel 2A: SoftAP Provisioning Portal ("Setu-ESP32-Setup" at 192.168.4.1)
// ============================================================================

void handleApRoot() {
    String html;
    html.reserve(2200);
    html += F("<!DOCTYPE html><html><head><meta charset='utf-8'>"
              "<meta name='viewport' content='width=device-width,initial-scale=1'>"
              "<title>Setu ESP32 Setup</title>"
              "<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:440px;margin:24px auto;padding:0 16px;background:#f5f7f6;color:#1b2620}"
              ".card{background:#fff;border-radius:12px;padding:18px;box-shadow:0 2px 10px rgba(0,0,0,.08)}"
              "h2{margin:0 0 8px;font-size:1.25rem;color:#14532d}p{margin:0 0 14px;font-size:.9rem;color:#475569}"
              ".meta{background:#f1f5f9;padding:10px;border-radius:8px;font-size:.82rem;margin-bottom:14px;line-height:1.5}"
              "label{display:block;font-size:.85rem;font-weight:600;margin:10px 0 4px}"
              "input{width:100%;box-sizing:border-box;padding:9px 10px;border:1px solid #cbd5e1;border-radius:8px;font-size:.95rem}"
              "button{margin-top:16px;width:100%;padding:11px;border:0;border-radius:8px;background:#15803d;color:#fff;font-size:1rem;font-weight:600;cursor:pointer}"
              "</style></head><body><div class='card'>"
              "<h2>Setu / SeriCare ESP32 Setup</h2>"
              "<p>Configure Wi-Fi and Cloud Backend for direct WebSocket Push.</p>"
              "<div class='meta'><b>Device ID:</b> ");
    html += htmlEscape(buildDeviceId());
    html += F("<br><b>MAC:</b> ");
    html += htmlEscape(g_hardwareMac);
    html += F("<br><b>Firmware:</b> ");
    html += F(FIRMWARE_VERSION);
    html += F("</div><form method='POST' action='/save'>"
              "<label for='ssid'>Wi-Fi SSID</label>"
              "<input id='ssid' name='ssid' required value='");
    html += htmlEscape(g_cfg.wifiSsid);
    html += F("' placeholder='Enter 2.4 GHz Wi-Fi name'>"
              "<label for='pass'>Wi-Fi Password</label>"
              "<input id='pass' name='pass' type='password' placeholder='Leave blank for open Wi-Fi'>"
              "<label for='api_base'>Backend URL</label>"
              "<input id='api_base' name='api_base' required value='");
    html += htmlEscape(g_cfg.apiBase);
    html += F("' placeholder='https://setu-8vh9.onrender.com'>"
              "<label for='dev_key'>Device Key (Optional)</label>"
              "<input id='dev_key' name='dev_key' type='password' placeholder='Leave blank to keep existing key'>"
              "<button type='submit'>Save &amp; Connect</button>"
              "</form></div></body></html>");
    g_webServer.send(200, "text/html", html);
}

void handleApSave() {
    String ssid = g_webServer.arg("ssid");
    String pass = g_webServer.arg("pass");
    String api  = normalizeApiBase(g_webServer.arg("api_base"));
    String key  = g_webServer.arg("dev_key");

    ssid.trim();
    key.trim();
    if (api.length() == 0) {
        api = DEFAULT_API_BASE_URL;
    }

    if (ssid.length() == 0) {
        g_webServer.send(400, "text/html",
                         F("<html><body><h3>Wi-Fi SSID cannot be empty.</h3><a href='/'>Go Back</a></body></html>"));
        return;
    }

    g_cfg.wifiSsid = ssid;
    g_cfg.wifiPass = pass;
    g_cfg.apiBase  = api;
    saveStringPref("wifi_ssid", ssid);
    saveStringPref("wifi_pass", pass);
    saveStringPref("api_base", api);

    if (key.length() > 0) {
        g_cfg.deviceKey = key;
        saveStringPref("device_key", key);
    }
    g_wsNeedsReinit = true;

    String resp;
    resp.reserve(512);
    resp += F("<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
              "<title>Saved</title><style>body{font-family:system-ui,sans-serif;max-width:420px;margin:32px auto;padding:0 16px}</style></head><body>"
              "<h3>Settings Saved</h3><p>Connecting to Wi-Fi <b>");
    resp += htmlEscape(ssid);
    resp += F("</b> and WebSocket cloud <b>");
    resp += htmlEscape(api);
    resp += F("</b>.</p><p>Device ID: <code>");
    resp += htmlEscape(buildDeviceId());
    resp += F("</code></p><p>Register or assign this Device ID in the Setu Admin Dashboard.</p></body></html>");
    g_webServer.send(200, "text/html", resp);

    Serial.printf("# [AP] Saved Wi-Fi '%s' & API '%s' via 192.168.4.1; connecting...\n", ssid.c_str(), api.c_str());
    g_pendingWifiApplyAtMs = millis() + 800;
}

void handleApStatus() {
    JsonDocument doc;
    doc["device_id"] = buildDeviceId();
    doc["mac_address"] = g_hardwareMac;
    doc["firmware_version"] = FIRMWARE_VERSION;
    doc["wifi_ssid"] = g_cfg.wifiSsid;
    doc["wifi_connected"] = (WiFi.status() == WL_CONNECTED);
    doc["ws_connected"] = g_wsConnected;
    doc["assigned"] = g_assigned;
    doc["farmer_id"] = g_assignedFarmerId;
    doc["shed_id"] = g_cfg.shedId;
    doc["api_base"] = g_cfg.apiBase;

    String out;
    serializeJson(doc, out);
    g_webServer.send(200, "application/json", out);
}

void handleApNotFound() {
    g_webServer.sendHeader("Location", "http://192.168.4.1/", true);
    g_webServer.send(302, "text/plain", "");
}

void startSoftApPortal(bool apOnly) {
    if (!g_apActive) {
        WiFi.mode(apOnly ? WIFI_AP : WIFI_AP_STA);
        WiFi.softAP(SOFTAP_SSID);
        delay(50);
        WiFi.softAPConfig(IPAddress(192, 168, 4, 1), IPAddress(192, 168, 4, 1), IPAddress(255, 255, 255, 0));

        if (!g_webServerStarted) {
            g_webServer.on("/", HTTP_GET, handleApRoot);
            g_webServer.on("/save", HTTP_POST, handleApSave);
            g_webServer.on("/status", HTTP_GET, handleApStatus);
            g_webServer.onNotFound(handleApNotFound);
            g_webServer.begin();
            g_webServerStarted = true;
        }
        g_apActive = true;
        Serial.printf("# [AP] SoftAP '%s' started -> open http://%s (or use USB Serial SET_WIFI)\n",
                      SOFTAP_SSID, WiFi.softAPIP().toString().c_str());
    }
}

void stopSoftApPortal() {
    if (!g_apActive) {
        return;
    }
    if (g_webServerStarted) {
        g_webServer.stop();
        g_webServerStarted = false;
    }
    WiFi.softAPdisconnect(true);
    g_apActive = false;
    Serial.println(F("# [AP] SoftAP stopped."));
}

// ============================================================================
// Channel 2B: Non-Blocking Wi-Fi + Direct Cloud WebSocket Push
// ============================================================================

void triggerWifiReconnect() {
    if (isPlaceholderValue(g_cfg.wifiSsid)) {
        return;
    }
    WiFi.mode(g_apActive ? WIFI_AP_STA : WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.disconnect(false);
    WiFi.begin(g_cfg.wifiSsid.c_str(), g_cfg.wifiPass.c_str());
    g_lastWifiAttemptMs = millis();
    Serial.printf("# [WIFI] Connecting to '%s'...\n", g_cfg.wifiSsid.c_str());
}

void disconnectWebSocket() {
    if (g_wsInitialized || g_wsConnected) {
        g_ws.disconnect();
        g_wsConnected = false;
        g_wsInitialized = false;
    }
}

void sendWsOnlinePacket() {
    JsonDocument doc;
    doc["type"] = "ONLINE";
    doc["device_id"] = buildDeviceId();
    doc["mac_address"] = g_hardwareMac;
    doc["firmware_version"] = FIRMWARE_VERSION;
    doc["ip_address"] = WiFi.localIP().toString();
    doc["device_key"] = g_cfg.deviceKey;

    String out;
    serializeJson(doc, out);
    g_ws.sendTXT(out);
    Serial.printf("# [WS] Sent ONLINE packet (device_id=%s, mac=%s, ip=%s)\n",
                  buildDeviceId().c_str(), g_hardwareMac.c_str(), WiFi.localIP().toString().c_str());
}

void sendWsAck(
    const char* cmdId,
    const char* cmdName,
    bool ok,
    const char* statusStr,
    bool interlockTriggered,
    const char* errorMessage = nullptr
) {
    if (!g_wsConnected) {
        return;
    }
    JsonDocument doc;
    doc["type"] = "ACK";
    if (cmdId != nullptr && cmdId[0] != '\0') {
        doc["cmd_id"] = cmdId;
    }
    if (cmdName != nullptr && cmdName[0] != '\0') {
        doc["cmd"] = cmdName;
    }
    doc["device_id"] = buildDeviceId();
    doc["mac_address"] = g_hardwareMac;
    if (g_assignedFarmerId.length() > 0) {
        doc["farmer_id"] = g_assignedFarmerId;
    }
    if (g_cfg.shedId.length() > 0) {
        doc["shed_id"] = g_cfg.shedId;
    }
    doc["ok"] = ok;
    doc["status"] = statusStr;
    doc["interlock_triggered"] = interlockTriggered;
    if (errorMessage != nullptr && errorMessage[0] != '\0') {
        doc["error_message"] = errorMessage;
    }
    JsonObject act = doc["actuators"].to<JsonObject>();
    populateActuatorsJson(act);

    String out;
    serializeJson(doc, out);
    g_ws.sendTXT(out);
}

void applyCloudSyncOrAssignment(const JsonDocument& doc, const char* msgType, const char* cmdId) {
    if (doc["assigned"].is<bool>() && !doc["assigned"].as<bool>()) {
        clearCloudAssignment("cloud_unassigned", "# [CLOUD] Online & Unassigned -> waiting for Admin Dashboard assignment");
        if (cmdId != nullptr && cmdId[0] != '\0') {
            sendWsAck(cmdId, msgType, true, "APPLIED", false);
        }
        return;
    }

    String farmerId = doc["farmer_id"] | "";
    String shedId   = doc["shed_id"] | "";
    farmerId.trim();
    shedId.trim();

    if (farmerId.length() == 0) {
        Serial.printf("# [CLOUD] Ignoring %s without farmer_id\n", msgType);
        if (cmdId != nullptr && cmdId[0] != '\0') {
            sendWsAck(cmdId, msgType, false, "REJECTED", false, "missing_farmer_id");
        }
        return;
    }

    g_assigned = true;
    g_assignedFarmerId = farmerId;
    g_cfg.shedId = shedId;
    persistAssignmentHints(farmerId, shedId);

    g_testStep = 0;
    JsonObjectConst src = doc["actuators"].is<JsonObjectConst>()
        ? doc["actuators"].as<JsonObjectConst>()
        : doc.as<JsonObjectConst>();
    ActuatorState next = extractActuatorStateFromJson(src, g_actuators);
    bool interlock = false;
    applyActuatorState(next, "cloud_sync", &interlock);

    Serial.printf("# [CLOUD] %s -> farmer=%s shed=%s (cooler=%d fan=%d heater=%d light=%d pwm=%d%%)\n",
                  msgType,
                  g_assignedFarmerId.c_str(),
                  g_cfg.shedId.length() > 0 ? g_cfg.shedId.c_str() : "-",
                  g_actuators.cooler ? 1 : 0,
                  g_actuators.fan ? 1 : 0,
                  g_actuators.heater ? 1 : 0,
                  g_actuators.light ? 1 : 0,
                  g_actuators.lightBrightness);

    if (cmdId != nullptr && cmdId[0] != '\0') {
        sendWsAck(cmdId, msgType, true, "APPLIED", interlock);
    }
    emitAck(msgType, true, interlock, nullptr, cmdId);
}

void handleWsTextMessage(const uint8_t* payload, size_t length) {
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, payload, length);
    if (err) {
        Serial.printf("# [WS] Invalid JSON frame: %s\n", err.c_str());
        return;
    }

    String msgType = doc["type"] | (doc["cmd"] | "");
    msgType.trim();
    msgType.toUpperCase();
    const char* cmdId = doc["cmd_id"] | "";

    if (msgType == "REGISTERED") {
        const bool assigned = doc["assigned"] | false;
        if (!assigned) {
            clearCloudAssignment("cloud_unassigned", "# [CLOUD] Online & Unassigned -> waiting for Admin Dashboard assignment");
            if (cmdId != nullptr && cmdId[0] != '\0') {
                sendWsAck(cmdId, "REGISTERED", true, "APPLIED", false);
            }
        } else {
            applyCloudSyncOrAssignment(doc, "REGISTERED", cmdId);
        }
        return;
    }

    if (msgType == "SYNC_STATE" || msgType == "ASSIGNED") {
        applyCloudSyncOrAssignment(doc, msgType.c_str(), cmdId);
        return;
    }

    if (msgType == "UNASSIGNED") {
        g_testStep = 0;
        clearCloudAssignment("cloud_unassigned", "# [CLOUD] Unassigned by server -> all actuators forced OFF");
        if (cmdId != nullptr && cmdId[0] != '\0') {
            sendWsAck(cmdId, "UNASSIGNED", true, "APPLIED", false);
        }
        emitAck("UNASSIGNED", true, false, nullptr, cmdId);
        return;
    }

    if (msgType == "SET_STATE" || msgType == "SET_ACTUATOR" || msgType == "ALL_OFF") {
        String cmdFarmerId = doc["farmer_id"] | "";
        cmdFarmerId.trim();

        // Strict ownership enforcement: reject commands when unassigned or farmer_id mismatches.
        if (!g_assigned || g_assignedFarmerId.length() == 0 || cmdFarmerId != g_assignedFarmerId) {
            Serial.printf("# [SECURITY] Rejected cloud %s (assigned=%d, expected_farmer='%s', got_farmer='%s')\n",
                          msgType.c_str(), g_assigned ? 1 : 0, g_assignedFarmerId.c_str(), cmdFarmerId.c_str());
            sendWsAck(cmdId, msgType.c_str(), false, "REJECTED", false, "unassigned_or_farmer_mismatch");
            return;
        }

        g_testStep = 0;
        if (msgType == "SET_STATE") {
            JsonObjectConst src = doc["actuators"].is<JsonObjectConst>()
                ? doc["actuators"].as<JsonObjectConst>()
                : doc.as<JsonObjectConst>();
            ActuatorState next = extractActuatorStateFromJson(src, g_actuators);
            bool interlock = false;
            applyActuatorState(next, "cloud_ws", &interlock);
            sendWsAck(cmdId, "SET_STATE", true, "APPLIED", interlock);
            emitAck("WS_SET_STATE", true, interlock, nullptr, cmdId);
        } else if (msgType == "SET_ACTUATOR") {
            String actuator = doc["actuator"] | "";
            bool state = doc["state"] | false;
            bool hasVal = doc["value"].is<int>() || doc["value"].is<float>();
            int value = hasVal ? static_cast<int>(roundf(doc["value"].as<float>())) : 0;

            bool interlock = false;
            bool ok = setSingleActuator(actuator, state, value, hasVal, "cloud_ws", &interlock);
            sendWsAck(cmdId, "SET_ACTUATOR", ok, ok ? "APPLIED" : "REJECTED", interlock, ok ? nullptr : "unknown_actuator");
            emitAck("WS_SET_ACTUATOR", ok, interlock, ok ? nullptr : "unknown_actuator", cmdId);
        } else {
            ActuatorState offState;
            applyActuatorState(offState, "cloud_ws");
            sendWsAck(cmdId, "ALL_OFF", true, "APPLIED", false);
            emitAck("WS_ALL_OFF", true, false, nullptr, cmdId);
        }
        return;
    }

    if (msgType == "REBOOT") {
        Serial.println(F("# [CLOUD] Reboot command received -> sending ACK and restarting..."));
        sendWsAck(cmdId, "REBOOT", true, "APPLIED", false);
        emitAck("REBOOT", true, false, nullptr, cmdId);
        g_ws.loop();
        delay(150);
        Serial.flush();
        ESP.restart();
    }
}

void onWebSocketEvent(WStype_t type, uint8_t* payload, size_t length) {
    switch (type) {
        case WStype_DISCONNECTED:
            if (g_wsConnected) {
                Serial.println(F("# [WS] Disconnected from cloud WebSocket; waiting for auto-reconnect."));
            }
            g_wsConnected = false;
            g_wsFirstTelemSent = false;
            break;

        case WStype_CONNECTED:
            g_wsConnected = true;
            g_wsFirstTelemSent = false;
            Serial.printf("# [WS] Connected to %s\n", g_ws.getUrl().c_str());
            sendWsOnlinePacket();
            break;

        case WStype_TEXT:
            handleWsTextMessage(payload, length);
            break;

        case WStype_ERROR:
            g_wsConnected = false;
            Serial.println(F("# [WS] WebSocket transport error."));
            break;

        default:
            break;
    }
}

void connectWebSocket() {
    bool useSsl = true;
    String host;
    uint16_t port = 443;
    String wsPath;
    if (!parseWsEndpoint(g_cfg.apiBase, useSsl, host, port, wsPath)) {
        Serial.println(F("# [WS] Invalid API base URL; WebSocket disabled until SET_API is valid."));
        return;
    }

    String extraHdrs;
    if (g_cfg.deviceKey.length() > 0) {
        extraHdrs = "X-Device-Key: " + g_cfg.deviceKey;
    }
    g_ws.setExtraHeaders(extraHdrs.c_str());
    g_ws.onEvent(onWebSocketEvent);
    g_ws.setReconnectInterval(WS_RECONNECT_INTERVAL_MS);
    g_ws.enableHeartbeat(WS_HEARTBEAT_PING_MS, WS_HEARTBEAT_TIMEOUT_MS, WS_HEARTBEAT_FAIL_COUNT);

    if (useSsl) {
        g_ws.beginSSL(host.c_str(), port, wsPath.c_str(), "", "arduino");
    } else {
        g_ws.begin(host.c_str(), port, wsPath.c_str(), "arduino");
    }

    g_wsInitialized = true;
    g_wsNeedsReinit = false;
    Serial.printf("# [WS] Connecting via %s://%s:%u%s\n",
                  useSsl ? "wss" : "ws", host.c_str(), port, wsPath.c_str());
}

void maintainWifi() {
    if (g_pendingWifiApplyAtMs != 0 && static_cast<int32_t>(millis() - g_pendingWifiApplyAtMs) >= 0) {
        g_pendingWifiApplyAtMs = 0;
        stopSoftApPortal();
        triggerWifiReconnect();
    }

    if (g_apActive) {
        g_webServer.handleClient();
    }

    if (isPlaceholderValue(g_cfg.wifiSsid)) {
        if (!g_apActive) {
            startSoftApPortal(true);
        }
        return;
    }

    const bool connected = (WiFi.status() == WL_CONNECTED);
    if (connected && !g_wifiConnectedPrev) {
        g_wifiConnectedPrev = true;
        g_wifiDisconnectedSinceMs = 0;
        if (g_apActive) {
            stopSoftApPortal();
            WiFi.mode(WIFI_STA);
        }
        Serial.printf("# [WIFI] Connected! IP=%s RSSI=%d dBm\n",
                      WiFi.localIP().toString().c_str(), WiFi.RSSI());
    } else if (!connected) {
        if (g_wifiConnectedPrev) {
            g_wifiConnectedPrev = false;
            g_wifiDisconnectedSinceMs = millis();
            disconnectWebSocket();
            Serial.println(F("# [WIFI] Disconnected; continuing USB Serial operation."));
        } else if (g_wifiDisconnectedSinceMs == 0) {
            g_wifiDisconnectedSinceMs = millis();
        }

        const uint32_t now = millis();
        if (!g_apActive && (now - g_wifiDisconnectedSinceMs >= SOFTAP_FALLBACK_DELAY_MS)) {
            startSoftApPortal(false);
        }

        const uint32_t retryInterval = g_apActive ? SOFTAP_FALLBACK_DELAY_MS : WIFI_RETRY_INTERVAL_MS;
        if (now - g_lastWifiAttemptMs >= retryInterval) {
            triggerWifiReconnect();
        }
    }
}

void maintainCloudWebSocket() {
    if (WiFi.status() != WL_CONNECTED) {
        disconnectWebSocket();
        return;
    }
    if (g_wsNeedsReinit) {
        disconnectWebSocket();
    }
    if (!g_wsInitialized) {
        connectWebSocket();
    }
    if (g_wsInitialized) {
        g_ws.loop();
    }
}

void maybeEmitWsTelemetry() {
    if (!g_wsConnected || !g_assigned || !g_sensors.sensorsConnected) {
        return;
    }

    const float temp = constrain(roundf(g_sensors.temperature * 10.0f) / 10.0f, 0.0f, 60.0f);
    const float hum  = constrain(roundf(g_sensors.humidity * 10.0f) / 10.0f, 0.0f, 100.0f);
    const float aqi  = constrain(roundf(g_sensors.airQuality * 10.0f) / 10.0f, 0.0f, 100.0f);
    const float lux  = constrain(roundf(g_sensors.lightLux * 10.0f) / 10.0f, 0.0f, 500.0f);

    const bool readingChanged = !g_wsFirstTelemSent ||
                                isnan(g_lastWsTemp) || fabsf(temp - g_lastWsTemp) >= 0.2f ||
                                isnan(g_lastWsHum)  || fabsf(hum - g_lastWsHum)   >= 0.5f ||
                                isnan(g_lastWsAqi)  || fabsf(aqi - g_lastWsAqi)   >= 1.0f ||
                                isnan(g_lastWsLux)  || fabsf(lux - g_lastWsLux)   >= 2.0f;

    const uint32_t now = millis();
    if (g_wsFirstTelemSent && ((now - g_lastWsTelemMs) < WS_TELEM_MIN_INTERVAL_MS || !readingChanged)) {
        return;
    }

    JsonDocument doc;
    doc["type"] = "TELEMETRY";
    doc["device_id"] = buildDeviceId();
    doc["mac_address"] = g_hardwareMac;
    doc["farmer_id"] = g_assignedFarmerId;
    if (g_cfg.shedId.length() > 0) {
        doc["shed_id"] = g_cfg.shedId;
    }
    doc["temperature"] = temp;
    doc["humidity"] = hum;
    doc["air_quality"] = aqi;
    doc["light_lux"] = lux;
    doc["sensors_connected"] = true;
    doc["sequence_number"] = g_seqNum;
    doc["firmware_version"] = FIRMWARE_VERSION;
    doc["schema_version"] = SCHEMA_VERSION;
    doc["quality_status"] = "GOOD";
    JsonObject act = doc["actuators"].to<JsonObject>();
    populateActuatorsJson(act);

    String out;
    serializeJson(doc, out);
    if (g_ws.sendTXT(out)) {
        g_wsFirstTelemSent = true;
        g_lastWsTelemMs = now;
        g_lastWsTemp = temp;
        g_lastWsHum = hum;
        g_lastWsAqi = aqi;
        g_lastWsLux = lux;
    }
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
    } else if (g_apActive && WiFi.status() != WL_CONNECTED) {
        periodMs = 500;
        onMs = 250;
    } else if (g_wsConnected && g_assigned) {
        periodMs = 1000;
        onMs = 920;
    } else if (g_wsConnected) {
        periodMs = 1000;
        onMs = 500;
    } else if (WiFi.status() == WL_CONNECTED) {
        periodMs = 1000;
        onMs = 200;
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
    initHardwareIdentity();
    loadConfigFromNvs();
    initHardwarePins();

    Serial.begin(SERIAL_BAUD_RATE);
    delay(100);
    Serial.printf("\n# Setu / SeriCare ESP32 Firmware v%s booted (device=%s, mac=%s, active_low=%d)\n",
                  FIRMWARE_VERSION, buildDeviceId().c_str(), g_hardwareMac.c_str(), g_cfg.relayActiveLow ? 1 : 0);
    Serial.println(F("# Channel 1: USB Serial (115200 baud) ready. Type HELP for commands."));

    initSensors();
    pollSensors();

    if (!isPlaceholderValue(g_cfg.wifiSsid)) {
        triggerWifiReconnect();
    } else {
        Serial.println(F("# Channel 2: Wi-Fi unconfigured -> starting SoftAP setup ('Setu-ESP32-Setup' at http://192.168.4.1)."));
        startSoftApPortal(true);
    }

    emitSerialTelemetry();
}

void loop() {
    pollSerialCommands();
    updateSelfTest();
    maintainWifi();
    maintainCloudWebSocket();
    updateStatusLed();

    const uint32_t now = millis();

    if (now - g_lastSensorMs >= SENSOR_POLL_INTERVAL_MS) {
        g_lastSensorMs = now;
        pollSensors();
        maybeEmitWsTelemetry();
    }

    if (now - g_lastSerialTelemMs >= SERIAL_TELEM_INTERVAL_MS) {
        g_lastSerialTelemMs = now;
        emitSerialTelemetry();
    }
}
