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

#define USE_VL53L1X 0
#if USE_VL53L1X
#include <VL53L1X.h>
VL53L1X heapSensor;
#else
#include <VL53L0X.h>
VL53L0X heapSensor;
#endif

constexpr char WIFI_SSID[] = "DTS_Chennai_2.4_1st";
constexpr char WIFI_PASSWORD[] = "Chs2Pu?aL)8";
#include "mineops_urls.h"

constexpr char DEVICE_ID[] = "ESP32_01";
constexpr char DEVICE_TOKEN[] = "n_I6_y2dRTzRFl0ZVbSigLx6UiieyHmArdxxaTnOvbs";
constexpr char ROOT_CA[] = "";

constexpr uint8_t ROAD_BTS_LPWM_PIN = 13, ROAD_BTS_RPWM_PIN = 27;
// Extractor BTS7960: GPIO32 -> RPWM; LPWM tied to GND.
constexpr uint8_t EXTRACTOR_BTS_RPWM_PIN = 32;
constexpr uint8_t CONVEYOR_BTS_LPWM_PIN = 18, CONVEYOR_BTS_RPWM_PIN = 19;
// Heap BTS7960: GPIO23 -> RPWM; LPWM tied to GND.
constexpr uint8_t HEAP_RPWM_PIN = 23;
constexpr uint32_t DRIVE_PWM_FREQUENCY = 1000;
constexpr uint8_t DRIVE_PWM_RESOLUTION = 8;
constexpr uint8_t DEFAULT_TRUCK_PWM_PERCENT = 20;
int truckPwmPercent = DEFAULT_TRUCK_PWM_PERCENT;
constexpr uint8_t DEFAULT_COAL_CONVEYOR_PWM_PERCENT = 20;
int conveyorPwmPercent = DEFAULT_COAL_CONVEYOR_PWM_PERCENT;
bool truckPwmReady = false, conveyorPwmReady = false;
constexpr uint32_t HEAP_PWM_FREQUENCY = 1000;
constexpr uint8_t HEAP_PWM_RESOLUTION = 8;
constexpr int DEFAULT_HEAP_ON_PWM_PERCENT = 20;
constexpr int DEFAULT_HEAP_STARTUP_PWM_PERCENT = 40;
constexpr uint32_t DEFAULT_HEAP_STARTUP_BOOST_MS = 1000;
constexpr uint32_t LOADING_PAUSE_MS = 10000;
constexpr uint8_t INA_SDA_PIN = 21, INA_SCL_PIN = 22;
constexpr uint8_t HEAP_SDA_PIN = 16, HEAP_SCL_PIN = 17;
TwoWire heapI2CBus(1);
constexpr uint8_t CHAIN_INA_ADDR = 0x44, LA_INA_ADDR = 0x41;
constexpr float CHAIN_SHUNT_OHMS = 0.100f, LA_SHUNT_OHMS = 0.100f;
constexpr uint32_t INA_SAMPLE_MS = 50;
constexpr uint32_t TELEMETRY_INTERVAL_MS = 1000;
constexpr uint32_t COMMAND_POLL_INTERVAL_MS = 1000;
constexpr float MOTOR1_REVERSE_TRIP_A = 0.350f;
constexpr uint8_t MOTOR1_REVERSE_CONFIRM_SAMPLES = 3;
constexpr uint32_t MOTOR1_REVERSE_DURATION_MS = 5000;
constexpr bool DEFAULT_MOTOR3_REVERSE_POLARITY = true;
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
constexpr float HEAP_MIN_HEIGHT_CM = 0.0f;
constexpr float HEAP_MAX_HEIGHT_CM = 200.0f;
constexpr float HEAP_EMPTY_REFERENCE_DISTANCE_CM = 0.0f;
constexpr float HEAP_FULL_DISTANCE_CM = 8.0f;
constexpr float HEAP_EMPTY_DISTANCE_CM = 18.0f;
// NEW: serial display interval, independent of the 40 ms sensor sampling.
constexpr uint32_t HEAP_SERIAL_INTERVAL_MS = 1000;
uint32_t lastHeapSerialPrint = 0;

Preferences preferences;
portMUX_TYPE stateLock = portMUX_INITIALIZER_UNLOCKED;
struct InaReading {
  bool valid = false;
  float volts = 0;
  float amps = 0;
};
struct Telemetry {
  bool motor1, extractorMotor, motor3, heapMotor;
  int truckConfigured, conveyorConfigured, heapConfigured, extractorOutput;
  int truckOutput, conveyorOutput, heapOutput;
  InaReading chainIna, laIna;
  float chainPeak, laPeak;
  bool heapEchoValid, heapHeightValid, heapCalibrated;
  float heapDistanceCm, heapHeightCm;
};
String telemetryJson(const Telemetry &sample);
InaReading readIna(uint8_t address, float shuntOhms);
void addInaTelemetry(JsonArray readings, const char *id, const char *equipment,
                     const InaReading &sample, float peak);
Telemetry latest{};
InaReading chainIna, laIna;
float chainPeak = 0, laPeak = 0;
uint32_t lastInaSample = 0;
bool motor1 = false, motor1NormalReverse = false;
bool motor1AutoReverseActive = false, motor1TimedReverseActive = false;
bool motor1ThresholdWasHigh = false;
uint8_t motor1OverCurrentSamples = 0;
uint32_t motor1AutoReverseStartedAt = 0, lastMotor1CurrentSampleChecked = 0;
bool loadingPaused = false;
uint32_t loadingPausedAt = 0;
bool extractorMotor = false;
bool extractorPwmReady = false;
bool extractorPwmAttached = false;
int extractorActualPercent = 0;
SemaphoreHandle_t extractorMutex = nullptr;
int extractorPwmPercent = 100; // Extractor GPIO32 only; heap has separate settings.
bool motor3 = false, motor3ReversePolarity = DEFAULT_MOTOR3_REVERSE_POLARITY;
bool heapMotor = false, heapPwmReady = false;
int heapRunPwmPercent = DEFAULT_HEAP_ON_PWM_PERCENT;
int heapStartupPwmPercent = DEFAULT_HEAP_STARTUP_PWM_PERCENT;
uint32_t heapStartupBoostMs = DEFAULT_HEAP_STARTUP_BOOST_MS;
uint32_t heapMotorStartedAt = 0;
int heapPwmPercent = 0;
bool heapEchoValid = false, heapHeightValid = false;
float heapDistanceCm = 0, heapHeightCm = 0;
uint32_t lastHeapSample = 0, lastHeapValidReading = 0, lastHeapInitAttempt = 0;
bool heapSensorOnline = false;
uint16_t heapSamplesMm[HEAP_FILTER_SIZE] = {};
uint8_t heapSampleIndex = 0, heapSampleCount = 0;
uint16_t heapRawDistanceMm = 0, heapMedianDistanceMm = 0;
float heapFilteredDistanceMm = 0.0f;
bool heapFilterInitialized = false;
unsigned long lastTelemetry = 0, lastCommandPoll = 0, lastWifiAttempt = 0;
unsigned long lastBackendIssueLogAt = 0;
bool wifiPreviouslyConnected = false;
uint64_t sequenceNumber = 0, sequenceBlockEnd = 0;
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
  Serial.print("[BACKEND] "); Serial.println(message);
}
void logNetworkState(const char *operation, int errorCode) {
  static unsigned long lastNetworkLogAt = 0;
  const unsigned long now = millis();
  if (lastNetworkLogAt && now - lastNetworkLogAt < 5000) return;
  lastNetworkLogAt = now;
  Serial.printf("[NET] %s code=%d WiFi=%d RSSI=%d dBm IP=%s Gateway=%s\n",
                operation, errorCode, static_cast<int>(WiFi.status()), WiFi.RSSI(),
                WiFi.localIP().toString().c_str(), WiFi.gatewayIP().toString().c_str());
}
// BTS7960: clear both PWM outputs when stopped. Preserve the existing direction mapping.
void setBtsMotorPwm(uint8_t leftPin, uint8_t rightPin, bool on, bool reverse) {
  const bool road = leftPin == ROAD_BTS_LPWM_PIN;
  if (!(road ? truckPwmReady : conveyorPwmReady)) return;
  if (!on) {
    ledcWrite(leftPin, 0);
    ledcWrite(rightPin, 0);
    return;
  }
  const uint32_t duty = ((road ? truckPwmPercent : conveyorPwmPercent) * 255UL + 50) / 100;
  ledcWrite(reverse ? rightPin : leftPin, 0);
  ledcWrite(reverse ? leftPin : rightPin, duty);
}
void setMotor1(bool on) {
  if (on && !truckPwmReady) { Serial.println("[TRUCK] PWM unavailable"); return; }
  portENTER_CRITICAL(&stateLock);
  loadingPaused = false; motor1 = on;
  if (!on) {
    motor1TimedReverseActive = false; motor1AutoReverseActive = false;
    motor1ThresholdWasHigh = false; motor1OverCurrentSamples = 0;
  } else if (!motor1TimedReverseActive) {
    motor1ThresholdWasHigh = false; motor1OverCurrentSamples = 0;
  }
  const bool reverse = motor1AutoReverseActive ? !motor1NormalReverse : motor1NormalReverse;
  setBtsMotorPwm(ROAD_BTS_LPWM_PIN, ROAD_BTS_RPWM_PIN, on, reverse);
  portEXIT_CRITICAL(&stateLock);
}
// Forward-only heap: one PWM output, no polarity switching.
void writeHeapDuty(uint32_t duty) {
  ledcWrite(HEAP_RPWM_PIN, duty);
}
bool writeHeapMotor(bool on) {
  const uint32_t now = millis();
  if (on && !heapMotor) heapMotorStartedAt = now;
  if (!on) heapMotorStartedAt = 0;
  const bool applyOn = on && heapPwmReady;
  const bool inBoost = applyOn && static_cast<uint32_t>(now - heapMotorStartedAt) < heapStartupBoostMs;
  const int targetPercent = !applyOn ? 0 : (inBoost ? heapStartupPwmPercent : heapRunPwmPercent);
  if (heapPwmReady) writeHeapDuty((targetPercent * 255UL + 50) / 100UL);
  heapPwmPercent = targetPercent; heapMotor = applyOn;
  return !on || applyOn;
}
void updateHeapMotorPwm() {
  portENTER_CRITICAL(&stateLock);
  if (heapMotor && heapPwmReady && heapStartupPwmPercent != heapRunPwmPercent &&
      heapPwmPercent == heapStartupPwmPercent && heapStartupBoostMs > 0 &&
      static_cast<uint32_t>(millis() - heapMotorStartedAt) >= heapStartupBoostMs) {
    writeHeapDuty((heapRunPwmPercent * 255UL + 50) / 100UL);
    heapPwmPercent = heapRunPwmPercent;
    Serial.printf("[HEAP] Startup boost complete; PWM reduced to %d%%.\n", heapRunPwmPercent);
  }
  portEXIT_CRITICAL(&stateLock);
}
bool setAuxMotor(bool on) {
  bool applied;
  portENTER_CRITICAL(&stateLock); applied = writeHeapMotor(on); portEXIT_CRITICAL(&stateLock);
  if (on && !applied) Serial.println("[HEAP] ON rejected: PWM did not attach to GPIO23. Check ESP32 Arduino core 3.x and pin availability.");
  else if (on) Serial.printf("[HEAP] GPIO23 RPWM ON at %d%% PWM.\n", heapPwmPercent);
  else Serial.println("[HEAP] OFF applied; PWM set to 0%.");
  return applied;
}
const char *pauseForLoading() {
  portENTER_CRITICAL(&stateLock);
  const uint32_t now = millis(); const char *rejection = nullptr;
  if (loadingPaused) rejection = "Chain is already paused.";
  else if (!motor1) rejection = "Chain is not running.";
  else {
    setBtsMotorPwm(ROAD_BTS_LPWM_PIN, ROAD_BTS_RPWM_PIN, false, motor1NormalReverse);
    motor1 = false; motor1OverCurrentSamples = 0; loadingPaused = true; loadingPausedAt = now;
  }
  portEXIT_CRITICAL(&stateLock); return rejection;
}
void updateLoadingPause() {
  bool resumed = false;
  portENTER_CRITICAL(&stateLock);
  const uint32_t now = millis();
  if (loadingPaused && now - loadingPausedAt >= LOADING_PAUSE_MS) {
    loadingPaused = false; motor1 = true;
    const bool reverse = motor1AutoReverseActive ? !motor1NormalReverse : motor1NormalReverse;
    setBtsMotorPwm(ROAD_BTS_LPWM_PIN, ROAD_BTS_RPWM_PIN, true, reverse); resumed = true;
  }
  portEXIT_CRITICAL(&stateLock);
  if (resumed) Serial.println("[LOADING] Chain resumed.");
}
// Extractor BTS7960: GPIO32 RPWM only, LPWM tied to GND.
void recordExtractorOutput(int percent) {
  portENTER_CRITICAL(&stateLock);
  extractorMotor = percent > 0;
  extractorActualPercent = percent;
  portEXIT_CRITICAL(&stateLock);
}
bool writeExtractorOutput(int percent, bool onlyIfRunning) {
  percent = constrain(percent, 0, 100);
  if (!extractorPwmReady || !extractorMutex) return false;
  xSemaphoreTake(extractorMutex, portMAX_DELAY);
  if (onlyIfRunning && !extractorMotor) {
    xSemaphoreGive(extractorMutex);
    return true;
  }
  const uint32_t duty = (percent * 255UL + 50) / 100UL;
  bool ok = ledcWrite(EXTRACTOR_BTS_RPWM_PIN, duty);
  if (!ok) {
    pinMode(EXTRACTOR_BTS_RPWM_PIN, OUTPUT);
    digitalWrite(EXTRACTOR_BTS_RPWM_PIN, LOW);
  }
  recordExtractorOutput(ok ? percent : 0);
  xSemaphoreGive(extractorMutex);
  if (ok) Serial.printf("[EXTRACTOR] GPIO32 RPWM %d%% (duty %lu)\n", percent, static_cast<unsigned long>(duty));
  else Serial.println("[EXTRACTOR] PWM write failed; GPIO32 OFF");
  return ok;
}
// ON starts at 100%; dashboard changes adjust PWM while running.
void setExtractorMotor(bool on) {
  writeExtractorOutput(on ? 100 : 0, false);
}
void setExtractorPWM(int percent) {
  writeExtractorOutput(percent, false); // Manual serial test
}
void processMotor1CurrentThreshold() {
  if (lastInaSample == 0 || lastInaSample == lastMotor1CurrentSampleChecked) return;
  lastMotor1CurrentSampleChecked = lastInaSample;
  if (!chainIna.valid) return;
  const float currentA = fabsf(chainIna.amps); bool tripped = false;
  portENTER_CRITICAL(&stateLock);
  const bool aboveThreshold = currentA > MOTOR1_REVERSE_TRIP_A;
  const bool crossedAboveThreshold = aboveThreshold && !motor1ThresholdWasHigh;
  motor1ThresholdWasHigh = aboveThreshold;
  if (!motor1 || loadingPaused || motor1TimedReverseActive) motor1OverCurrentSamples = 0;
  else if (aboveThreshold) {
    if (crossedAboveThreshold) motor1OverCurrentSamples = 0;
    if (motor1OverCurrentSamples < MOTOR1_REVERSE_CONFIRM_SAMPLES) ++motor1OverCurrentSamples;
    if (motor1OverCurrentSamples >= MOTOR1_REVERSE_CONFIRM_SAMPLES) {
      motor1AutoReverseActive = true; motor1TimedReverseActive = true;
      motor1AutoReverseStartedAt = millis(); motor1OverCurrentSamples = 0;
      setBtsMotorPwm(ROAD_BTS_LPWM_PIN, ROAD_BTS_RPWM_PIN, true, !motor1NormalReverse); tripped = true;
    }
  } else motor1OverCurrentSamples = 0;
  portEXIT_CRITICAL(&stateLock);
  if (tripped) Serial.printf("[MOTOR1] Current %.3f A exceeded %.3f A for %u samples; reverse polarity active for %lu ms.\n", currentA, MOTOR1_REVERSE_TRIP_A, MOTOR1_REVERSE_CONFIRM_SAMPLES, static_cast<unsigned long>(MOTOR1_REVERSE_DURATION_MS));
}
void updateMotor1TimedReverse() {
  bool returnedToNormal = false;
  portENTER_CRITICAL(&stateLock);
  if (motor1TimedReverseActive && static_cast<uint32_t>(millis() - motor1AutoReverseStartedAt) >= MOTOR1_REVERSE_DURATION_MS) {
    motor1TimedReverseActive = false; motor1AutoReverseActive = false;
    if (motor1) setBtsMotorPwm(ROAD_BTS_LPWM_PIN, ROAD_BTS_RPWM_PIN, !loadingPaused, motor1NormalReverse);
    returnedToNormal = true;
  }
  portEXIT_CRITICAL(&stateLock);
  if (returnedToNormal) Serial.println("[MOTOR1] Five-second reverse interval ended; normal polarity restored.");
}
void setMotor3(bool on) {
  if (on && !conveyorPwmReady) { Serial.println("[CONVEYOR] PWM unavailable"); return; }
  portENTER_CRITICAL(&stateLock);
  setBtsMotorPwm(CONVEYOR_BTS_LPWM_PIN, CONVEYOR_BTS_RPWM_PIN, on, motor3ReversePolarity); motor3 = on;
  portEXIT_CRITICAL(&stateLock);
}
void applyRemoteConfig(JsonObjectConst config) {
  if (config.isNull()) return;
  const bool newMotor1Reverse = config["motor1_reverse"] | motor1NormalReverse;
  const int newExtractorPwm = constrain(config["extractor_pwm"] | extractorPwmPercent, 1, 100);
  const bool newMotor3Reverse = config["motor3_reverse"] | motor3ReversePolarity;
  // Any legacy heap_reverse setting is ignored: hardware is forward-only.
  const int newTruckPwm = constrain(config["truck_pwm"] | truckPwmPercent, 1, 100);
  const int newConveyorPwm = constrain(config["conveyor_pwm"] | conveyorPwmPercent, 1, 100);
  const int newHeapRunPwm = constrain(config["heap_run_pwm"] | heapRunPwmPercent, 1, 100);
  const int newHeapStartupPwm = constrain(config["heap_startup_pwm"] | heapStartupPwmPercent, 1, 100);
  const uint32_t newHeapBoostMs = static_cast<uint32_t>(constrain(config["heap_startup_seconds"] | static_cast<int>(heapStartupBoostMs / 1000), 0, 120)) * 1000UL;
  bool changed = false;
  bool extractorSettingChanged = false;
  portENTER_CRITICAL(&stateLock);
  if (newMotor1Reverse != motor1NormalReverse) {
    motor1NormalReverse = newMotor1Reverse;
    if (motor1) setBtsMotorPwm(ROAD_BTS_LPWM_PIN, ROAD_BTS_RPWM_PIN, true, motor1AutoReverseActive ? !motor1NormalReverse : motor1NormalReverse);
    changed = true;
  }
  if (newExtractorPwm != extractorPwmPercent) {
    extractorPwmPercent = newExtractorPwm;
    extractorSettingChanged = true;
    changed = true;
  }
  if (newMotor3Reverse != motor3ReversePolarity) {
    motor3ReversePolarity = newMotor3Reverse;
    if (motor3) setBtsMotorPwm(CONVEYOR_BTS_LPWM_PIN, CONVEYOR_BTS_RPWM_PIN, true, motor3ReversePolarity);
    changed = true;
  }
  if (newTruckPwm != truckPwmPercent) {
    truckPwmPercent = newTruckPwm;
    if (motor1 && !loadingPaused) setBtsMotorPwm(ROAD_BTS_LPWM_PIN, ROAD_BTS_RPWM_PIN, true, motor1AutoReverseActive ? !motor1NormalReverse : motor1NormalReverse);
    changed = true;
  }
  if (newConveyorPwm != conveyorPwmPercent) {
    conveyorPwmPercent = newConveyorPwm;
    if (motor3) setBtsMotorPwm(CONVEYOR_BTS_LPWM_PIN, CONVEYOR_BTS_RPWM_PIN, true, motor3ReversePolarity);
    changed = true;
  }
  if (newHeapRunPwm != heapRunPwmPercent) { heapRunPwmPercent = newHeapRunPwm; changed = true; }
  if (newHeapStartupPwm != heapStartupPwmPercent) { heapStartupPwmPercent = newHeapStartupPwm; changed = true; }
  if (newHeapBoostMs != heapStartupBoostMs) { heapStartupBoostMs = newHeapBoostMs; changed = true; }
  if (changed && heapMotor) writeHeapMotor(true);
  portEXIT_CRITICAL(&stateLock);
  // Apply dashboard changes to a running extractor only. Never start it on a settings change.
  if (extractorSettingChanged) writeExtractorOutput(newExtractorPwm, true);
  if (changed) {
    preferences.putBool("m1_reverse", motor1NormalReverse);
    preferences.putInt("ext_pwm_v2", extractorPwmPercent);
    preferences.putBool("m3_reverse", motor3ReversePolarity);
    preferences.putInt("truck_pwm", truckPwmPercent);
    preferences.putInt("conveyor_pwm", conveyorPwmPercent);
    preferences.putInt("heap_run_pwm", heapRunPwmPercent);
    preferences.putInt("heap_start_pwm", heapStartupPwmPercent);
    preferences.putUInt("heap_boost_ms", heapStartupBoostMs);
    Serial.printf("[PWM CONFIG] Truck=%d%% | Conveyor=%d%%\n", truckPwmPercent, conveyorPwmPercent);
    Serial.printf("[CONFIG] Applied: motor directions updated; heap run=%d%% startup=%d%% boost=%lu ms.\n", heapRunPwmPercent, heapStartupPwmPercent, static_cast<unsigned long>(heapStartupBoostMs));
  }
}
uint16_t calculateHeapMedian() {
  uint16_t sorted[HEAP_FILTER_SIZE];
  for (uint8_t i = 0; i < heapSampleCount; ++i) sorted[i] = heapSamplesMm[i];
  for (uint8_t i = 1; i < heapSampleCount; ++i) {
    const uint16_t value = sorted[i]; int j = static_cast<int>(i) - 1;
    while (j >= 0 && sorted[j] > value) { sorted[j + 1] = sorted[j]; --j; }
    sorted[j + 1] = value;
  }
  if (heapSampleCount % 2 == 0) return static_cast<uint16_t>((static_cast<uint32_t>(sorted[heapSampleCount / 2 - 1]) + sorted[heapSampleCount / 2]) / 2U);
  return sorted[heapSampleCount / 2];
}
bool initializeHeapSensor() {
  heapSensor.setTimeout(50);
  if (!heapSensor.init()) { Serial.println("[HEAP] VL53 sensor not detected; retrying shortly."); return false; }
#if USE_VL53L1X
  heapSensor.setDistanceMode(VL53L1X::Short);
#endif
  if (!heapSensor.setMeasurementTimingBudget(33000)) { Serial.println("[HEAP] Could not set VL53 measurement timing budget."); return false; }
  heapSensor.startContinuous(HEAP_SAMPLE_INTERVAL_MS);
  heapSampleIndex = 0; heapSampleCount = 0; heapFilterInitialized = false;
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
  uint16_t distanceMm = 0; bool valid = true;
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
  if (!valid || distanceMm < HEAP_MIN_DISTANCE_MM || distanceMm > HEAP_MAX_DISTANCE_MM || distanceMm == 65535) return;
  if (!heapFilterInitialized || now - lastHeapValidReading > HEAP_STALE_TIMEOUT_MS) {
    heapSampleIndex = 0; heapSampleCount = 0; heapFilterInitialized = false;
  }
  heapSamplesMm[heapSampleIndex] = distanceMm;
  heapSampleIndex = (heapSampleIndex + 1) % HEAP_FILTER_SIZE;
  if (heapSampleCount < HEAP_FILTER_SIZE) ++heapSampleCount;
  heapMedianDistanceMm = calculateHeapMedian();
  if (!heapFilterInitialized) { heapFilteredDistanceMm = heapMedianDistanceMm; heapFilterInitialized = true; }
  else heapFilteredDistanceMm = HEAP_FILTER_ALPHA * heapMedianDistanceMm + (1.0f - HEAP_FILTER_ALPHA) * heapFilteredDistanceMm;
  lastHeapValidReading = now;
  const float distanceCm = heapFilteredDistanceMm / 10.0f;
  const bool calibrated = HEAP_EMPTY_REFERENCE_DISTANCE_CM > 0.0f;
  const float heightCm = calibrated ? HEAP_EMPTY_REFERENCE_DISTANCE_CM - distanceCm : 0.0f;
  const bool heightValid = calibrated && heightCm >= HEAP_MIN_HEIGHT_CM && heightCm <= HEAP_MAX_HEIGHT_CM;
  portENTER_CRITICAL(&stateLock);
  heapEchoValid = true; heapDistanceCm = distanceCm; heapHeightCm = heightCm; heapHeightValid = heightValid;
  portEXIT_CRITICAL(&stateLock);
}

// NEW: non-delaying serial display. No extra I2C transactions.
void printHeapSensorData(uint32_t now) {
  if (now - lastHeapSerialPrint < HEAP_SERIAL_INTERVAL_MS) return;
  lastHeapSerialPrint = now;
  bool motorOn; int pwm;
  portENTER_CRITICAL(&stateLock);
  motorOn = heapMotor; pwm = heapPwmPercent;
  portEXIT_CRITICAL(&stateLock);
  if (!heapSensorOnline) {
    Serial.printf("[TOF] NOT DETECTED | SDA=16 SCL=17 | Heap Motor: %s | PWM: %d%%\n", motorOn ? "ON" : "OFF", pwm);
    return;
  }
  if (!heapEchoValid) {
    Serial.printf("[TOF] NO VALID READING | Last raw: %u mm | Heap Motor: %s | PWM: %d%%\n", static_cast<unsigned>(heapRawDistanceMm), motorOn ? "ON" : "OFF", pwm);
    return;
  }
  char heightText[80];
  if (HEAP_EMPTY_REFERENCE_DISTANCE_CM <= 0.0f) snprintf(heightText, sizeof(heightText), "Not calibrated");
  else snprintf(heightText, sizeof(heightText), "%.2f cm | Height valid: %s", heapHeightCm, heapHeightValid ? "YES" : "NO");
  Serial.printf("[TOF] Raw: %u mm | Median: %u mm | Filtered: %.2f cm | Height: %s | Heap Motor: %s | PWM: %d%%\n",
                static_cast<unsigned>(heapRawDistanceMm), static_cast<unsigned>(heapMedianDistanceMm),
                heapDistanceCm, heightText, motorOn ? "ON" : "OFF", pwm);
  const float reading = heapDistanceCm;
  const float level = constrain((HEAP_EMPTY_DISTANCE_CM - reading) / (HEAP_EMPTY_DISTANCE_CM - HEAP_FULL_DISTANCE_CM), 0.0f, 1.0f);
  Serial.printf("[HEAP LEVEL] %.2f%% | %s\n", level * 100.0f,
    reading >= HEAP_EMPTY_DISTANCE_CM ? "Minimum height reached" : reading <= HEAP_FULL_DISTANCE_CM ? "Maximum height reached" : "Within operating range");
}

bool readInaRegister(uint8_t address, uint8_t reg, uint16_t &value) {
  Wire.beginTransmission(address); Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(address, uint8_t(2)) != 2) return false;
  value = uint16_t(Wire.read()) << 8; value |= uint16_t(Wire.read()); return true;
}
InaReading readIna(uint8_t address, float shuntOhms) {
  uint16_t bus, shunt;
  if (shuntOhms <= 0 || !readInaRegister(address, 2, bus) || !readInaRegister(address, 1, shunt)) return {};
  const float volts = (bus >> 3) * 0.004f;
  const float shuntV = int16_t(shunt) * 0.00001f;
  if (fabsf(shuntV) >= 0.319f || volts + fmaxf(shuntV, 0) > 26.0f) return {};
  return {true, volts, shuntV / shuntOhms};
}
void pollIna(uint32_t now) {
  if (now - lastInaSample < INA_SAMPLE_MS) return;
  lastInaSample = now;
  chainIna = readIna(CHAIN_INA_ADDR, CHAIN_SHUNT_OHMS); laIna = readIna(LA_INA_ADDR, LA_SHUNT_OHMS);
  portENTER_CRITICAL(&stateLock);
  if (chainIna.valid) chainPeak = fmaxf(chainPeak, fabsf(chainIna.amps));
  if (laIna.valid) laPeak = fmaxf(laPeak, fabsf(laIna.amps));
  portEXIT_CRITICAL(&stateLock);
}
void updateTelemetrySnapshot() {
  Telemetry sample;
  portENTER_CRITICAL(&stateLock);
  sample.motor1 = motor1; sample.extractorMotor = extractorMotor; sample.motor3 = motor3; sample.heapMotor = heapMotor;
  sample.extractorOutput = extractorActualPercent;
  sample.truckConfigured = truckPwmPercent; sample.conveyorConfigured = conveyorPwmPercent; sample.heapConfigured = heapRunPwmPercent;
  sample.truckOutput = motor1 && truckPwmReady && !loadingPaused ? truckPwmPercent : 0;
  sample.conveyorOutput = motor3 && conveyorPwmReady ? conveyorPwmPercent : 0;
  sample.heapOutput = heapPwmPercent;
  sample.chainIna = chainIna; sample.laIna = laIna; sample.chainPeak = 0; sample.laPeak = 0;
  sample.heapEchoValid = heapEchoValid; sample.heapHeightValid = heapHeightValid;
  sample.heapCalibrated = HEAP_EMPTY_REFERENCE_DISTANCE_CM > 0.0f;
  sample.heapDistanceCm = heapDistanceCm; sample.heapHeightCm = heapHeightCm;
  latest = sample;
  portEXIT_CRITICAL(&stateLock);
}
JsonObject createReading(JsonArray readings, const char *sensorId, const char *equipment) {
  JsonObject row = readings.createNestedObject();
  row["sensor_id"] = sensorId; row["equipment"] = equipment;
  row.createNestedObject("units"); return row.createNestedObject("values");
}
void addInaTelemetry(JsonArray readings, const char *id, const char *equipment, const InaReading &sample, float peak) {
  JsonObject row = readings.add<JsonObject>(); row["sensor_id"] = id; row["equipment"] = equipment;
  JsonObject units = row["units"].to<JsonObject>();
  units["voltage_v"] = "V"; units["current_a"] = "A"; units["peak_current_a"] = "A"; units["power_w"] = "W";
  JsonObject values = row["values"].to<JsonObject>(); values["sensor_fault"] = !sample.valid;
  if (sample.valid) {
    values["current_a"] = sample.amps; values["peak_current_a"] = peak;
    values["voltage_v"] = sample.volts; values["power_w"] = sample.volts * sample.amps;
  }
}
String timestampIst() {
  struct tm timeInfo; if (!getLocalTime(&timeInfo, 50)) return "";
  char buffer[32]; strftime(buffer, sizeof(buffer), "%Y-%m-%dT%H:%M:%S+05:30", &timeInfo); return String(buffer);
}
String telemetryJson(const Telemetry &sample) {
  if (sequenceNumber >= sequenceBlockEnd) { sequenceBlockEnd = sequenceNumber + 1024; preferences.putULong64("sequence_end", sequenceBlockEnd); }
  ++sequenceNumber;
  JsonDocument document; document["device_id"] = DEVICE_ID; document["sequence"] = sequenceNumber;
  document["firmware"] = "mineops-pwm-remote-4";
  String timestamp = timestampIst(); if (timestamp.length()) document["timestamp"] = timestamp;
  JsonArray readings = document.createNestedArray("readings");
  JsonObject truckReading = createReading(readings, "MOTOR_01", "conveyor");
  truckReading["commanded_on"] = sample.motor1;
  truckReading["pwm_percent"] = sample.truckOutput;
  truckReading["configured_pwm"] = sample.truckConfigured;
  JsonObject extractorReading = createReading(readings, "MOTOR_02", "stacker");
  extractorReading["commanded_on"] = sample.extractorMotor;
  extractorReading["pwm_percent"] = sample.extractorOutput;
  JsonObject conveyorReading = createReading(readings, "MOTOR_03", "stone");
  conveyorReading["commanded_on"] = sample.motor3;
  conveyorReading["pwm_percent"] = sample.conveyorOutput;
  conveyorReading["configured_pwm"] = sample.conveyorConfigured;
  JsonObject heapReading = createReading(readings, "MOTOR_04", "heap");
  heapReading["commanded_on"] = sample.heapMotor;
  heapReading["pwm_percent"] = sample.heapOutput;
  heapReading["configured_pwm"] = sample.heapConfigured;
  JsonObject heightReading = readings.add<JsonObject>();
  heightReading["sensor_id"] = "HEAP_HEIGHT_01"; heightReading["equipment"] = "heap";
  JsonObject heightUnits = heightReading["units"].to<JsonObject>(); heightUnits["height_cm"] = "cm"; heightUnits["distance_cm"] = "cm";
  JsonObject heightValues = heightReading["values"].to<JsonObject>();
  heightValues["calibrated"] = sample.heapCalibrated; heightValues["height_valid"] = sample.heapHeightValid;
  heightValues["sensor_fault"] = !sample.heapEchoValid || (sample.heapCalibrated && !sample.heapHeightValid);
  if (sample.heapEchoValid) heightValues["distance_cm"] = sample.heapDistanceCm;
  if (sample.heapHeightValid) heightValues["height_cm"] = sample.heapHeightCm;
  addInaTelemetry(readings, "INA219_44", "conveyor", sample.chainIna, sample.chainPeak);
  addInaTelemetry(readings, "INA219_40", "heap", sample.laIna, sample.laPeak);
  String body; serializeJson(document, body); return body;
}

bool beginHttp(HTTPClient &http, WiFiClient &plain, WiFiClientSecure &secure, const String &url) {
  if (url.startsWith("https://")) {
    if (!ROOT_CA[0]) { logBackendIssue("HTTPS needs a trusted root certificate in ROOT_CA."); return false; }
    secure.setCACert(ROOT_CA); return http.begin(secure, url);
  }
  return http.begin(plain, url);
}
bool parseSequenceHeader(const String &header, uint64_t &sequence) {
  if (header.isEmpty()) return false;
  uint64_t parsed = 0;
  for (size_t i=0; i<header.length(); ++i) {
    char c=header[i]; if(c<'0'||c>'9') return false;
    uint64_t digit=c-'0'; if(parsed>(UINT64_MAX-digit)/10) return false;
    parsed=parsed*10+digit;
  }
  if(!parsed) return false; sequence=parsed; return true;
}
int postJson(const String &path, const String &body, uint64_t *nextSequence) {
  if(WiFi.status()!=WL_CONNECTED) { logBackendIssue("Wi-Fi disconnected."); return -1; }
  WiFiClient plain; WiFiClientSecure secure; HTTPClient http;
  http.setReuse(false); http.useHTTP10(true); http.setConnectTimeout(5000); http.setTimeout(5000);
  if(!beginHttp(http,plain,secure,String(API_BASE)+path)) return -1;
  if(nextSequence) { const char *headers[]={"X-Next-Sequence"}; http.collectHeaders(headers,1); }
  http.addHeader("Content-Type","application/json"); http.addHeader("X-Device-Token",DEVICE_TOKEN);
  int status=http.POST(body);
  if(status==409 && nextSequence) {
    String header=http.header("X-Next-Sequence");
    if(!parseSequenceHeader(header,*nextSequence)) { JsonDocument reply; if(!deserializeJson(reply,http.getString())) *nextSequence=reply["next_sequence"] | uint64_t(0); }
  }
  http.end();
  if(status<200||status>=300) { if(status<0) logNetworkState("POST",status); logBackendIssue(String("POST ")+path+" returned HTTP "+status); }
  return status;
}
void postTelemetry() {
  Telemetry sample;
  portENTER_CRITICAL(&stateLock);
  sample=latest; sample.chainPeak=fmaxf(chainPeak,fabsf(sample.chainIna.amps)); sample.laPeak=fmaxf(laPeak,fabsf(sample.laIna.amps)); chainPeak=0; laPeak=0;
  portEXIT_CRITICAL(&stateLock);
  uint64_t nextSequence=0; int status=postJson("/device/telemetry",telemetryJson(sample),&nextSequence);
  if(status>=200&&status<300) Serial.printf("[TELEMETRY] Accepted motor states at sequence %llu.\n",(unsigned long long)sequenceNumber);
  else if(status==409 && nextSequence>0) { sequenceNumber=nextSequence-1; sequenceBlockEnd=sequenceNumber; preferences.putULong64("sequence_end",sequenceBlockEnd); Serial.println("[TELEMETRY] Sequence resynchronized."); }
}
void acknowledge(const String &commandId,bool success,const char *message) {
  JsonDocument result; result["command_id"]=commandId; result["success"]=success; result["result"]["message"]=message;
  String body; serializeJson(result,body); int status=postJson(String("/device/")+DEVICE_ID+"/command-result",body,nullptr);
  if(status>=200&&status<300) Serial.printf("[COMMAND] Acknowledged %s (%s).\n",commandId.c_str(),success?"success":"rejected");
  else logBackendIssue("Could not deliver command result.");
}
bool commandIsValid(const char *equipment,const char *action) {
  if(!strcmp(equipment,"controller")&&!strcmp(action,"restart")) return true;
  if(!strcmp(action,"loading_pause")) return !strcmp(equipment,"conveyor");
  return (!strcmp(equipment,"conveyor")||!strcmp(equipment,"stacker")||!strcmp(equipment,"stone")||!strcmp(equipment,"heap")) && (!strcmp(action,"start")||!strcmp(action,"stop"));
}
bool runMotor(const char *equipment,const char *action) {
  bool on=!strcmp(action,"start");
  if(!strcmp(equipment,"conveyor")) { if(on && !truckPwmReady) return false; setMotor1(on); }
  else if(!strcmp(equipment,"stacker")) { if(on && !extractorPwmReady) return false; setExtractorMotor(on); }
  else if(!strcmp(equipment,"stone")) { if(on && !conveyorPwmReady) return false; setMotor3(on); }
  else if(!strcmp(equipment,"heap")) return setAuxMotor(on);
  return true;
}
void processCommands() {
  if(WiFi.status()!=WL_CONNECTED) return;
  WiFiClient plain; WiFiClientSecure secure; HTTPClient http;
  http.setReuse(false); http.useHTTP10(true); http.setConnectTimeout(5000); http.setTimeout(5000);
  if(!beginHttp(http,plain,secure,String(API_BASE)+"/device/"+DEVICE_ID+"/commands")) return;
  http.addHeader("X-Device-Token",DEVICE_TOKEN); int status=http.GET(); String body=status>=200&&status<300?http.getString():""; http.end();
  if(status<200||status>=300) { if(status<0) logNetworkState("GET commands",status); logBackendIssue(String("Command poll returned HTTP ")+status); return; }
  JsonDocument document; if(deserializeJson(document,body)) { logBackendIssue("Could not parse command response."); return; }
  applyRemoteConfig(document["config"].as<JsonObjectConst>());
  for(JsonObject command:document["commands"].as<JsonArray>()) {
    String commandId=command["command_id"] | ""; if(commandId.isEmpty()) continue;
    const char *equipment=command["equipment"] | ""; const char *action=command["action"] | "";
    if(!commandIsValid(equipment,action)) { acknowledge(commandId,false,"Unsupported equipment/action."); continue; }
    if(commandId==lastExecutedCommand) { acknowledge(commandId,true,"Duplicate safely suppressed; output was not changed."); continue; }
    Serial.printf("[COMMAND] Received %s: %s %s.\n",commandId.c_str(),equipment,action);
    if(!strcmp(equipment,"controller")&&!strcmp(action,"restart")) {
      setMotor1(false); setExtractorMotor(false); setMotor3(false); setAuxMotor(false);
      lastExecutedCommand=commandId; preferences.putString("last_command",commandId);
      acknowledge(commandId,true,"All motor outputs turned off; ESP32 rebooting now."); delay(300); esp_restart(); return;
    }
    if(!strcmp(action,"loading_pause")) {
      const char *reason=pauseForLoading(); const char *message=reason?reason:"Chain paused for 10 seconds.";
      if(!reason) { lastExecutedCommand=commandId; preferences.putString("last_command",commandId); }
      acknowledge(commandId,!reason,message); continue;
    }
    if(!runMotor(equipment,action)) { acknowledge(commandId,false,"Motor command failed: PWM output unavailable."); continue; }
    lastExecutedCommand=commandId; preferences.putString("last_command",commandId);
    acknowledge(commandId,true,"Motor output applied; physical movement was not verified.");
  }
}
void telemetryTask(void *) {
  WiFi.mode(WIFI_STA); WiFi.setSleep(false); WiFi.setAutoReconnect(true); WiFi.begin(WIFI_SSID,WIFI_PASSWORD);
  bool useTls=String(API_BASE).startsWith("https://"); configTime(19800,0,"pool.ntp.org","time.google.com");
  for(;;) {
    if(WiFi.status()==WL_CONNECTED) {
      if(!wifiPreviouslyConnected) { Serial.print("[WIFI] Connected; IP: "); Serial.println(WiFi.localIP()); wifiPreviouslyConnected=true; }
      if(!useTls||time(nullptr)>1700000000) {
        unsigned long now=millis(); if(now-lastCommandPoll>=COMMAND_POLL_INTERVAL_MS) { lastCommandPoll=now; processCommands(); }
        if(millis()-lastTelemetry>=TELEMETRY_INTERVAL_MS) { postTelemetry(); lastTelemetry=millis(); }
      } else logBackendIssue("Waiting for clock sync before HTTPS connection.");
    } else {
      if(wifiPreviouslyConnected) { Serial.println("[WIFI] Disconnected."); wifiPreviouslyConnected=false; }
      if(millis()-lastWifiAttempt>=5000) { lastWifiAttempt=millis(); WiFi.reconnect(); }
    }
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}
bool attachDrivePwm(uint8_t a, uint8_t b) {
  bool ar = ledcAttach(a, DRIVE_PWM_FREQUENCY, DRIVE_PWM_RESOLUTION);
  bool br = ledcAttach(b, DRIVE_PWM_FREQUENCY, DRIVE_PWM_RESOLUTION);
  if (ar && br) { ledcWrite(a, 0); ledcWrite(b, 0); return true; }
  if (ar) ledcDetach(a);
  if (br) ledcDetach(b);
  pinMode(a, OUTPUT); digitalWrite(a, LOW);
  pinMode(b, OUTPUT); digitalWrite(b, LOW);
  return false;
}

void setup() {
  digitalWrite(HEAP_RPWM_PIN, LOW);
  pinMode(HEAP_RPWM_PIN, OUTPUT);
  Serial.begin(115200); Serial.printf("[BOOT] MineOps motor controller; reset reason: %s.\n",resetReasonName(esp_reset_reason()));
  preferences.begin("mineops",false);
  motor1NormalReverse=preferences.getBool("m1_reverse",false);
  extractorPwmPercent=constrain(preferences.getInt("ext_pwm_v2",100),1,100);
  motor3ReversePolarity=preferences.getBool("m3_reverse",DEFAULT_MOTOR3_REVERSE_POLARITY);
  truckPwmPercent=constrain(preferences.getInt("truck_pwm",DEFAULT_TRUCK_PWM_PERCENT),1,100);
  conveyorPwmPercent=constrain(preferences.getInt("conveyor_pwm",DEFAULT_COAL_CONVEYOR_PWM_PERCENT),1,100);
  heapRunPwmPercent=constrain(preferences.getInt("heap_run_pwm",DEFAULT_HEAP_ON_PWM_PERCENT),1,100);
  heapStartupPwmPercent=constrain(preferences.getInt("heap_start_pwm",DEFAULT_HEAP_STARTUP_PWM_PERCENT),1,100);
  heapStartupBoostMs=constrain(preferences.getUInt("heap_boost_ms",DEFAULT_HEAP_STARTUP_BOOST_MS),0UL,120000UL);
  digitalWrite(ROAD_BTS_LPWM_PIN, LOW); digitalWrite(ROAD_BTS_RPWM_PIN, LOW);
  digitalWrite(CONVEYOR_BTS_LPWM_PIN, LOW); digitalWrite(CONVEYOR_BTS_RPWM_PIN, LOW);
  pinMode(ROAD_BTS_LPWM_PIN, OUTPUT); pinMode(ROAD_BTS_RPWM_PIN, OUTPUT);
  pinMode(CONVEYOR_BTS_LPWM_PIN, OUTPUT); pinMode(CONVEYOR_BTS_RPWM_PIN, OUTPUT);
  digitalWrite(EXTRACTOR_BTS_RPWM_PIN, LOW);
  pinMode(EXTRACTOR_BTS_RPWM_PIN, OUTPUT);
  extractorPwmAttached = ledcAttach(EXTRACTOR_BTS_RPWM_PIN, DRIVE_PWM_FREQUENCY, DRIVE_PWM_RESOLUTION);
  if (extractorPwmAttached) ledcWrite(EXTRACTOR_BTS_RPWM_PIN, 0);
  else { pinMode(EXTRACTOR_BTS_RPWM_PIN, OUTPUT); digitalWrite(EXTRACTOR_BTS_RPWM_PIN, LOW); }
  extractorMutex = xSemaphoreCreateMutex();
  extractorPwmReady = extractorMutex != nullptr && extractorPwmAttached;
  Serial.printf("[GPIO] Extractor BTS7960 GPIO32 RPWM: %s (LPWM -> GND)\n", extractorPwmReady ? "READY" : "FAILED");
  truckPwmReady = attachDrivePwm(ROAD_BTS_LPWM_PIN, ROAD_BTS_RPWM_PIN);
  conveyorPwmReady = attachDrivePwm(CONVEYOR_BTS_LPWM_PIN, CONVEYOR_BTS_RPWM_PIN);
  Serial.printf("[PWM] Truck: %s | Coal conveyor: %s | Truck duty: %d%% | Conveyor duty: %d%%\n", truckPwmReady ? "READY" : "FAILED", conveyorPwmReady ? "READY" : "FAILED", truckPwmPercent, conveyorPwmPercent);
  setMotor1(false); setExtractorMotor(false); setMotor3(false);
  // Heap single-direction BTS7960 initialization: one PWM channel only.
  digitalWrite(HEAP_RPWM_PIN, LOW);
  pinMode(HEAP_RPWM_PIN, OUTPUT);
  heapPwmReady = ledcAttach(HEAP_RPWM_PIN, HEAP_PWM_FREQUENCY, HEAP_PWM_RESOLUTION);
  if (heapPwmReady) {
    if (!ledcWrite(HEAP_RPWM_PIN, 0)) {
      ledcDetach(HEAP_RPWM_PIN);
      heapPwmReady = false;
    }
  }
  if (!heapPwmReady) {
    pinMode(HEAP_RPWM_PIN, OUTPUT);
    digitalWrite(HEAP_RPWM_PIN, LOW);
    Serial.println("[HEAP] GPIO23 PWM setup failed.");
  } else {
    Serial.println("[HEAP] GPIO23 RPWM READY (LPWM -> GND)");
  }
  setAuxMotor(false);
  Wire.begin(INA_SDA_PIN,INA_SCL_PIN); Wire.setTimeOut(20);
  heapI2CBus.begin(HEAP_SDA_PIN,HEAP_SCL_PIN,400000); heapI2CBus.setTimeOut(20); heapSensor.setBus(&heapI2CBus); lastHeapInitAttempt=millis(); heapSensorOnline=initializeHeapSensor();
  sequenceNumber=preferences.getULong64("sequence_end",0); sequenceBlockEnd=sequenceNumber; lastExecutedCommand=preferences.getString("last_command","");
  Serial.println("Serial test: 1/2 Truck ON/OFF; 3/4 Extractor ON/OFF; 5/6 Conveyor ON/OFF; 7/8 Heap ON/OFF; 0 All OFF.");
  Serial.printf("[CONFIG] Backend API: %s\n",API_BASE);
  if(HEAP_EMPTY_REFERENCE_DISTANCE_CM<=0) Serial.println("[TOF] Calibration required for height; distance available.");
  if(xTaskCreate(telemetryTask,"mineops-network",8192,nullptr,1,nullptr)!=pdPASS) Serial.println("[ERROR] Network task unavailable.");
}
void handleSerialCommand(String cmd) {
  cmd.trim();
  cmd.toUpperCase();
  if (cmd == "ON") { writeExtractorOutput(100, false); return; }
  if (cmd == "OFF") { setExtractorMotor(false); return; }
  if (cmd.startsWith("PWM ")) {
    String value = cmd.substring(4); value.trim();
    bool valid = value.length() > 0 && value.length() <= 3;
    for (unsigned int i = 0; i < value.length(); i++)
      if (value[i] < '0' || value[i] > '9') valid = false;
    if (valid && value.toInt() <= 100) setExtractorPWM(value.toInt());
    else Serial.println("Use PWM 0-100");
    return;
  }
  // Bare values 9-100 select extractor PWM; single digits retain motor shortcuts.
  bool numeric = cmd.length() > 0 && cmd.length() <= 3;
  for (unsigned int i = 0; i < cmd.length(); i++)
    if (cmd[i] < '0' || cmd[i] > '9') numeric = false;
  if (numeric && cmd.length() > 1 && cmd.toInt() <= 100) {
    setExtractorPWM(cmd.toInt()); return;
  }
  if (numeric && cmd.length() == 1 && cmd.toInt() == 9) {
    setExtractorPWM(9); return;
  }
  if (cmd.length() != 1) { if (cmd.length()) Serial.println("Use 1-8, 0, ON, OFF or PWM 0-100"); return; }
  switch (cmd[0]) {
      case '1': setMotor1(true); break; case '2': setMotor1(false); break;
      case '3': setExtractorMotor(true); break; case '4': setExtractorMotor(false); break;
      case '5': setMotor3(true); break; case '6': setMotor3(false); break;
      case '7': setAuxMotor(true); break; case '8': setAuxMotor(false); break;
      case '0': setMotor1(false); setExtractorMotor(false); setMotor3(false); setAuxMotor(false); break;
  }
}
void loop() {
  static String serialLine;
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == 10 || ch == 13) { // LF or CR
      if (serialLine.length()) { handleSerialCommand(serialLine); serialLine = ""; }
    } else if (serialLine.length() < 32) serialLine += ch;
    else serialLine = "";
  }
  uint32_t now=millis(); updateLoadingPause();
  if(!heapSensorOnline&&now-lastHeapInitAttempt>=HEAP_INIT_RETRY_MS) { lastHeapInitAttempt=now; heapSensorOnline=initializeHeapSensor(); }
  if(heapFilterInitialized&&now-lastHeapValidReading>HEAP_STALE_TIMEOUT_MS) {
    portENTER_CRITICAL(&stateLock); heapEchoValid=false; heapHeightValid=false; portEXIT_CRITICAL(&stateLock); heapFilterInitialized=false; heapSampleCount=0;
  }
  sampleHeapHeight(now); pollIna(now); processMotor1CurrentThreshold(); updateMotor1TimedReverse(); updateHeapMotorPwm(); updateTelemetrySnapshot(); printHeapSensorData(now); delay(1);
}
