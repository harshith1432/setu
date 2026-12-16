// Runs the control rules on a PC, without an ESP32.
//   MSVC:  cl /EHsc /I include test\host\test_control_logic.cpp
//   gcc:   g++ -I include test/host/test_control_logic.cpp -o test_control_logic
#include "control_logic.h"

#include <stdio.h>

using namespace setu;

static int g_failed = 0;
static int g_checks = 0;

static void check(bool ok, const char* what) {
    ++g_checks;
    if (!ok) {
        ++g_failed;
        printf("FAIL: %s\n", what);
    }
}

static bool near(float a, float b, float tol) { return fabsf(a - b) <= tol; }

static const Targets T = {26.0f, 75.0f, 80.0f, 20.0f};

static ControlInputs air(float temp, float hum = 70.0f, float aqi = 95.0f, float lux = 20.0f) {
    ControlInputs in;
    in.tempHumOk = in.airOk = in.lightOk = true;
    in.temperature = temp;
    in.humidity = hum;
    in.airQuality = aqi;
    in.lightLux = lux;
    return in;
}

static void testDerivedValues() {
    check(near(dewPointC(25, 60), 16.7f, 0.2f), "dew point 25C/60%");
    check(near(vpdKpa(25, 60), 1.27f, 0.03f), "VPD 25C/60%");
    check(near(absoluteHumidityGm3(25, 60), 13.8f, 0.2f), "absolute humidity 25C/60%");
    check(near(heatIndexC(32, 70), 40.4f, 1.0f), "heat index 32C/70%");
    check(near(heatIndexC(20, 50), 19.4f, 1.0f), "heat index in cool air stays near air temperature");
    check(near(airQualityIndex(10, 10), 100, 0.1f), "clean air = 100");
    check(airQualityIndex(3, 10) < 55, "gas lowers the index");
    check(airQualityIndex(0.5f, 10) == 0, "index never goes negative");
    const float mvAt10Lux = 3300.0f * 10000 / (10000 + 15000);
    check(near(ldrLux(mvAt10Lux, 3300, 10000, 15000, 0.7f, 1, 500), 10, 0.1f), "LDR reads 10 lux at R10");
    check(ldrLux(0, 3300, 10000, 15000, 0.7f, 1, 500) == 0, "dark LDR = 0 lux");
}

static void testTemperature() {
    AutoController c;
    Outputs o = c.update(air(27), T, Outputs(), 0);
    check(o.cooler && o.fan && !o.heater, "too hot: cooler + pump + fan on");
    o = c.update(air(26.3f), T, o, 20000);
    check(o.cooler, "keeps cooling until near the target");
    o = c.update(air(26.1f), T, o, 40000);
    check(!o.cooler && !o.fan, "target reached: cooler and fan off");
    o = c.update(air(25.0f), T, o, 60000);
    check(o.heater && !o.cooler, "too cold: heater on");
    o = c.update(air(25.9f), T, o, 80000);
    check(!o.heater, "warm enough: heater off");
    o = c.update(air(26.4f), T, o, 100000);
    check(!o.heater && !o.cooler, "inside the band: nothing runs");
}

static void testSwitchingLimits() {
    AutoController c;
    Outputs o = c.update(air(27), T, Outputs(), 0);
    o = c.update(air(26), T, o, 2500);
    check(o.cooler, "relay holds its state for 10 s");
    o = c.update(air(26), T, o, 10000);
    check(!o.cooler, "and may switch afterwards");

    o = c.update(air(27), T, Outputs(), 0xFFFFFF00u);
    o = c.update(air(26), T, o, 0x00002800u);
    check(!o.cooler, "timer survives millis() rollover");

    AutoController c2;
    o = c2.update(air(27), T, Outputs(), 0);
    Targets warmer = T;
    warmer.temperature = 30;
    c2.reset();
    o = c2.update(air(27), warmer, o, 1000);
    check(o.heater && !o.cooler, "a new threshold acts at once");
}

static void testSensorLoss() {
    AutoController c;
    Outputs o = c.update(air(20), T, Outputs(), 0);
    check(o.heater, "heater on before sensor loss");
    ControlInputs lost = air(20);
    lost.tempHumOk = false;
    o = c.update(lost, T, o, 1000);
    check(!o.heater && !o.cooler, "temperature sensor lost: heater off immediately");
    lost.airOk = lost.lightOk = false;
    Outputs lit;
    lit.lightBrightness = 40;
    o = c.update(lost, T, lit, 60000);
    check(o.lightBrightness == 40, "light sensor lost: light stays as it is");
}

static void testVentilation() {
    AutoController c;
    Outputs o = c.update(air(26, 70, 79), T, Outputs(), 0);
    check(o.fan && !o.cooler, "bad air: fan only");
    o = c.update(air(26, 70, 82), T, o, 20000);
    check(o.fan, "ventilates a little past the threshold");
    o = c.update(air(26, 70, 85), T, o, 40000);
    check(!o.fan, "air clean: fan off");
    o = c.update(air(26, 82, 95), T, o, 60000);
    check(o.fan, "too humid: fan on");
    o = c.update(air(26, 74, 95), T, o, 80000);
    check(!o.fan, "humidity back at target: fan off");
    Targets strict = T;
    strict.airQuality = 100;
    Outputs fanOn;
    fanOn.fan = true;
    o = c.update(air(26, 70, 100), strict, fanOn, 100000);
    check(!o.fan, "a threshold of 100 can still be satisfied");
}

// Simulates a room where the LDR sees daylight plus our own bulb.
static void testLight(float daylight, float luxPerPct, const char* name, bool expectOff) {
    AutoController c;
    Outputs o;
    o.fan = false;
    int switches = 0;
    int lastPct = 0;
    float lux = 0;
    for (int i = 0; i < 200; ++i) {
        lux = daylight + o.lightBrightness * luxPerPct;
        Outputs n = c.update(air(26, 70, 95, lux), T, o, static_cast<uint32_t>(i) * 2500u);
        if (i >= 60 && (n.lightBrightness != lastPct)) {
            ++switches;
        }
        lastPct = n.lightBrightness;
        o = n;
    }
    printf("  light %-28s -> %3d%%, %.0f lux\n", name, o.lightBrightness, lux);
    check(switches == 0, name);
    check(expectOff == (o.lightBrightness == 0), name);
    const bool reachable = daylight + 100 * luxPerPct >= 18 && daylight + LIGHT_MIN_PCT * luxPerPct <= 22;
    if (!expectOff && reachable) {
        check(lux >= 18 && lux <= 22, name);
    }
}

static void testSunrise() {
    AutoController c;
    Outputs o;
    bool wasOn = false;
    for (int i = 0; i < 400; ++i) {
        const float daylight = i * 0.2f;
        o = c.update(air(26, 70, 95, daylight + o.lightBrightness * 0.5f), T, o, static_cast<uint32_t>(i) * 2500u);
        wasOn = wasOn || o.lightBrightness > 0;
    }
    check(wasOn, "light on while dark");
    check(o.lightBrightness == 0, "light off once daylight is enough");
}

// Relay light (LIGHT_MODE RELAY): only 0 % or 100 %, and no flicker.
static void testLightRelay(float daylight, float bulbLux, const char* name, bool expectOn) {
    AutoController c;
    c.setOnOffLight(true);
    Outputs o;
    int switches = 0;
    bool onlyFull = true;
    for (int i = 0; i < 200; ++i) {
        const float lux = daylight + (o.lightBrightness > 0 ? bulbLux : 0.0f);
        Outputs n = c.update(air(26, 70, 95, lux), T, o, static_cast<uint32_t>(i) * 2500u);
        onlyFull = onlyFull && (n.lightBrightness == 0 || n.lightBrightness == 100);
        if (i >= 10 && n.lightBrightness != o.lightBrightness) {
            ++switches;
        }
        o = n;
    }
    printf("  relay light %-22s -> %3d%%\n", name, o.lightBrightness);
    check(onlyFull, name);
    check(switches == 0, name);
    check(expectOn == (o.lightBrightness == 100), name);
}

static void testSunriseRelay() {
    AutoController c;
    c.setOnOffLight(true);
    Outputs o;
    bool wasOn = false;
    int switches = 0;
    for (int i = 0; i < 400; ++i) {
        const float daylight = i * 0.2f;
        Outputs n = c.update(air(26, 70, 95, daylight + (o.lightBrightness > 0 ? 30.0f : 0.0f)), T, o, static_cast<uint32_t>(i) * 2500u);
        switches += (n.lightBrightness != o.lightBrightness) ? 1 : 0;
        o = n;
        wasOn = wasOn || o.lightBrightness > 0;
    }
    check(wasOn, "relay light on while dark");
    check(o.lightBrightness == 0, "relay light off once daylight is enough");
    check(switches == 2, "relay light switches once on, once off");
}

int main() {
    testDerivedValues();
    testTemperature();
    testSwitchingLimits();
    testSensorLoss();
    testVentilation();
    testLight(0, 0.5f, "normal bulb, dark room", false);
    testLight(0, 5.0f, "strong bulb, dark room", false);
    testLight(0, 20.0f, "very strong bulb, dark room", false);
    testLight(0, 0.0f, "LDR cannot see the bulb", false);
    testLight(12, 0.4f, "dusk", false);
    testLight(60, 0.5f, "daylight", true);
    testSunrise();
    testLightRelay(0, 30.0f, "dark room, bright bulb", true);
    testLightRelay(0, 5.0f, "dark room, weak bulb", true);
    testLightRelay(0, 0.0f, "LDR cannot see the bulb", true);
    testLightRelay(60, 30.0f, "daylight", false);
    testSunriseRelay();
    printf("%d checks, %d failed\n", g_checks, g_failed);
    return g_failed == 0 ? 0 : 1;
}
