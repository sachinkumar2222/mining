#include <Arduino.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <esp_system.h>
#include <time.h>
#include <Wire.h>
#include <math.h>

// Select VL53L0X (0) or VL53L1X (1).
#define USE_VL53L1X 0
#if USE_VL53L1X
  #include <VL53L1X.h>
  VL53L1X heapSensor;
#else
  #include <VL53L0X.h>
  VL53L0X heapSensor;
#endif

// Match the receiver's DEVICE_TOKENS entry and LAN IP.
constexpr char WIFI_SSID[] = "DTS_Chennai_2.4_1st";
constexpr char WIFI_PASSWORD[] = "Chs2Pu?aL)8";
constexpr char API_BASE[] = "http://10.10.10.205:5002/api";
constexpr char DEVICE_ID[] = "ESP32_01";
constexpr char DEVICE_TOKEN[] = "n_I6_y2dRTzRFl0ZVbSigLx6UiieyHmArdxxaTnOvbs";
constexpr char ROOT_CA[] = "";  // Trusted PEM CA when using HTTPS.

constexpr uint8_t PIN_MOTOR1_IN3 = 13, PIN_MOTOR1_IN4 = 27;
constexpr uint8_t PIN_MOTOR2_IN3 = 32, PIN_MOTOR2_IN4 = 33;
constexpr uint8_t PIN_MOTOR3_IN1 = 18, PIN_MOTOR3_IN2 = 19;
constexpr uint8_t HEAP_RPWM_PIN = 25;
constexpr uint8_t HEAP_LPWM_PIN = 26;
constexpr uint32_t HEAP_PWM_FREQUENCY = 1000;
constexpr uint8_t HEAP_PWM_RESOLUTION = 8;
constexpr int DEFAULT_HEAP_ON_PWM_PERCENT = 20;
constexpr int DEFAULT_HEAP_STARTUP_PWM_PERCENT = 40;
constexpr uint32_t DEFAULT_HEAP_STARTUP_BOOST_MS = 1000;
constexpr uint32_t LOADING_PAUSE_MS = 3000;
constexpr uint32_t HEAP_LIMIT_PAUSE_MS = 5000;
constexpr float HEAP_LIMIT_HYSTERESIS_CM = 0.2f;
// Optional extractor tachometer. Set to a free input GPIO only when wired.
// -1 uses the dashboard's optional nominal RPM estimate instead.
constexpr int EXTRACTOR_TACH_PIN = -1;
constexpr uint16_t EXTRACTOR_PULSES_PER_REV = 1;
portMUX_TYPE tachLock = portMUX_INITIALIZER_UNLOCKED;
volatile uint32_t tachPulses = 0;
void IRAM_ATTR extractorPulse() {
  portENTER_CRITICAL_ISR(&tachLock);
  ++tachPulses;
  portEXIT_CRITICAL_ISR(&tachLock);
}
float extractorRpm = 0;
bool extractorRpmValid = false;
uint32_t lastTachAt = 0, lastTachPulses = 0;
void updateExtractorTach(uint32_t now) {
  if (EXTRACTOR_TACH_PIN < 0 || now - lastTachAt < 1000) return;
  portENTER_CRITICAL(&tachLock);
  uint32_t pulses = tachPulses;
  portEXIT_CRITICAL(&tachLock);
  extractorRpm = (uint32_t(pulses - lastTachPulses) * 60000.0f) /
                 ((now - lastTachAt) * EXTRACTOR_PULSES_PER_REV);
  extractorRpmValid = true;
  lastTachPulses = pulses;
  lastTachAt = now;
}
// INA219s stay on their existing bus; VL53 uses a second I2C bus.
constexpr uint8_t INA_SDA_PIN = 21, INA_SCL_PIN = 22;
constexpr uint8_t HEAP_SDA_PIN = 16, HEAP_SCL_PIN = 17;
TwoWire heapI2CBus(1);
constexpr uint8_t CHAIN_INA_ADDR = 0x44, LA_INA_ADDR = 0x41;
// Verify the shunt markings. R100 = 0.100 ohm.
constexpr float CHAIN_SHUNT_OHMS = 0.100f, LA_SHUNT_OHMS = 0.100f;
constexpr uint32_t INA_SAMPLE_MS = 50;
constexpr uint32_t TELEMETRY_INTERVAL_MS = 1000;
constexpr uint32_t COMMAND_POLL_INTERVAL_MS = 1000;

// Truck/chain motor current-triggered polarity reversal.
constexpr float MOTOR1_REVERSE_TRIP_A = 0.500f;
constexpr uint8_t MOTOR1_REVERSE_CONFIRM_SAMPLES = 3;  // INA samples are 50 ms apart.
constexpr uint32_t MOTOR1_REVERSE_DURATION_MS = 5000;
// Motor 2 on GPIO32/33 uses the opposite fixed polarity: IN3 HIGH, IN4 LOW.
constexpr bool DEFAULT_MOTOR2_REVERSE_POLARITY = true;
// Stone conveyor on GPIO18/19 runs with the opposite fixed polarity.
constexpr bool DEFAULT_MOTOR3_REVERSE_POLARITY = true;

// VL53 time-of-flight sensor on its own I2C bus (SDA=GPIO16, SCL=GPIO17).
constexpr uint32_t HEAP_SAMPLE_INTERVAL_MS = 40;
constexpr uint32_t HEAP_STALE_TIMEOUT_MS = 400;
constexpr uint32_t HEAP_INIT_RETRY_MS = 2000;
constexpr uint8_t HEAP_FILTER_SIZE = 5;
constexpr float HEAP_FILTER_ALPHA = 0.45f;
constexpr uint16_t HEAP_MIN_DISTANCE_MM = 0;
#if USE_VL53L1X
constexpr uint16_t HEAP_MAX_DISTANCE_MM = 1300;
#else
constexpr uint16_t HEAP_MAX_DISTANCE_MM = 2000;
#endif
constexpr float HEAP_MIN_HEIGHT_CM = 1.2f;
constexpr float HEAP_MAX_HEIGHT_CM = 9.0f;
// Measure sensor-face to empty heap/base distance and enter that value here.
// Leave 0 until calibrated; the page will report that calibration is required.
constexpr float HEAP_EMPTY_REFERENCE_DISTANCE_CM = 0.0f;
float heapEmptyReferenceCm = HEAP_EMPTY_REFERENCE_DISTANCE_CM;
float heapMinCm = HEAP_MIN_HEIGHT_CM, heapMaxCm = HEAP_MAX_HEIGHT_CM;

Preferences preferences;
uint16_t heapLastValidRawMm = 0;
portMUX_TYPE stateLock = portMUX_INITIALIZER_UNLOCKED;

struct InaReading {
  bool valid = false;
  float volts = 0;
  float amps = 0;
};

struct Telemetry {
  bool motor1;
  bool motor2;
  bool motor3;
  bool heapMotor;
  bool heapLimitPaused;
  float extractorRpm;
  bool extractorRpmValid;
  InaReading chainIna, laIna;
  float chainPeak, laPeak;
  bool heapEchoValid;
  bool heapHeightValid;
  bool heapCalibrated;
  float heapDistanceCm;
  float heapHeightCm;
  uint16_t heapRawMm;
};

String telemetryJson(const Telemetry &sample);
InaReading readIna(uint8_t address, float shuntOhms);
void addInaTelemetry(JsonArray readings, const char *id, const char *equipment,
                     const InaReading &sample, float peak);

Telemetry latest{};
InaReading chainIna, laIna;
float chainPeak = 0, laPeak = 0;
uint32_t lastInaSample = 0;
bool motor1 = false;
bool motor1NormalReverse = false;
bool motor1AutoReverseActive = false;
bool motor1TimedReverseActive = false;
bool motor1ThresholdWasHigh = false;
uint8_t motor1OverCurrentSamples = 0;
uint32_t motor1AutoReverseStartedAt = 0;
uint32_t lastMotor1CurrentSampleChecked = 0;
bool loadingPaused = false;
uint32_t loadingPausedAt = 0;
bool motor2 = false;
bool motor2ReversePolarity = DEFAULT_MOTOR2_REVERSE_POLARITY;
bool motor3 = false;
bool motor3ReversePolarity = DEFAULT_MOTOR3_REVERSE_POLARITY;
bool heapMotor = false;
bool heapRequested = false;
bool heapLimitPaused = false;
uint32_t heapLimitPausedAt = 0;
bool heapReversePolarity = false;
bool heapPwmReady = false;
int heapRunPwmPercent = DEFAULT_HEAP_ON_PWM_PERCENT;
int heapStartupPwmPercent = DEFAULT_HEAP_STARTUP_PWM_PERCENT;
uint32_t heapStartupBoostMs = DEFAULT_HEAP_STARTUP_BOOST_MS;
uint32_t heapMotorStartedAt = 0;
int heapPwmPercent = 0;
bool heapEchoValid = false;
bool heapHeightValid = false;
float heapDistanceCm = 0;
float heapHeightCm = 0;
uint32_t lastHeapSample = 0;
uint32_t lastHeapValidReading = 0;
uint32_t lastHeapInitAttempt = 0;
bool heapSensorOnline = false;
uint16_t heapSamplesMm[HEAP_FILTER_SIZE] = {};
uint8_t heapSampleIndex = 0;
uint8_t heapSampleCount = 0;
uint16_t heapRawDistanceMm = 0;
uint16_t heapMedianDistanceMm = 0;
float heapFilteredDistanceMm = 0.0f;
bool heapFilterInitialized = false;
unsigned long lastTelemetry = 0;
unsigned long lastCommandPoll = 0;
unsigned long lastWifiAttempt = 0;
unsigned long lastBackendIssueLogAt = 0;
bool wifiPreviouslyConnected = false;
uint64_t sequenceNumber = 0;
uint64_t sequenceBlockEnd = 0;
String lastExecutedCommand;

const char *resetReasonName(esp_reset_reason_t reason) {
  switch (reason) {
    case ESP_RST_POWERON: return "power-on";
    case ESP_RST_EXT: return "external reset";
    case ESP_RST_SW: return "software reset";
    case ESP_RST_PANIC: return "panic";
    case ESP_RST_INT_WDT: return "interrupt watchdog";
    case ESP_RST_TASK_WDT: return "task watchdog";
    case ESP_RST_WDT: return "watchdog";
    case ESP_RST_DEEPSLEEP: return "deep sleep";
    case ESP_RST_BROWNOUT: return "brownout";
    case ESP_RST_SDIO: return "SDIO";
    default: return "unknown";
  }
}

void logBackendIssue(const String &message) {
  unsigned long now = millis();
  if (lastBackendIssueLogAt && now - lastBackendIssueLogAt < 5000) return;
  lastBackendIssueLogAt = now;
  Serial.print("[BACKEND] ");
  Serial.println(message);
}

void logNetworkState(const char *operation, int errorCode) {
  static unsigned long lastNetworkLogAt = 0;
  const unsigned long now = millis();
  if (lastNetworkLogAt && now - lastNetworkLogAt < 5000) return;
  lastNetworkLogAt = now;
  Serial.printf("[NET] %s code=%d WiFi=%d RSSI=%d dBm IP=%s Gateway=%s\n",
                operation, errorCode, static_cast<int>(WiFi.status()), WiFi.RSSI(),
                WiFi.localIP().toString().c_str(),
                WiFi.gatewayIP().toString().c_str());
}

void setMotorPolarity(uint8_t input1, uint8_t input2, bool on, bool reverse) {
  if (!on) {
    // Both inputs LOW provides a break before changing direction.
    digitalWrite(input1, LOW);
    digitalWrite(input2, LOW);
    return;
  }
  digitalWrite(input1, reverse ? HIGH : LOW);
  digitalWrite(input2, reverse ? LOW : HIGH);
}

void setMotor(uint8_t input1, uint8_t input2, bool on) {
  setMotorPolarity(input1, input2, on, false);
}

void setMotor1(bool on) {
  portENTER_CRITICAL(&stateLock);
  loadingPaused = false;
  motor1 = on;
  if (!on) {
    motor1TimedReverseActive = false;
    motor1AutoReverseActive = false;
    motor1ThresholdWasHigh = false;
    motor1OverCurrentSamples = 0;
  } else if (!motor1TimedReverseActive) {
    motor1ThresholdWasHigh = false;
    motor1OverCurrentSamples = 0;
  }
  const bool reverse = motor1AutoReverseActive ? !motor1NormalReverse : motor1NormalReverse;
  setMotorPolarity(PIN_MOTOR1_IN3, PIN_MOTOR1_IN4, on, reverse);
  portEXIT_CRITICAL(&stateLock);
}

void writeHeapDuty(uint32_t duty) {
  ledcWrite(HEAP_RPWM_PIN, 0);
  ledcWrite(HEAP_LPWM_PIN, 0);
  if (duty) ledcWrite(heapReversePolarity ? HEAP_LPWM_PIN : HEAP_RPWM_PIN, duty);
}

bool writeHeapMotor(bool on) {
  // Drive only one BTS7960 PWM input; the other remains at zero.
  const uint32_t now = millis();
  if (on && !heapMotor) heapMotorStartedAt = now;
  if (!on) heapMotorStartedAt = 0;

  const bool applyOn = on && heapPwmReady;
  const bool inBoost = applyOn &&
      static_cast<uint32_t>(now - heapMotorStartedAt) < heapStartupBoostMs;
  const int targetPercent = !applyOn ? 0 :
      (inBoost ? heapStartupPwmPercent : heapRunPwmPercent);
  if (heapPwmReady) {
    const uint32_t duty = (targetPercent * 256UL) / 100UL;
    writeHeapDuty(duty);
  }
  heapPwmPercent = targetPercent;
  heapMotor = applyOn;
  return !on || applyOn;
}

void updateHeapMotorPwm() {
  portENTER_CRITICAL(&stateLock);
  if (heapMotor && heapPwmReady && heapStartupPwmPercent != heapRunPwmPercent &&
      heapPwmPercent == heapStartupPwmPercent && heapStartupBoostMs > 0 &&
      static_cast<uint32_t>(millis() - heapMotorStartedAt) >= heapStartupBoostMs) {
    const uint32_t duty = (heapRunPwmPercent * 256UL) / 100UL;
    writeHeapDuty(duty);
    heapPwmPercent = heapRunPwmPercent;
    Serial.printf("[HEAP] Startup boost complete; PWM reduced to %d%%.\n", heapRunPwmPercent);
  }
  portEXIT_CRITICAL(&stateLock);
}

bool heapInsideLimits() {
  return heapHeightValid && heapHeightCm > heapMinCm && heapHeightCm < heapMaxCm;
}

bool setAuxMotor(bool on) {
  bool applied = false;
  portENTER_CRITICAL(&stateLock);
  if (!on) {
    heapRequested = false;
    heapLimitPaused = false;
    applied = writeHeapMotor(false);
  } else if (heapPwmReady && heapInsideLimits() && !heapLimitPaused) {
    heapRequested = true;
    applied = writeHeapMotor(true);
  }
  portEXIT_CRITICAL(&stateLock);
  if (on && !applied) Serial.println("[HEAP] Start blocked: check calibration, sensor and height limits.");
  return applied;
}

void updateHeapLimits(uint32_t now) {
  bool paused = false, resumed = false;
  portENTER_CRITICAL(&stateLock);
  if (heapRequested && heapMotor && !heapInsideLimits()) {
    writeHeapMotor(false);
    heapLimitPaused = true;
    heapLimitPausedAt = now;
    paused = true;
  } else if (heapRequested && heapLimitPaused && now - heapLimitPausedAt >= HEAP_LIMIT_PAUSE_MS &&
             heapHeightValid && heapHeightCm > heapMinCm + HEAP_LIMIT_HYSTERESIS_CM &&
             heapHeightCm < heapMaxCm - HEAP_LIMIT_HYSTERESIS_CM) {
    heapLimitPaused = false;
    writeHeapMotor(true);
    resumed = true;
  }
  portEXIT_CRITICAL(&stateLock);
  if (paused) Serial.println("[HEAP] Paused at height limit or invalid sensor.");
  if (resumed) Serial.println("[HEAP] Resumed after five seconds inside limits.");
}

const char *pauseForLoading() {
  portENTER_CRITICAL(&stateLock);
  const uint32_t now = millis();
  const char *rejection = nullptr;
  if (loadingPaused) {
    rejection = "Chain is already paused.";
  } else if (!motor1) {
    rejection = "Chain is not running.";
  } else {
    setMotorPolarity(PIN_MOTOR1_IN3, PIN_MOTOR1_IN4, false, motor1NormalReverse);
    motor1 = false;
    motor1OverCurrentSamples = 0;
    loadingPaused = true;
    loadingPausedAt = now;
  }
  portEXIT_CRITICAL(&stateLock);
  return rejection;
}

void updateLoadingPause() {
  bool resumed = false;
  portENTER_CRITICAL(&stateLock);
  const uint32_t now = millis();
  if (loadingPaused && now - loadingPausedAt >= LOADING_PAUSE_MS) {
    loadingPaused = false;
    motor1 = true;
    const bool reverse = motor1AutoReverseActive ? !motor1NormalReverse : motor1NormalReverse;
    setMotorPolarity(PIN_MOTOR1_IN3, PIN_MOTOR1_IN4, true, reverse);
    resumed = true;
  }
  portEXIT_CRITICAL(&stateLock);
  if (resumed) Serial.println("[LOADING] Chain resumed.");
}

void setMotor2(bool on) {
  portENTER_CRITICAL(&stateLock);
  setMotorPolarity(PIN_MOTOR2_IN3, PIN_MOTOR2_IN4, on,
                   motor2ReversePolarity);
  motor2 = on;
  portEXIT_CRITICAL(&stateLock);
}

void processMotor1CurrentThreshold() {
  // Evaluate each fresh INA sample only once (sample interval: 50 ms).
  if (lastInaSample == 0 || lastInaSample == lastMotor1CurrentSampleChecked) return;
  lastMotor1CurrentSampleChecked = lastInaSample;

  if (!chainIna.valid) return;

  const float currentA = fabsf(chainIna.amps);
  bool tripped = false;
  portENTER_CRITICAL(&stateLock);
  const bool aboveThreshold = currentA > MOTOR1_REVERSE_TRIP_A;
  const bool crossedAboveThreshold = aboveThreshold && !motor1ThresholdWasHigh;
  motor1ThresholdWasHigh = aboveThreshold;

  if (!motor1 || loadingPaused || motor1TimedReverseActive) {
    motor1OverCurrentSamples = 0;
  } else if (aboveThreshold) {
    // A new event starts on the rising threshold crossing; confirm three samples.
    if (crossedAboveThreshold) motor1OverCurrentSamples = 0;
    if (motor1OverCurrentSamples < MOTOR1_REVERSE_CONFIRM_SAMPLES) {
      ++motor1OverCurrentSamples;
    }
    if (motor1OverCurrentSamples >= MOTOR1_REVERSE_CONFIRM_SAMPLES) {
      motor1AutoReverseActive = true;
      motor1TimedReverseActive = true;
      motor1AutoReverseStartedAt = millis();
      motor1OverCurrentSamples = 0;
      setMotorPolarity(PIN_MOTOR1_IN3, PIN_MOTOR1_IN4, true, !motor1NormalReverse);
      tripped = true;
    }
  } else {
    motor1OverCurrentSamples = 0;
  }
  portEXIT_CRITICAL(&stateLock);

  if (tripped) {
    Serial.printf("[MOTOR1] Current %.3f A exceeded %.3f A for %u samples; reverse polarity active for %lu ms.\n",
                  currentA, MOTOR1_REVERSE_TRIP_A,
                  MOTOR1_REVERSE_CONFIRM_SAMPLES,
                  static_cast<unsigned long>(MOTOR1_REVERSE_DURATION_MS));
  }
}

void updateMotor1TimedReverse() {
  bool returnedToNormal = false;
  portENTER_CRITICAL(&stateLock);
  if (motor1TimedReverseActive &&
      static_cast<uint32_t>(millis() - motor1AutoReverseStartedAt) >= MOTOR1_REVERSE_DURATION_MS) {
    motor1TimedReverseActive = false;
    motor1AutoReverseActive = false;
    if (motor1) {
      setMotorPolarity(PIN_MOTOR1_IN3, PIN_MOTOR1_IN4, !loadingPaused, motor1NormalReverse);
    }
    returnedToNormal = true;
  }
  portEXIT_CRITICAL(&stateLock);
  if (returnedToNormal) {
    Serial.println("[MOTOR1] Five-second reverse interval ended; normal polarity restored.");
  }
}

void setMotor3(bool on) {
  portENTER_CRITICAL(&stateLock);
  setMotorPolarity(PIN_MOTOR3_IN1, PIN_MOTOR3_IN2, on,
                   motor3ReversePolarity);
  motor3 = on;
  portEXIT_CRITICAL(&stateLock);
}

void applyRemoteConfig(JsonObjectConst config) {
  if (config.isNull()) return;
  const bool newMotor1Reverse = config["motor1_reverse"] | motor1NormalReverse;
  const bool newMotor2Reverse = config["motor2_reverse"] | motor2ReversePolarity;
  const bool newMotor3Reverse = config["motor3_reverse"] | motor3ReversePolarity;
  const bool newHeapReverse = config["heap_reverse"] | heapReversePolarity;
  const int newHeapRunPwm = constrain(config["heap_run_pwm"] | heapRunPwmPercent, 1, 100);
  const int newHeapStartupPwm = constrain(config["heap_startup_pwm"] | heapStartupPwmPercent, 1, 100);
  const uint32_t newHeapBoostMs = static_cast<uint32_t>(constrain(
      config["heap_startup_seconds"] | static_cast<int>(heapStartupBoostMs / 1000), 0, 120)) * 1000UL;

  const float ref = config["heap_empty_reference_cm"] | heapEmptyReferenceCm;
  const float minCm = config["heap_min_height_cm"] | heapMinCm;
  const float maxCm = config["heap_max_height_cm"] | heapMaxCm;
  bool changed = false;
  portENTER_CRITICAL(&stateLock);
  if (isfinite(ref) && isfinite(minCm) && isfinite(maxCm) &&
      ref >= 0 && minCm >= 0 && maxCm > minCm && (ref == 0 || ref >= maxCm) &&
      (ref != heapEmptyReferenceCm || minCm != heapMinCm || maxCm != heapMaxCm)) {
    heapEmptyReferenceCm = ref;
    heapMinCm = minCm;
    heapMaxCm = maxCm;
    heapHeightValid = false;
    changed = true;
  }
  if (newMotor1Reverse != motor1NormalReverse) {
    motor1NormalReverse = newMotor1Reverse;
    if (motor1) setMotorPolarity(PIN_MOTOR1_IN3, PIN_MOTOR1_IN4, true,
        motor1AutoReverseActive ? !motor1NormalReverse : motor1NormalReverse);
    changed = true;
  }
  if (newMotor2Reverse != motor2ReversePolarity) {
    motor2ReversePolarity = newMotor2Reverse;
    if (motor2) setMotorPolarity(PIN_MOTOR2_IN3, PIN_MOTOR2_IN4, true, motor2ReversePolarity);
    changed = true;
  }
  if (newMotor3Reverse != motor3ReversePolarity) {
    motor3ReversePolarity = newMotor3Reverse;
    if (motor3) setMotorPolarity(PIN_MOTOR3_IN1, PIN_MOTOR3_IN2, true, motor3ReversePolarity);
    changed = true;
  }
  if (newHeapReverse != heapReversePolarity) {
    heapReversePolarity = newHeapReverse;
    changed = true;
  }
  if (newHeapRunPwm != heapRunPwmPercent) {
    heapRunPwmPercent = newHeapRunPwm;
    changed = true;
  }
  if (newHeapStartupPwm != heapStartupPwmPercent) {
    heapStartupPwmPercent = newHeapStartupPwm;
    changed = true;
  }
  if (newHeapBoostMs != heapStartupBoostMs) {
    heapStartupBoostMs = newHeapBoostMs;
    changed = true;
  }
  if (changed && heapMotor) writeHeapMotor(true);
  portEXIT_CRITICAL(&stateLock);

  if (changed) {
    preferences.putFloat("heap_ref_cm", heapEmptyReferenceCm);
    preferences.putFloat("heap_min_cm", heapMinCm);
    preferences.putFloat("heap_max_cm", heapMaxCm);
    preferences.putBool("m1_reverse", motor1NormalReverse);
    preferences.putBool("m2_reverse", motor2ReversePolarity);
    preferences.putBool("m3_reverse", motor3ReversePolarity);
    preferences.putBool("heap_reverse", heapReversePolarity);
    preferences.putInt("heap_run_pwm", heapRunPwmPercent);
    preferences.putInt("heap_start_pwm", heapStartupPwmPercent);
    preferences.putUInt("heap_boost_ms", heapStartupBoostMs);
    Serial.printf("[CONFIG] Applied: motor directions updated; heap run=%d%% startup=%d%% boost=%lu ms.\n",
                  heapRunPwmPercent, heapStartupPwmPercent,
                  static_cast<unsigned long>(heapStartupBoostMs));
  }
}

uint16_t calculateHeapMedian() {
  uint16_t sorted[HEAP_FILTER_SIZE];
  for (uint8_t i = 0; i < heapSampleCount; ++i) sorted[i] = heapSamplesMm[i];
  for (uint8_t i = 1; i < heapSampleCount; ++i) {
    const uint16_t value = sorted[i];
    int j = static_cast<int>(i) - 1;
    while (j >= 0 && sorted[j] > value) {
      sorted[j + 1] = sorted[j];
      --j;
    }
    sorted[j + 1] = value;
  }
  if (heapSampleCount % 2 == 0) {
    return static_cast<uint16_t>((static_cast<uint32_t>(sorted[heapSampleCount / 2 - 1]) +
                                  sorted[heapSampleCount / 2]) / 2U);
  }
  return sorted[heapSampleCount / 2];
}

bool initializeHeapSensor() {
  heapSensor.setTimeout(50);
  if (!heapSensor.init()) {
    Serial.println("[HEAP] VL53 sensor not detected; retrying shortly.");
    return false;
  }
#if USE_VL53L1X
  heapSensor.setDistanceMode(VL53L1X::Short);
#endif
  if (!heapSensor.setMeasurementTimingBudget(33000)) {
    Serial.println("[HEAP] Could not set VL53 measurement timing budget.");
    return false;
  }
  heapSensor.startContinuous(HEAP_SAMPLE_INTERVAL_MS);
  heapSampleIndex = 0;
  heapSampleCount = 0;
  heapFilterInitialized = false;
#if USE_VL53L1X
  Serial.println("[HEAP] VL53L1X initialized on I2C2 GPIO16/17.");
#else
  Serial.println("[HEAP] VL53L0X initialized on I2C2 GPIO16/17.");
#endif
  return true;
}

void sampleHeapHeight(uint32_t now) {
  if (!heapSensorOnline || now - lastHeapSample < HEAP_SAMPLE_INTERVAL_MS) return;
  lastHeapSample = now;

  uint16_t distanceMm = 0;
  bool valid = true;
#if USE_VL53L1X
  if (!heapSensor.dataReady()) return;
  distanceMm = heapSensor.read(false);
  valid = heapSensor.ranging_data.range_status == VL53L1X::RangeValid;
#else
  const uint8_t interruptStatus = heapSensor.readReg(VL53L0X::RESULT_INTERRUPT_STATUS);
  if (heapSensor.last_status != 0 || !(interruptStatus & 0x07)) return;
  distanceMm = heapSensor.readRangeContinuousMillimeters();
  valid = !heapSensor.timeoutOccurred() && heapSensor.last_status == 0;
#endif
  heapRawDistanceMm = distanceMm;
  if (!valid || distanceMm < HEAP_MIN_DISTANCE_MM ||
      distanceMm > HEAP_MAX_DISTANCE_MM || distanceMm == 65535) {
    return; // Keep the last good filtered value until the stale timeout expires.
  }

  if (!heapFilterInitialized || now - lastHeapValidReading > HEAP_STALE_TIMEOUT_MS) {
    heapSampleIndex = 0;
    heapSampleCount = 0;
    heapFilterInitialized = false;
  }
  heapSamplesMm[heapSampleIndex] = distanceMm;
  heapSampleIndex = (heapSampleIndex + 1) % HEAP_FILTER_SIZE;
  if (heapSampleCount < HEAP_FILTER_SIZE) ++heapSampleCount;
  heapMedianDistanceMm = calculateHeapMedian();
  if (!heapFilterInitialized) {
    heapFilteredDistanceMm = heapMedianDistanceMm;
    heapFilterInitialized = true;
  } else {
    heapFilteredDistanceMm = HEAP_FILTER_ALPHA * heapMedianDistanceMm +
                             (1.0f - HEAP_FILTER_ALPHA) * heapFilteredDistanceMm;
  }
  lastHeapValidReading = now;

  const float distanceCm = heapFilteredDistanceMm / 10.0f;
  const bool calibrated = heapEmptyReferenceCm > 0.0f;
  const float heightCm = calibrated ? heapEmptyReferenceCm - distanceCm : 0.0f;
  // Keep out-of-limit measurements valid so the controller can stop at the limits.
  const bool heightValid = calibrated && heightCm >= 0 && heightCm <= heapEmptyReferenceCm;
  portENTER_CRITICAL(&stateLock);
  heapEchoValid = true;
  heapLastValidRawMm = distanceMm; // Kept as the existing telemetry/API validity field.
  heapDistanceCm = distanceCm;
  heapHeightCm = heightCm;
  heapHeightValid = heightValid;
  portEXIT_CRITICAL(&stateLock);
}

bool readInaRegister(uint8_t address, uint8_t reg, uint16_t &value) {
  Wire.beginTransmission(address);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(address, uint8_t(2)) != 2) return false;
  value = uint16_t(Wire.read()) << 8;
  value |= uint16_t(Wire.read());
  return true;
}

InaReading readIna(uint8_t address, float shuntOhms) {
  uint16_t bus, shunt;
  if (shuntOhms <= 0 || !readInaRegister(address, 2, bus) ||
      !readInaRegister(address, 1, shunt)) return {};
  const float volts = (bus >> 3) * 0.004f;
  const float shuntV = int16_t(shunt) * 0.00001f;
  if (fabsf(shuntV) >= 0.319f || volts + fmaxf(shuntV, 0) > 26.0f) return {};
  return {true, volts, shuntV / shuntOhms};
}

void pollIna(uint32_t now) {
  if (now - lastInaSample < INA_SAMPLE_MS) return;
  lastInaSample = now;
  chainIna = readIna(CHAIN_INA_ADDR, CHAIN_SHUNT_OHMS);
  laIna = readIna(LA_INA_ADDR, LA_SHUNT_OHMS);
  portENTER_CRITICAL(&stateLock);
  if (chainIna.valid) chainPeak = fmaxf(chainPeak, fabsf(chainIna.amps));
  if (laIna.valid) laPeak = fmaxf(laPeak, fabsf(laIna.amps));
  portEXIT_CRITICAL(&stateLock);
}

void updateTelemetrySnapshot() {
  Telemetry sample;
  portENTER_CRITICAL(&stateLock);
  sample.motor1 = motor1;
  sample.motor2 = motor2;
  sample.motor3 = motor3;
  sample.heapMotor = heapMotor;
  sample.heapLimitPaused = heapLimitPaused;
  sample.extractorRpm = extractorRpm;
  sample.extractorRpmValid = extractorRpmValid;
  sample.chainIna = chainIna;
  sample.laIna = laIna;
  sample.chainPeak = 0;
  sample.laPeak = 0;
  sample.heapEchoValid = heapEchoValid;
  sample.heapRawMm = heapLastValidRawMm;
  sample.heapHeightValid = heapHeightValid;
  sample.heapCalibrated = heapEmptyReferenceCm > 0.0f;
  sample.heapDistanceCm = heapDistanceCm;
  sample.heapHeightCm = heapHeightCm;
  latest = sample;
  portEXIT_CRITICAL(&stateLock);
}

JsonObject createReading(JsonArray readings, const char *sensorId, const char *equipment) {
  JsonObject row = readings.createNestedObject();
  row["sensor_id"] = sensorId;
  row["equipment"] = equipment;
  row.createNestedObject("units");
  return row.createNestedObject("values");
}

void addInaTelemetry(JsonArray readings, const char *id, const char *equipment,
                     const InaReading &sample, float peak) {
  JsonObject row = readings.add<JsonObject>();
  row["sensor_id"] = id;
  row["equipment"] = equipment;
  JsonObject units = row["units"].to<JsonObject>();
  units["voltage_v"] = "V";
  units["current_a"] = "A";
  units["peak_current_a"] = "A";
  units["power_w"] = "W";
  JsonObject values = row["values"].to<JsonObject>();
  values["sensor_fault"] = !sample.valid;
  if (sample.valid) {
    values["current_a"] = sample.amps;
    values["peak_current_a"] = peak;
    values["voltage_v"] = sample.volts;
    values["power_w"] = sample.volts * sample.amps;
  }
}

String timestampIst() {
  struct tm timeInfo;
  if (!getLocalTime(&timeInfo, 50)) return "";
  char buffer[32];
  strftime(buffer, sizeof(buffer), "%Y-%m-%dT%H:%M:%S+05:30", &timeInfo);
  return String(buffer);
}

String telemetryJson(const Telemetry &sample) {
  if (sequenceNumber >= sequenceBlockEnd) {
    sequenceBlockEnd = sequenceNumber + 1024;
    preferences.putULong64("sequence_end", sequenceBlockEnd);
  }
  ++sequenceNumber;

  JsonDocument document;
  document["device_id"] = DEVICE_ID;
  document["sequence"] = sequenceNumber;
  document["firmware"] = "mineops-ina-monitor-3";
  String timestamp = timestampIst();
  if (timestamp.length()) document["timestamp"] = timestamp;

  JsonArray readings = document.createNestedArray("readings");
  createReading(readings, "MOTOR_01", "conveyor")["commanded_on"] = sample.motor1;
  JsonObject extractor = createReading(readings, "MOTOR_02", "stacker");
  extractor["commanded_on"] = sample.motor2;
  if (sample.extractorRpmValid) extractor["rpm"] = sample.extractorRpm;
  createReading(readings, "MOTOR_03", "stone")["commanded_on"] = sample.motor3;
  createReading(readings, "MOTOR_04", "heap")["commanded_on"] = sample.heapMotor;

  JsonObject heightReading = readings.add<JsonObject>();
  heightReading["sensor_id"] = "HEAP_HEIGHT_01";
  heightReading["equipment"] = "heap";
  JsonObject heightUnits = heightReading["units"].to<JsonObject>();
  heightUnits["height_cm"] = "cm";
  heightUnits["distance_cm"] = "cm";
  JsonObject heightValues = heightReading["values"].to<JsonObject>();
  heightValues["calibrated"] = sample.heapCalibrated;
  heightValues["tof_raw_valid"] = sample.heapEchoValid;
  if (sample.heapEchoValid) heightValues["raw_distance_mm"] = sample.heapRawMm;
  heightValues["limit_paused"] = sample.heapLimitPaused;
  heightUnits["height_percent"] = "%";
  heightValues["height_valid"] = sample.heapHeightValid;
  heightValues["sensor_fault"] = !sample.heapEchoValid ||
      (sample.heapCalibrated && !sample.heapHeightValid);
  if (sample.heapEchoValid) heightValues["distance_cm"] = sample.heapDistanceCm;
  if (sample.heapHeightValid) {
    heightValues["height_cm"] = sample.heapHeightCm;
    heightValues["height_percent"] = sample.heapHeightCm / heapMaxCm * 100.0f;
  }

  addInaTelemetry(readings, "INA219_44", "conveyor", sample.chainIna, sample.chainPeak);
  addInaTelemetry(readings, "INA219_40", "heap", sample.laIna, sample.laPeak);

  String body;
  serializeJson(document, body);
  return body;
}

bool beginHttp(HTTPClient &http, WiFiClient &plain, WiFiClientSecure &secure,
               const String &url) {
  if (url.startsWith("https://")) {
    if (ROOT_CA[0] == '\0') {
      logBackendIssue("HTTPS needs a trusted root certificate in ROOT_CA.");
      return false;
    }
    secure.setCACert(ROOT_CA);
    return http.begin(secure, url);
  }
  return http.begin(plain, url);
}

bool parseSequenceHeader(const String &header, uint64_t &sequence) {
  if (header.isEmpty()) return false;

  uint64_t parsed = 0;
  for (size_t i = 0; i < header.length(); ++i) {
    char character = header[i];
    if (character < '0' || character > '9') return false;
    uint64_t digit = static_cast<uint64_t>(character - '0');
    if (parsed > (UINT64_MAX - digit) / 10) return false;
    parsed = parsed * 10 + digit;
  }
  if (parsed == 0) return false;
  sequence = parsed;
  return true;
}

int postJson(const String &path, const String &body, uint64_t *nextSequence) {
  if (WiFi.status() != WL_CONNECTED) {
    logBackendIssue("Wi-Fi is disconnected; request not sent.");
    return -1;
  }

  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;
  http.setReuse(false);
  http.useHTTP10(true);
  http.setConnectTimeout(5000);
  http.setTimeout(5000);
  if (!beginHttp(http, plain, secure, String(API_BASE) + path)) {
    logBackendIssue("Could not open API request; verify API_BASE and HTTPS ROOT_CA.");
    return -1;
  }
  if (nextSequence) {
    const char *responseHeaders[] = {"X-Next-Sequence"};
    http.collectHeaders(responseHeaders, 1);
  }
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Token", DEVICE_TOKEN);
  int status = http.POST(body);
  if (status == 409 && nextSequence) {
    String header = http.header("X-Next-Sequence");
    bool parsed = parseSequenceHeader(header, *nextSequence);
    if (!parsed) {
      JsonDocument reply;
      if (!deserializeJson(reply, http.getString())) {
        *nextSequence = reply["next_sequence"] | uint64_t(0);
        parsed = *nextSequence > 0;
      }
    }
    Serial.printf("[TELEMETRY] HTTP 409 X-Next-Sequence='%s' (%s).\n",
                  header.c_str(), parsed ? "parsed" : "missing or invalid");
  }
  http.end();
  if (status < 200 || status >= 300) {
    if (status == 409 && nextSequence) return status;
    if (status < 0) logNetworkState("POST", status);
    String message = String("POST ") + path + " returned HTTP " + status;
    if (status == 401) message += "; verify device credentials.";
    else if (status == 409) message += "; telemetry sequence needs resynchronization.";
    else message += "; verify backend reachability and API configuration.";
    logBackendIssue(message);
  }
  return status;
}


void postTelemetry() {
  Telemetry sample;
  portENTER_CRITICAL(&stateLock);
  sample = latest;
  sample.chainPeak = fmaxf(chainPeak, fabsf(sample.chainIna.amps));
  sample.laPeak = fmaxf(laPeak, fabsf(sample.laIna.amps));
  chainPeak = 0;
  laPeak = 0;
  portEXIT_CRITICAL(&stateLock);

  uint64_t nextSequence = 0;
  int status = postJson("/device/telemetry", telemetryJson(sample), &nextSequence);
  if (status >= 200 && status < 300) {
    Serial.printf("[TELEMETRY] Accepted motor states at sequence %llu.\n",
                  static_cast<unsigned long long>(sequenceNumber));
    return;
  }
  if (status == 409) {
    if (nextSequence > 0) {
      sequenceNumber = nextSequence - 1;
      sequenceBlockEnd = sequenceNumber;
      preferences.putULong64("sequence_end", sequenceBlockEnd);
      Serial.printf("[TELEMETRY] Sequence resynchronized; retrying from %llu.\n",
                    static_cast<unsigned long long>(nextSequence));
    } else {
      Serial.println("[TELEMETRY] Could not resynchronize; check the X-Next-Sequence line above.");
    }
  }
}

void acknowledge(const String &commandId, bool success, const char *message) {
  StaticJsonDocument<256> result;
  result["command_id"] = commandId;
  result["success"] = success;
  result["result"]["message"] = message;
  String body;
  serializeJson(result, body);
  int status = postJson(String("/device/") + DEVICE_ID + "/command-result", body, nullptr);
  if (status >= 200 && status < 300) {
    Serial.printf("[COMMAND] Acknowledged %s (%s).\n", commandId.c_str(),
                  success ? "success" : "rejected");
  } else {
    logBackendIssue("Could not deliver command result; command status may remain pending.");
  }
}

bool commandIsValid(const char *equipment, const char *action) {
  if (strcmp(equipment, "controller") == 0 && strcmp(action, "restart") == 0) return true;
  if (strcmp(action, "loading_pause") == 0) {
    return strcmp(equipment, "conveyor") == 0;
  }
  return (strcmp(equipment, "conveyor") == 0 &&
          (strcmp(action, "start") == 0 || strcmp(action, "stop") == 0)) ||
         (strcmp(equipment, "stacker") == 0 &&
          (strcmp(action, "start") == 0 || strcmp(action, "stop") == 0)) ||
         ((strcmp(equipment, "stone") == 0 || strcmp(equipment, "heap") == 0) &&
          (strcmp(action, "start") == 0 || strcmp(action, "stop") == 0));
}

bool runMotor(const char *equipment, const char *action) {
  const bool on = strcmp(action, "start") == 0;
  if (strcmp(equipment, "conveyor") == 0) {
    setMotor1(on);
  } else if (strcmp(equipment, "stacker") == 0) {
    setMotor2(on);
  } else if (strcmp(equipment, "stone") == 0) {
    setMotor3(on);
  } else if (strcmp(equipment, "heap") == 0) {
    return setAuxMotor(on);
  }
  return true;
}

void processCommands() {
  if (WiFi.status() != WL_CONNECTED) {
    logBackendIssue("Cannot poll commands while Wi-Fi is disconnected.");
    return;
  }

  WiFiClient plain;
  WiFiClientSecure secure;
  HTTPClient http;
  http.setReuse(false);
  http.useHTTP10(true);
  http.setConnectTimeout(5000);
  http.setTimeout(5000);
  String path = String(API_BASE) + "/device/" + DEVICE_ID + "/commands";
  if (!beginHttp(http, plain, secure, path)) {
    logBackendIssue("Cannot open command poll; verify API_BASE and HTTPS ROOT_CA.");
    return;
  }
  http.addHeader("X-Device-Token", DEVICE_TOKEN);
  int status = http.GET();
  String body = status >= 200 && status < 300 ? http.getString() : "";
  http.end();
  if (status < 200 || status >= 300) {
    if (status < 0) logNetworkState("GET commands", status);
    logBackendIssue(String("Command poll returned HTTP ") + status +
                    "; verify backend reachability and device credentials.");
    return;
  }

  StaticJsonDocument<2048> document;
  DeserializationError parseError = deserializeJson(document, body);
  if (parseError) {
    logBackendIssue(String("Could not parse command response: ") + parseError.c_str());
    return;
  }

  applyRemoteConfig(document["config"].as<JsonObjectConst>());

  for (JsonObject command : document["commands"].as<JsonArray>()) {
    String commandId = command["command_id"] | "";
    if (commandId.isEmpty()) continue;
    const char *equipment = command["equipment"] | "";
    const char *action = command["action"] | "";
    if (!commandIsValid(equipment, action)) {
      acknowledge(commandId, false, "Unsupported equipment/action.");
      continue;
    }

    if (commandId == lastExecutedCommand) {
      acknowledge(commandId, true, "Duplicate safely suppressed; output was not changed.");
      continue;
    }

    Serial.printf("[COMMAND] Received %s: %s %s.\n", commandId.c_str(), equipment, action);
    if (strcmp(equipment, "controller") == 0 && strcmp(action, "restart") == 0) {
      setMotor1(false);
      setMotor2(false);
      setMotor3(false);
      setAuxMotor(false);
      lastExecutedCommand = commandId;
      preferences.putString("last_command", commandId);
      acknowledge(commandId, true, "All motor outputs turned off; ESP32 rebooting now.");
      Serial.println("[SYSTEM] Reboot requested from MineOps dashboard.");
      delay(300);
      esp_restart();
      return;
    }
    if (strcmp(action, "loading_pause") == 0) {
      const char *reason = pauseForLoading();
      const char *message = reason ? reason : "Truck paused for 3 seconds.";
      Serial.printf("[LOADING] %s\n", message);
      if (!reason) {
        lastExecutedCommand = commandId;
        preferences.putString("last_command", commandId);
      }
      acknowledge(commandId, reason == nullptr, message);
      continue;
    }

    const bool applied = runMotor(equipment, action);
    if (!applied) {
      acknowledge(commandId, false, "Heap start blocked: check PWM, calibrated height and limits.");
      continue;
    }
    lastExecutedCommand = commandId;
    preferences.putString("last_command", commandId);
    acknowledge(commandId, true, "Motor output applied; physical movement was not verified.");
  }
}

void telemetryTask(void *) {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.println("[WIFI] Connecting to configured network.");

  String baseUrl(API_BASE);
  bool useTls = baseUrl.startsWith("https://");
  configTime(5 * 3600 + 30 * 60, 0, "pool.ntp.org", "time.google.com");

  for (;;) {
    if (WiFi.status() == WL_CONNECTED) {
      if (!wifiPreviouslyConnected) {
        Serial.print("[WIFI] Connected; IP: ");
        Serial.println(WiFi.localIP());
        wifiPreviouslyConnected = true;
      }
      if (!useTls || time(nullptr) > 1700000000) {
        const unsigned long now = millis();
        if (now - lastCommandPoll >= COMMAND_POLL_INTERVAL_MS) {
          lastCommandPoll = now;
          processCommands();
        }

        const unsigned long telemetryNow = millis();
        if (telemetryNow - lastTelemetry >= TELEMETRY_INTERVAL_MS) {
          postTelemetry();
          lastTelemetry = millis();
        }
      } else {
        logBackendIssue("Waiting for clock sync before HTTPS connection.");
      }
    } else {
      if (wifiPreviouslyConnected) {
        Serial.println("[WIFI] Disconnected.");
        wifiPreviouslyConnected = false;
      }
      unsigned long now = millis();
      if (now - lastWifiAttempt >= 5000) {
        lastWifiAttempt = now;
        Serial.println("[WIFI] Reconnecting.");
        WiFi.reconnect();
      }
    }
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}

void setup() {
  Serial.begin(115200);
  Serial.printf("[BOOT] MineOps motor controller; reset reason: %s.\n",
                resetReasonName(esp_reset_reason()));
  Serial.printf("[CONFIG] Device ID: %s\n", DEVICE_ID);
  Serial.printf("[CONFIG] Backend API: %s\n", API_BASE);

  preferences.begin("mineops", false);
  heapEmptyReferenceCm = preferences.getFloat("heap_ref_cm", HEAP_EMPTY_REFERENCE_DISTANCE_CM);
  heapMinCm = preferences.getFloat("heap_min_cm", HEAP_MIN_HEIGHT_CM);
  heapMaxCm = preferences.getFloat("heap_max_cm", HEAP_MAX_HEIGHT_CM);
  motor1NormalReverse = preferences.getBool("m1_reverse", false);
  motor2ReversePolarity = preferences.getBool("m2_reverse", DEFAULT_MOTOR2_REVERSE_POLARITY);
  motor3ReversePolarity = preferences.getBool("m3_reverse", DEFAULT_MOTOR3_REVERSE_POLARITY);
  heapReversePolarity = preferences.getBool("heap_reverse", false);
  heapRunPwmPercent = constrain(preferences.getInt("heap_run_pwm", DEFAULT_HEAP_ON_PWM_PERCENT), 1, 100);
  heapStartupPwmPercent = constrain(preferences.getInt("heap_start_pwm", DEFAULT_HEAP_STARTUP_PWM_PERCENT), 1, 100);
  heapStartupBoostMs = constrain(preferences.getUInt("heap_boost_ms", DEFAULT_HEAP_STARTUP_BOOST_MS), 0UL, 120000UL);

  Wire.begin(INA_SDA_PIN, INA_SCL_PIN);
  Wire.setTimeOut(20);
  heapI2CBus.begin(HEAP_SDA_PIN, HEAP_SCL_PIN, 400000);
  heapI2CBus.setTimeOut(20);
  heapSensor.setBus(&heapI2CBus);
  lastHeapInitAttempt = millis();
  heapSensorOnline = initializeHeapSensor();
  pinMode(PIN_MOTOR1_IN3, OUTPUT);
  pinMode(PIN_MOTOR1_IN4, OUTPUT);
  pinMode(PIN_MOTOR2_IN3, OUTPUT);
  pinMode(PIN_MOTOR2_IN4, OUTPUT);
  pinMode(PIN_MOTOR3_IN1, OUTPUT);
  pinMode(PIN_MOTOR3_IN2, OUTPUT);
  setMotor1(false);
  setMotor2(false);
  const bool rPwmAttached = ledcAttach(HEAP_RPWM_PIN, HEAP_PWM_FREQUENCY, HEAP_PWM_RESOLUTION);
  const bool lPwmAttached = ledcAttach(HEAP_LPWM_PIN, HEAP_PWM_FREQUENCY, HEAP_PWM_RESOLUTION);
  heapPwmReady = rPwmAttached && lPwmAttached;
  if (!heapPwmReady) {
    pinMode(HEAP_RPWM_PIN, OUTPUT);
    digitalWrite(HEAP_RPWM_PIN, LOW);
    pinMode(HEAP_LPWM_PIN, OUTPUT);
    digitalWrite(HEAP_LPWM_PIN, LOW);
    Serial.println("[HEAP] PWM setup failed; heap motor will remain OFF.");
  }
  setAuxMotor(false);
  setMotor3(false);
  if (EXTRACTOR_TACH_PIN >= 0 && EXTRACTOR_PULSES_PER_REV > 0) {
    pinMode(EXTRACTOR_TACH_PIN, INPUT);
    attachInterrupt(digitalPinToInterrupt(EXTRACTOR_TACH_PIN), extractorPulse, RISING);
    lastTachAt = millis();
  }
  sequenceNumber = preferences.getULong64("sequence_end", 0);
  sequenceBlockEnd = sequenceNumber;
  lastExecutedCommand = preferences.getString("last_command", "");

  Serial.println("Serial test: 1/2 = Truck motor ON/OFF; 3/4 = Coal extractor motor ON/OFF; 5/6 = Coal conveyor ON/OFF; 7/8 = heap motor ON/OFF; 0 = all motors OFF.");
  Serial.printf("[MOTOR1] INA 0x%02X reverses above %.3f A for %lu ms after %u samples.\n",
                CHAIN_INA_ADDR, MOTOR1_REVERSE_TRIP_A,
                static_cast<unsigned long>(MOTOR1_REVERSE_DURATION_MS),
                MOTOR1_REVERSE_CONFIRM_SAMPLES);
  Serial.printf("[MOTOR2] GPIO%d/GPIO%d polarity set to %s.\n",
                PIN_MOTOR2_IN3, PIN_MOTOR2_IN4,
                motor2ReversePolarity ? "HIGH/LOW" : "LOW/HIGH");
  Serial.printf("[MOTOR1] GPIO%d/GPIO%d normal polarity=%s; jam reversal remains enabled.\n",
                PIN_MOTOR1_IN3, PIN_MOTOR1_IN4,
                motor1NormalReverse ? "HIGH/LOW" : "LOW/HIGH");
  Serial.printf("[MOTOR3] GPIO%d/GPIO%d polarity=%s.\n",
                PIN_MOTOR3_IN1, PIN_MOTOR3_IN2,
                motor3ReversePolarity ? "HIGH/LOW" : "LOW/HIGH");
  Serial.printf("[HEAP] RPWM GPIO%d, LPWM GPIO%d; direction=%s; startup=%d%% for %lu ms, then=%d%%.\n",
                HEAP_RPWM_PIN, HEAP_LPWM_PIN, heapReversePolarity ? "LPWM" : "RPWM",
                heapStartupPwmPercent, static_cast<unsigned long>(heapStartupBoostMs), heapRunPwmPercent);
  Serial.printf("[I2C] INA219 bus SDA GPIO%d/SCL GPIO%d; VL53 bus SDA GPIO%d/SCL GPIO%d.\n",
                INA_SDA_PIN, INA_SCL_PIN, HEAP_SDA_PIN, HEAP_SCL_PIN);
  Serial.printf("[HEAP] VL53 height range %.1f–%.1f cm; sample interval %lu ms.\n",
                HEAP_MIN_HEIGHT_CM, HEAP_MAX_HEIGHT_CM,
                static_cast<unsigned long>(HEAP_SAMPLE_INTERVAL_MS));
  if (heapEmptyReferenceCm <= 0.0f) {
    Serial.println("[HEAP] Calibration required: set empty sensor-to-base distance in HEAP_EMPTY_REFERENCE_DISTANCE_CM.");
  }
  if (xTaskCreate(telemetryTask, "mineops-network", 8192, nullptr, 1, nullptr) != pdPASS) {
    Serial.println("[ERROR] Could not start network task; telemetry and website commands are unavailable.");
  }
}

void loop() {
  if (Serial.available()) {
    switch (Serial.read()) {
      case '1':
        setMotor1(true);
        Serial.println("[LOCAL] Truck motor ON.");
        break;
      case '2': setMotor1(false); Serial.println("[LOCAL] Truck motor OFF."); break;
      case '3':
        setMotor2(true);
        Serial.println("[LOCAL] Coal extractor motor ON with GPIO32 HIGH / GPIO33 LOW.");
        break;
      case '4': setMotor2(false); Serial.println("[LOCAL] Coal extractor motor OFF."); break;
      case '5': setMotor3(true); Serial.println("[LOCAL] Coal conveyor ON."); break;
      case '6': setMotor3(false); Serial.println("[LOCAL] Coal conveyor OFF."); break;
      case '7': setAuxMotor(true); Serial.printf("[LOCAL] Heap motor ON: startup %d%% for %lu s, then %d%% PWM.\n", heapStartupPwmPercent, static_cast<unsigned long>(heapStartupBoostMs / 1000), heapRunPwmPercent); break;
      case '8': setAuxMotor(false); Serial.println("[LOCAL] Heap motor OFF (0% PWM)."); break;
      case '0':
        setMotor1(false);
        setMotor2(false);
        setMotor3(false);
        setAuxMotor(false);
        Serial.println("[LOCAL] All motors OFF, including heap motor.");
        break;
    }
  }

  uint32_t now = millis();
  updateLoadingPause();
  if (!heapSensorOnline && now - lastHeapInitAttempt >= HEAP_INIT_RETRY_MS) {
    lastHeapInitAttempt = now;
    heapSensorOnline = initializeHeapSensor();
  }
  if (heapFilterInitialized && now - lastHeapValidReading > HEAP_STALE_TIMEOUT_MS) {
    portENTER_CRITICAL(&stateLock);
    heapEchoValid = false;
    heapHeightValid = false;
    portEXIT_CRITICAL(&stateLock);
    heapFilterInitialized = false;
    heapSampleCount = 0;
  }
  sampleHeapHeight(now);
  updateHeapLimits(now);
  updateExtractorTach(now);
  pollIna(now);
  processMotor1CurrentThreshold();
  updateMotor1TimedReverse();
  updateHeapMotorPwm();
  updateTelemetrySnapshot();

  delay(1);
}
