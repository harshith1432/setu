#pragma once

// ============================================================================
// Sensor maths and automatic threshold control.
//
// This header has no Arduino dependency on purpose: test/host/test_control_logic.cpp
// compiles it on a normal PC, so every rule can be checked without a board.
// ============================================================================

#include <math.h>
#include <stdint.h>

namespace setu {

inline float clampf(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

// ----------------------------------------------------------------------------
// Values derived from temperature + humidity
// ----------------------------------------------------------------------------

// Saturation vapour pressure in kPa (Tetens).
inline float saturationVpKpa(float tempC) {
    return 0.6108f * expf((17.27f * tempC) / (tempC + 237.3f));
}

inline float dewPointC(float tempC, float rh) {
    const float g = logf(clampf(rh, 1.0f, 100.0f) / 100.0f) + (17.27f * tempC) / (tempC + 237.3f);
    return (237.3f * g) / (17.27f - g);
}

// Vapour pressure deficit in kPa: how strongly the air dries out leaves.
inline float vpdKpa(float tempC, float rh) {
    return saturationVpKpa(tempC) * (1.0f - clampf(rh, 0.0f, 100.0f) / 100.0f);
}

// Grams of water per cubic metre of air.
inline float absoluteHumidityGm3(float tempC, float rh) {
    const float vpPa = saturationVpKpa(tempC) * 1000.0f * clampf(rh, 0.0f, 100.0f) / 100.0f;
    return 2.16679f * vpPa / (tempC + 273.15f);
}

// "Feels like" temperature (NOAA / Rothfusz). Only meaningful in warm air.
inline float heatIndexC(float tempC, float rh) {
    const float t = tempC * 1.8f + 32.0f;
    float hi = 0.5f * (t + 61.0f + (t - 68.0f) * 1.2f + rh * 0.094f);
    if ((hi + t) / 2.0f >= 80.0f) {
        hi = -42.379f + 2.04901523f * t + 10.14333127f * rh - 0.22475541f * t * rh
             - 0.00683783f * t * t - 0.05481717f * rh * rh + 0.00122874f * t * t * rh
             + 0.00085282f * t * rh * rh - 0.00000199f * t * t * rh * rh;
    }
    return (hi - 32.0f) / 1.8f;
}

// ----------------------------------------------------------------------------
// MQ gas sensor and LDR conversions
// ----------------------------------------------------------------------------

// Sensor resistance relative to the module's load resistor. Lower = more gas.
inline float mqResistanceRatio(float aoMv, float supplyMv) {
    const float v = clampf(aoMv, 1.0f, supplyMv - 1.0f);
    return (supplyMv - v) / v;
}

// 100 = same as the clean-air baseline. This is an index, not a ppm value.
inline float airQualityIndex(float rs, float baseline) {
    if (rs <= 0.0f || baseline <= 0.0f) {
        return 100.0f;
    }
    return clampf(100.0f * (1.0f + log10f(rs / baseline)), 0.0f, 100.0f);
}

inline float ldrLux(float nodeMv, float supplyMv, float pulldownOhm, float r10Ohm, float gamma,
                    float scale, float maxLux) {
    if (nodeMv <= 1.0f) {
        return 0.0f;
    }
    const float v = clampf(nodeMv, 1.0f, supplyMv - 1.0f);
    const float r = pulldownOhm * (supplyMv - v) / v;
    return clampf(10.0f * powf(r10Ohm / r, 1.0f / gamma) * scale, 0.0f, maxLux);
}

// ----------------------------------------------------------------------------
// Automatic control
// ----------------------------------------------------------------------------

struct Targets {
    float temperature;  // deg C
    float humidity;     // %RH
    float airQuality;   // index 0..100, higher is cleaner
    float lightLux;
};

struct ControlInputs {
    bool tempHumOk = false;
    float temperature = 0.0f;
    float humidity = 0.0f;
    bool airOk = false;
    float airQuality = 0.0f;
    bool lightOk = false;
    float lightLux = 0.0f;
};

struct Outputs {
    bool cooler = false;  // cooling: water pump on, and the fan runs with it
    bool fan = false;
    bool heater = false;
    int lightBrightness = 0;  // 0..100 %, 0 = off
};

constexpr float TEMP_ON_BAND_C = 0.5f;      // start cooling/heating this far from the target
constexpr float TEMP_OFF_BAND_C = 0.2f;     // stop again this close to the target
constexpr float HUMIDITY_ON_BAND = 5.0f;    // ventilate when this much too humid
constexpr float AIR_OFF_BAND = 4.0f;        // ventilate until this much better than the target
constexpr uint32_t MIN_SWITCH_MS = 10000;   // a relay keeps its state at least this long
constexpr int LIGHT_MIN_PCT = 5;
constexpr int LIGHT_MAX_STEP_PCT = 15;

class AutoController {
public:
    // Forget relay timers, so a new threshold or mode acts at once.
    void reset() {
        climateHeld_ = false;
        fanHeld_ = false;
        learning_ = false;
    }

    // true when the light hangs on a relay: it can only be fully on (100 %) or off.
    void setOnOffLight(bool onOff) {
        onOffLight_ = onOff;
        learning_ = false;
    }

    Outputs update(const ControlInputs& in, const Targets& t, const Outputs& now, uint32_t nowMs) {
        Outputs next = now;
        updateClimate(in, t, now, nowMs, next);
        updateFan(in, t, now, nowMs, next);
        updateLight(in, t, now, next);
        return next;
    }

private:
    uint32_t climateMs_ = 0;
    uint32_t fanMs_ = 0;
    bool climateHeld_ = false;
    bool fanHeld_ = false;
    bool learning_ = false;
    bool onOffLight_ = false;
    float ambientLux_ = 0.0f;
    float bulbLuxAtMin_ = 0.0f;  // light the LDR gets from our own bulb at LIGHT_MIN_PCT

    static bool held(bool active, uint32_t sinceMs, uint32_t nowMs) {
        return active && (nowMs - sinceMs) < MIN_SWITCH_MS;
    }

    void updateClimate(const ControlInputs& in, const Targets& t, const Outputs& now, uint32_t nowMs, Outputs& next) {
        // No trustworthy temperature: never heat or cool blindly, and never wait to stop.
        if (!in.tempHumOk) {
            next.cooler = false;
            next.heater = false;
            return;
        }
        const float error = in.temperature - t.temperature;
        const bool cooler = now.cooler ? (error > TEMP_OFF_BAND_C) : (error > TEMP_ON_BAND_C);
        const bool heater = now.heater ? (error < -TEMP_OFF_BAND_C) : (error < -TEMP_ON_BAND_C);
        if (cooler == now.cooler && heater == now.heater) {
            return;
        }
        if (held(climateHeld_, climateMs_, nowMs)) {
            return;
        }
        next.cooler = cooler;
        next.heater = heater && !cooler;
        climateMs_ = nowMs;
        climateHeld_ = true;
    }

    void updateFan(const ControlInputs& in, const Targets& t, const Outputs& now, uint32_t nowMs, Outputs& next) {
        bool want = next.cooler;  // the fan always runs together with the water pump
        if (in.tempHumOk) {
            want = want || in.humidity > t.humidity + (now.fan ? 0.0f : HUMIDITY_ON_BAND);
        }
        if (in.airOk) {
            const float stopAt = clampf(t.airQuality + AIR_OFF_BAND, 0.0f, 99.0f);
            want = want || (now.fan ? in.airQuality < stopAt : in.airQuality < t.airQuality);
        }
        if (want == now.fan) {
            return;
        }
        if (!next.cooler && held(fanHeld_, fanMs_, nowMs)) {
            return;
        }
        next.fan = want;
        fanMs_ = nowMs;
        fanHeld_ = true;
    }

    // Nudges the dimmer every poll until the LDR reads the target. The LDR also sees
    // our own bulb, so the bulb's share is measured when it first comes on; without
    // that, the bulb would switch itself off, go dark, and switch on again forever.
    void updateLight(const ControlInputs& in, const Targets& t, const Outputs& now, Outputs& next) {
        if (!in.lightOk) {
            return;
        }
        const float band = fmaxf(2.0f, t.lightLux * 0.1f);
        const float low = t.lightLux - band;
        const float high = t.lightLux + band;

        if (onOffLight_) {
            updateLightOnOff(in, now, low, high, next);
            return;
        }

        if (now.lightBrightness <= 0) {
            learning_ = false;
            if (in.lightLux < low) {
                ambientLux_ = in.lightLux;
                learning_ = true;
                next.lightBrightness = LIGHT_MIN_PCT;
            }
            return;
        }

        if (learning_) {
            learning_ = false;
            bulbLuxAtMin_ = fmaxf(0.0f, in.lightLux - ambientLux_);
        }

        if (in.lightLux >= low && in.lightLux <= high) {
            return;
        }

        const float error = t.lightLux - in.lightLux;
        const float luxPerPct = bulbLuxAtMin_ / LIGHT_MIN_PCT;
        float step = luxPerPct > 0.05f ? fabsf(error) / luxPerPct * 0.5f : 10.0f;
        const int stepPct = static_cast<int>(clampf(roundf(step), 1.0f, static_cast<float>(LIGHT_MAX_STEP_PCT)));

        if (error > 0.0f) {
            const int raised = now.lightBrightness + stepPct;
            next.lightBrightness = raised > 100 ? 100 : raised;
            return;
        }
        if (now.lightBrightness > LIGHT_MIN_PCT) {
            const int lowered = now.lightBrightness - stepPct;
            next.lightBrightness = lowered < LIGHT_MIN_PCT ? LIGHT_MIN_PCT : lowered;
            return;
        }
        // Already at minimum and still too bright: off, if the room stays bright enough without us.
        if (in.lightLux - bulbLuxAtMin_ >= t.lightLux) {
            next.lightBrightness = 0;
        }
    }

    // Relay light: ON when darker than the band, OFF once the room alone is brighter
    // than the band. The bulb's own share is measured on the first poll after it
    // switches on (kept in bulbLuxAtMin_), so it does not switch itself off.
    void updateLightOnOff(const ControlInputs& in, const Outputs& now, float low, float high, Outputs& next) {
        if (now.lightBrightness <= 0) {
            learning_ = false;
            if (in.lightLux < low) {
                ambientLux_ = in.lightLux;
                learning_ = true;
                next.lightBrightness = 100;
            }
            return;
        }
        if (learning_) {
            learning_ = false;
            bulbLuxAtMin_ = fmaxf(0.0f, in.lightLux - ambientLux_);
            return;
        }
        if (in.lightLux - bulbLuxAtMin_ > high) {
            next.lightBrightness = 0;
        }
    }
};

}  // namespace setu
