// =====================================================================================================================
// Stride node runtime (shared by the hub and both shins; the role comes from NodeConfig in the sketch's secrets.h)
//
// Tasks and data flow
//   core 1  imuTask   woken by a hardware esp_timer at imuHz (104 Hz hub, 208 Hz shins); reads the LSM6DS3 (and the
//                     MMC5603 at ~100 Hz on the right shin) and pushes fixed-size records into the Logger. Never blocks.
//   core 1  fsrTask   shins only: samples the FSR at 1 kHz, adapts the contact thresholds to this foot's range every 3 s,
//                     logs contact/lift-off edges and sends a MsgStep to the hub at every initial contact.
//   core 0  Logger    writer task (SMLogger.cpp) appends full 4 KB blocks to LittleFS, so flash latency never reaches
//                     the sampling tasks.
//   core 0  cloudTask hub only: HTTPS to Firebase. Writes /live (2 s idle, 10 s running), polls /control/cmd
//                     (1 s / 3 s), relays step events and pose packets, and starts auto-sync on home Wi-Fi.
//   loop()            ESP-NOW receive handling, command execution, beacons (hub), linking and status (shins),
//                     calibration completion, USB console commands.
//
// Body network (ESP-NOW, SMLink.cpp): the hub sends commands (acked, retried) and 1 Hz clock beacons; shins send status
// (1 s idle, 5 s running), step events, and 10 Hz pose packets only while the app's Live view asks for them.
// Raw sensor data never crosses the radio: it is logged on each node and uploaded after the run (uploadAll).
// =====================================================================================================================
#include <Preferences.h>
#include <LittleFS.h>
#include <sys/time.h>
#include "Stride.h"
#include <WiFi.h>
#include <Wire.h>
#include <esp_timer.h>
#include <esp_heap_caps.h>
#include <MD5Builder.h>
#include <base64.h>
#include <math.h>
#include <esp_system.h>
#include "SMCloud.h"
#include "SMLink.h"
#include "SMLogger.h"
#include "SMSensors.h"
#include "SMUtil.h"

namespace sm {

// ======================= state =======================
static const NodeConfig* C = nullptr;
static Logger logger;
static Imu imu;
static Mag mag;
static volatile uint8_t state = ST_BOOT;
static bool isHub = false;
static bool offline = false;   // hub: USB-Serial control, no Wi-Fi

// live values from the sampling tasks (read by status builders)
static volatile uint16_t fsrRaw = 0, battMv = 0, fsrShow = 0, fsrMinShow = 0, fsrThrOnG = 0, fsrThrOffG = 0;   // fsrShow = max over the last second (for status/Serial)
static volatile bool fsrContact = false;
static volatile uint16_t amaxMg = 0, gmaxDps = 0, bmag10 = 0;
static volatile uint16_t gmaxSecDps = 0;  // hub auto-stop
static volatile uint32_t samples = 0, contacts = 0;
static volatile uint32_t beaconsRx = 0, lastBeaconSeq = 0;
static int pendingCache = 0;
static String lastSessionMeta;

static TaskHandle_t imuTaskH = nullptr, fsrTaskH = nullptr;

// shin link state
static bool linked = false;
static uint32_t lastHubMs = 0;
static volatile bool uploadRequested = false;
static uint32_t lastCmdIdSeen = 0;

// hub state
struct ShinInfo { NodeStatus st; uint32_t seenMs; bool valid; };
static ShinInfo shin[ROLE_COUNT];
static portMUX_TYPE shMux = portMUX_INITIALIZER_UNLOCKED;
struct CloudCmd { uint32_t id; uint8_t cmd; char label[24]; int64_t tsMs; };
struct CmdResult { uint32_t id; uint8_t cmd; char sessionId[24]; bool ok[ROLE_COUNT]; bool tried[ROLE_COUNT]; };
static QueueHandle_t cmdQ = nullptr, resQ = nullptr;
static volatile bool hubUploadRequested = false;
static uint32_t beaconSeq = 0;

// live step streaming
static QueueHandle_t stepQ = nullptr;   // shin: fsrTask -> shinLoop
struct StepRow { uint8_t role; int8_t rssi; uint32_t seq; int64_t icUtcMs, rxUtcMs; uint16_t lagMs, stanceMs, strideMs, fsrPeak, thrOn, thrOff; uint32_t contacts; };
static StepRow stepRing[64];
static volatile uint16_t stepHead = 0, stepTail = 0;
static uint32_t stillSeconds = 0;

// ---- base posture calibration ("calibrate" command): mean gravity direction + gyro bias while standing still
static volatile bool calActive = false, calFinish = false;
static volatile uint32_t calN = 0;
static float calSum[6] = {0}, calGyroPeak = 0;
static float baseG[3] = {0, 0, 0}, gyroBias[3] = {0, 0, 0};   // unit gravity vector (sensor frame), bias in deg/s
static bool baseOk = false;
static uint8_t calState = 0, calStillDps = 0;
static uint32_t calAtMs = 0; static int64_t calAtUtc = 0;
static float lpG[3] = {0, 0, 1000};                            // low-passed accelerometer (mg) for live tilt
static volatile bool poseOn = false; static volatile uint32_t poseUntil = 0;   // app Live view: stream pose
static volatile uint16_t poseGyroPeak = 0;
struct PoseRow { MsgPose m; uint32_t at; bool valid; };
static PoseRow poses[3];
// Build a 10 Hz pose packet for the app's Live view: low-passed gravity, stored base posture, FSR, |B|, peak gyro.
static MsgPose buildPose() {
  MsgPose m = {};
  for (int i = 0; i < 3; i++) { m.g[i] = (int16_t)lpG[i]; m.b[i] = baseOk ? (int16_t)(baseG[i] * 10000) : 0; }
  m.fsr = fsrRaw; m.bmag10 = bmag10; m.gyroDps = poseGyroPeak; m.contact = fsrContact ? 1 : 0;
  poseGyroPeak = 0;
  return m;
}
// True while the app has asked for the pose stream recently (it renews the request every 30 s; it expires on its own).
static bool poseActive() { return poseOn && (int32_t)(poseUntil - millis()) > 0; }
// Load the calibrated base posture (gravity direction + gyro bias) from NVS at boot, if one was stored.
static void loadBase() {
  Preferences pr; pr.begin("stridecal", true);
  if (pr.isKey("g0")) {
    baseG[0] = pr.getFloat("g0"); baseG[1] = pr.getFloat("g1"); baseG[2] = pr.getFloat("g2");
    gyroBias[0] = pr.getFloat("b0"); gyroBias[1] = pr.getFloat("b1"); gyroBias[2] = pr.getFloat("b2");
    calAtUtc = pr.getLong64("at", 0); baseOk = true; calState = 2;
  }
  pr.end();
}
// Calibration state as JSON for meta.json and the status, so the analysis knows the base posture used.
static String calJson() {
  if (!baseOk) return "null";
  char b[220];
  snprintf(b, sizeof b, "{\"g\":[%.4f,%.4f,%.4f],\"gyroBiasDps\":[%.3f,%.3f,%.3f],\"atUtcMs\":%lld,\"stillPeakDps\":%u}",
           baseG[0], baseG[1], baseG[2], gyroBias[0], gyroBias[1], gyroBias[2], (long long)calAtUtc, calStillDps);
  return String(b);
}
// Angle (deg) between the current low-passed gravity direction and the calibrated base: shows strap slip live.
static float tiltDeg() {
  if (!baseOk) return -1;
  float n = sqrtf(lpG[0] * lpG[0] + lpG[1] * lpG[1] + lpG[2] * lpG[2]);
  if (n < 1) return -1;
  float d = (lpG[0] * baseG[0] + lpG[1] * baseG[1] + lpG[2] * baseG[2]) / n;
  d = d > 1 ? 1 : d < -1 ? -1 : d;
  return acosf(d) * 57.29578f;
}

// ======================= helpers =======================
static void setState(uint8_t s) {
  if (state != s) Serial.printf("[node] state %s -> %s\n", stateName(state), stateName(s));
  state = s;
}

static uint16_t readBatteryMv() {
  if (C->vbatPin < 0) return 0;
  uint32_t s = 0;
  for (int i = 0; i < 8; i++) s += analogReadMilliVolts(C->vbatPin);
  return (uint16_t)(C->vbatScale * s / 8);
}

// Log a named mark (calibration step, run_start, run_stop...) with its local time; the analysis segments on these.
static void pushMark(const char* label, int64_t tUs) {
  MarkRec m = {};
  m.tUs = tUs;
  strncpy(m.label, label, sizeof m.label - 1);
  logger.push(S_MARK, tUs, &m);
  Serial.printf("[node] mark %s\n", label);
}

// Snapshot of this node for the hub and the app: battery, flash, sensor checks, peaks since the last status,
// FSR thresholds, link counters and calibration state. resetPeaks clears the peak trackers after sending.
static NodeStatus buildStatus(bool resetPeaks) {
  NodeStatus s = {};
  s.role = C->role; s.state = state;
  uint16_t f = 0;
  if (imu.ok()) f |= F_IMU_OK;
  if (mag.ok()) f |= F_MAG_OK;
  if (C->hasMag) f |= F_HAS_MAG;
  if (C->fsrPin >= 0) f |= F_HAS_FSR;
  if (fsrContact) f |= F_FSR_CONTACT;
  if (logger.full()) f |= F_FLASH_FULL;
  if (cloud.wifiUp()) f |= F_WIFI;
  if (cloud.signedIn()) f |= F_CLOUD;
  if (utcValid()) f |= F_TIME;
  if (isHub || linked) f |= F_LINKED;
  s.flags = f;
  s.battMv = battMv;
  s.flashFreeKb = logger.freeKb(); s.flashTotalKb = logger.totalKb();
  s.fsrMin = fsrMinShow; s.fsrThrOn = fsrThrOnG; s.fsrThrOff = fsrThrOffG;
  s.fsrRaw = fsrShow; s.amaxMg = amaxMg; s.gmaxDps = gmaxDps; s.bmag10 = bmag10;
  if (resetPeaks) { amaxMg = 0; gmaxDps = 0; }
  s.samples = samples; s.drops = logger.drops();
  s.beaconsRx = beaconsRx; s.lastBeaconSeq = lastBeaconSeq;
  s.contacts = (uint16_t)contacts; s.pendingSessions = (uint8_t)min(pendingCache, 255);
  s.rssi = isHub ? 0 : radio.lastRssi[ROLE_HUB];
  strncpy(s.sessionId, logger.isOpen() ? logger.sessionId().c_str() : "", sizeof s.sessionId - 1);
  float tl = tiltDeg();
  s.tiltCdeg = tl < 0 ? -1 : (int16_t)min(tl * 100.0f, 32000.0f);
  s.calAgeMin = calAtMs ? (uint16_t)min<uint32_t>((millis() - calAtMs) / 60000, 65534) : (baseOk ? 65534 : 65535);
  s.calState = calActive ? 1 : calState; s.calStillDps = calStillDps;
  return s;
}

// meta.json for a session: node identity, firmware, rates, the UTC/local clock pair from the new-session command,
// calibration, and (when final) sample and drop counts. Written at open and rewritten at close.
static String metaJson(const MsgCmd& c, int64_t localUs, bool final) {
  String j = "{";
  j += "\"sessionId\":\"" + logger.sessionId() + "\",";
  j += "\"role\":\"" + String(roleName(C->role)) + "\",";
  j += "\"fw\":\"" + String(FW_VERSION) + "\",";
  j += "\"imu\":\"" + String(imu.name()) + "\",";
  j += "\"imuHz\":" + String(C->imuHz) + ",";
  j += "\"mag\":" + String(mag.ok() ? "true" : "false") + ",";
  j += "\"fsr\":" + String(C->fsrPin >= 0 ? "true" : "false") + ",";
  j += "\"utcMsAtHubUs\":" + String((long long)c.utcMs) + ",";
  j += "\"hubUs\":" + String((long long)c.hubUs) + ",";
  j += "\"localUsAtCmd\":" + String((long long)localUs) + ",";
  j += "\"timeSource\":\"" + String(utcValid() ? "ntp" : "web") + "\",";
  j += "\"units\":{\"acc\":\"mg\",\"gyro\":\"0.1dps\",\"mag\":\"0.1uT\",\"fsr\":\"adc12\",\"t\":\"us esp_timer\"},";
  j += "\"calibration\":" + calJson();
  if (final) {
    j += ",\"endLocalUs\":" + String((long long)nowUs());
    j += ",\"samples\":" + String((unsigned long)samples);
    j += ",\"drops\":" + String((unsigned long)logger.drops());
    j += ",\"beaconsRx\":" + String((unsigned long)beaconsRx);
    j += ",\"contacts\":" + String((unsigned long)contacts);
    j += ",\"flashFull\":" + String(logger.full() ? "true" : "false");
  }
  return j + "}";
}

// ======================= sampling =======================
static void IRAM_ATTR notifyTask(void* arg) { xTaskNotifyGive((TaskHandle_t)arg); }

// Sampling task (core 1): one IMU read per timer tick, magnetometer every 2nd tick on 208 Hz nodes. Also keeps a
// slow low-pass of gravity for tilt/pose, accumulates the 4 s calibration window, and tracks peaks for the status.
static void imuTask(void*) {
  uint32_t k = 0, secT = millis();
  uint16_t secPeak = 0;
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    int64_t t = nowUs();
    ImuRec r;
    int16_t ax, ay, az, gx, gy, gz;
    if (imu.read(ax, ay, az, gx, gy, gz)) {
      r.ax = ax; r.ay = ay; r.az = az; r.gx = gx; r.gy = gy; r.gz = gz;
      r.dtUs = 0; r.fsr = fsrRaw;
      if (logger.push(S_IMU, t, &r)) samples++;
      lpG[0] += 0.02f * (ax - lpG[0]); lpG[1] += 0.02f * (ay - lpG[1]); lpG[2] += 0.02f * (az - lpG[2]);
      if (calActive) {
        calSum[0] += ax; calSum[1] += ay; calSum[2] += az; calSum[3] += gx; calSum[4] += gy; calSum[5] += gz;
        float gp = sqrtf((float)gx * gx + (float)gy * gy + (float)gz * gz) / 10.0f;
        if (gp > calGyroPeak) calGyroPeak = gp;
        if (++calN >= 4u * C->imuHz) { calActive = false; calFinish = true; }   // 4 s window
      }
      float a = sqrtf((float)r.ax * r.ax + (float)r.ay * r.ay + (float)r.az * r.az);
      float g = sqrtf((float)r.gx * r.gx + (float)r.gy * r.gy + (float)r.gz * r.gz) / 10.0f;
      if (a > amaxMg) amaxMg = (uint16_t)min(a, 65535.0f);
      if (g > gmaxDps) gmaxDps = (uint16_t)min(g, 65535.0f);
      if (g > secPeak) secPeak = (uint16_t)min(g, 65535.0f);
      if (g > poseGyroPeak) poseGyroPeak = (uint16_t)min(g, 65535.0f);
    }
    if (C->hasMag && mag.ok() && (k % (C->imuHz > 150 ? 2 : 1)) == 0) {  // ~100 Hz
      MagRec m;
      int16_t mx, my, mz;
      if (mag.read(mx, my, mz)) {
        m.mx = mx; m.my = my; m.mz = mz; m.dtUs = 0;
        logger.push(S_MAG, t, &m);
        bmag10 = (uint16_t)min(sqrtf((float)m.mx * m.mx + (float)m.my * m.my + (float)m.mz * m.mz), 65535.0f);
      }
    }
    if (millis() - secT >= 1000) { gmaxSecDps = secPeak; secPeak = 0; secT = millis(); }
    if (C->fsrPin < 0 && (k % (5u * C->imuHz)) == 0) battMv = readBatteryMv();  // hub: battery here
    k++;
  }
}

// FSR task (shins, core 1, 1 kHz): edge detection with hysteresis and adaptive thresholds (75 % / 55 % of the
// recent range, the v2 detector), logs every edge and sends a MsgStep at each initial contact.
static void fsrTask(void*) {
  uint16_t thrOn = 1500, thrOff = 1000;           // replaced by adaptive values once the foot loads/unloads
  uint16_t winMin = 4095, winMax = 0; uint32_t n = 0;
  uint8_t pend = 0; int64_t pendT = 0; uint16_t pendV = 0;
  bool contact = false;
  uint16_t peak1s = 0, low1s = 4095, n1s = 0;
  int64_t lastIc = 0; uint16_t lastStanceMs = 0, stancePeak = 0, lastPeak = 0; uint32_t stepSeq = 0;
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    int64_t t = nowUs();
    uint16_t v = analogRead(C->fsrPin);
    fsrRaw = v;
    if (v > peak1s) peak1s = v;
    if (v < low1s) low1s = v;
    if (++n1s >= 1000) { fsrShow = peak1s; fsrMinShow = low1s; peak1s = 0; low1s = 4095; n1s = 0; fsrThrOnG = thrOn; fsrThrOffG = thrOff; }
    if (v < winMin) winMin = v;
    if (v > winMax) winMax = v;
    bool want = contact ? (v > thrOff) : (v > thrOn);  // hysteresis
    if (want != contact) {
      if (pend == 0) { pendT = t; pendV = v; }
      if (++pend >= 3) {                              // 3 ms debounce; edge time = first crossing sample
        contact = want; fsrContact = want; pend = 0;
        EdgeRec e = {}; e.tUs = pendT; e.fsr = pendV; e.rising = want ? 1 : 0;
        logger.push(S_EDGE, pendT, &e);
        if (want) {
          contacts++;
          if (stepQ) {
            MsgStep m = {}; m.seq = ++stepSeq; m.icUs = pendT; m.stanceMs = lastStanceMs; m.fsrPeak = lastPeak;
            int64_t d = lastIc ? (pendT - lastIc) / 1000 : 0;
            m.strideMs = (d > 0 && d < 3000) ? (uint16_t)d : 0;
            m.thrOn = thrOn; m.thrOff = thrOff; m.contacts = contacts;
            xQueueSend(stepQ, &m, 0);                 // dropped if full; the hub sees the seq gap
          }
          lastIc = pendT; stancePeak = pendV;
        } else if (lastIc) {
          int64_t st = (pendT - lastIc) / 1000;
          lastStanceMs = st < 65535 ? (uint16_t)st : 65535; lastPeak = stancePeak;
        }
      }
    } else pend = 0;
    if (contact && v > stancePeak) stancePeak = v;
    if (++n % 3000 == 0) {                            // every 3 s: adapt thresholds to this foot's range
      // works for an unloaded FSR (0 in swing) and a preloaded one (shoe laced tight: swing = the drop)
      if (winMax - winMin > 150) {
        // v2 (10 Dec run): with tight laces the FSR saturates in stance and creeps up to ~50 % of range during
        // swing, so contact must sit near the top of the range or the swing creep triggers false contacts.
        thrOn = winMin + (uint16_t)(0.75f * (winMax - winMin));
        thrOff = winMin + (uint16_t)(0.55f * (winMax - winMin));
      }
      winMin = 4095; winMax = 0;
    }
    if (n % 5000 == 0) battMv = readBatteryMv();     // shins: battery in the same task (one ADC user)
  }
}

// Start the hardware timer and the sampling tasks, pinned to core 1 at high priority.
static void startSampling() {
  xTaskCreatePinnedToCore(imuTask, "smImu", 4096, nullptr, 5, &imuTaskH, 1);
  esp_timer_handle_t h;
  esp_timer_create_args_t a = {};
  a.callback = notifyTask; a.arg = imuTaskH; a.dispatch_method = ESP_TIMER_TASK; a.name = "smImu";
  esp_timer_create(&a, &h);
  esp_timer_start_periodic(h, 1000000ULL / C->imuHz);
  if (C->fsrPin >= 0) {
    xTaskCreatePinnedToCore(fsrTask, "smFsr", 3072, nullptr, 6, &fsrTaskH, 1);
    esp_timer_handle_t h2;
    esp_timer_create_args_t b = {};
    b.callback = notifyTask; b.arg = fsrTaskH; b.dispatch_method = ESP_TIMER_TASK; b.name = "smFsr";
    esp_timer_create(&b, &h2);
    esp_timer_start_periodic(h2, 1000);  // 1 kHz
  }
}

// ======================= commands (all roles) =======================
static bool execCmd(const MsgCmd& c, int64_t localUs) {
  switch (c.cmd) {
    case CMD_NEW_SESSION: {
      if (logger.isOpen()) logger.closeSession(lastSessionMeta);
      samples = 0; contacts = 0; beaconsRx = 0; lastBeaconSeq = 0;
      String sid(c.sessionId);
      // write meta after open so sessionId() is set
      if (!logger.openSession(sid, "{}")) return false;
      MsgCmd copy = c;
      lastSessionMeta = metaJson(copy, localUs, false);
      File m = LittleFS.open("/s/" + sid + "/meta.json", FILE_WRITE);
      if (m) { m.print(lastSessionMeta); m.close(); }
      pushMark("session_start", localUs);
      setState(ST_LOGGING);
      return true;
    }
    case CMD_MARK:
      if (!logger.isOpen()) return false;
      pushMark(c.label[0] ? c.label : "mark", localUs);
      return true;
    case CMD_START_RUN:
      if (!logger.isOpen()) return false;
      pushMark("run_start", localUs);
      stillSeconds = 0;
      setState(ST_RUNNING);
      return true;
    case CMD_STOP: {
      if (!logger.isOpen()) { setState(ST_IDLE); return true; }
      pushMark(c.label[0] ? c.label : "stop", localUs);
      MsgCmd copy = c;
      String fin = lastSessionMeta;
      fin = fin.substring(0, fin.length() - 1) + ",\"endLocalUs\":" + String((long long)nowUs()) +
            ",\"samples\":" + String((unsigned long)samples) + ",\"drops\":" + String((unsigned long)logger.drops()) +
            ",\"beaconsRx\":" + String((unsigned long)beaconsRx) + ",\"contacts\":" + String((unsigned long)contacts) +
            ",\"flashFull\":" + String(logger.full() ? "true" : "false") + "}";
      (void)copy;
      logger.closeSession(fin);
      pendingCache = logger.pendingSessions();
      setState(ST_IDLE);
      return true;
    }
    case CMD_UPLOAD:
      if (logger.isOpen()) return false;  // stop first
      uploadRequested = true;
      return true;
    case CMD_POSE:                                    // label "off" stops; anything else streams for 60 s
      poseOn = strcmp(c.label, "off") != 0;
      poseUntil = millis() + 60000;
      return true;
    case CMD_CALIBRATE:
      if (calActive || state == ST_RUNNING) return false;
      for (float& v : calSum) v = 0;
      calGyroPeak = 0; calN = 0; calFinish = false; calActive = true;
      if (logger.isOpen()) pushMark("cal_still_start", localUs);
      Serial.println("[cal] measuring base posture: stand still for 4 s");
      return true;
  }
  return false;
}

// called from the main loop (not the sampling task): finish a calibration and store it in NVS
static void calibrationPoll() {
  if (!calFinish) return;
  calFinish = false;
  float n = (float)calN;
  float g[3] = {calSum[0] / n, calSum[1] / n, calSum[2] / n};
  float gn = sqrtf(g[0] * g[0] + g[1] * g[1] + g[2] * g[2]);
  calStillDps = (uint8_t)min(calGyroPeak, 255.0f);
  if (logger.isOpen()) pushMark("cal_still_end", nowUs());
  if (calGyroPeak > 20.0f || gn < 700 || gn > 1300) {          // moved, or not a clean 1 g: keep the old base
    calState = 3;
    Serial.printf("[cal] rejected: peak %.0f deg/s, |a| %.0f mg\n", calGyroPeak, gn);
    return;
  }
  for (int i = 0; i < 3; i++) { baseG[i] = g[i] / gn; gyroBias[i] = calSum[3 + i] / n / 10.0f; }
  baseOk = true; calState = 2; calAtMs = millis(); calAtUtc = utcValid() ? utcMs() : 0;
  Preferences pr; pr.begin("stridecal", false);
  pr.putFloat("g0", baseG[0]); pr.putFloat("g1", baseG[1]); pr.putFloat("g2", baseG[2]);
  pr.putFloat("b0", gyroBias[0]); pr.putFloat("b1", gyroBias[1]); pr.putFloat("b2", gyroBias[2]);
  pr.putLong64("at", calAtUtc); pr.end();
  if (logger.isOpen()) {                                       // also into this session's meta.json
    lastSessionMeta = lastSessionMeta.substring(0, lastSessionMeta.lastIndexOf(",\"calibration\":")) + ",\"calibration\":" + calJson() + "}";
    File m = LittleFS.open("/s/" + logger.sessionId() + "/meta.json", FILE_WRITE);
    if (m) { m.print(lastSessionMeta); m.close(); }
  }
  Serial.printf("[cal] base set: g = (%.3f, %.3f, %.3f), gyro bias = (%.2f, %.2f, %.2f) deg/s, peak %.0f deg/s\n",
                baseG[0], baseG[1], baseG[2], gyroBias[0], gyroBias[1], gyroBias[2], calGyroPeak);
}

// ======================= upload (all roles) =======================
static bool uploadsEnabled = true;   // sm::setUploads(false): keep sessions on flash for USB download only
static bool useStorage = true;        // try Cloud Storage first; fall back to the Realtime Database for the rest of the boot
// Upload every stored session to the cloud, then delete it from flash. Per file: 96 KB parts to Cloud Storage with an
// MD5 check (falling back to base64 in the Realtime Database), progress in /uploads/<sid>/<role>, then a manifest
// with each part's CRC-32. A session is removed from flash only after its manifest write succeeded.
static bool uploadAll(bool allowHotspot) {
  pendingCache = logger.pendingSessions();
  if (pendingCache == 0) return true;
  if (!uploadsEnabled) return false;
  if (!cloud.wifiUp() && !cloud.connectWifi(allowHotspot, 12000)) { Serial.println("[up] no usable Wi-Fi"); return false; }
  if (cloud.onHotspot() && !allowHotspot) { Serial.println("[up] on hotspot, hotspot upload disabled"); return false; }
  if (!cloud.ensureSignedIn()) return false;
  uint8_t prev = state;
  setState(ST_UPLOADING);
  size_t partSize = 96 * 1024;          // 96 KB -> 128 KB of base64 when it goes to the Realtime Database
  uint8_t* buf = (uint8_t*)heap_caps_malloc(partSize, MALLOC_CAP_SPIRAM);
  if (!buf) { partSize = 24 * 1024; buf = (uint8_t*)malloc(partSize); }
  if (!buf) { setState(prev); return false; }

  bool allOk = true;
  const String role = roleName(C->role);
  std::vector<String> sessions; logger.listSessions(sessions);
  for (auto& sid : sessions) {
    std::vector<String> names; std::vector<size_t> sizes;
    logger.listFiles(sid, names, sizes);
    size_t total = 0, bytes = 0;
    for (auto z : sizes) total += z;
    cloud.rtdbPatch("/uploads/" + sid + "/" + role, "{\"state\":\"uploading\",\"pct\":0,\"totalBytes\":" + String((unsigned long)total) +
                    ",\"at\":{\".sv\":\"timestamp\"}}");
    String manifest = "{\"role\":\"" + role + "\",\"fw\":\"" + FW_VERSION + "\",\"files\":{";
    bool ok = true;
    uint32_t t0 = millis();
    for (size_t i = 0; i < names.size() && ok; i++) {
      File f = LittleFS.open("/s/" + sid + "/" + names[i], FILE_READ);
      if (!f) { ok = false; break; }
      String crcs = "[", key = names[i]; key.replace(".", "_");
      int part = 0; bool viaStorage = useStorage;
      while (ok) {
        if (Serial.available()) { Serial.println("[up] USB command received: upload paused, session kept"); ok = false; break; }
        size_t n = f.read(buf, partSize);
        if (n == 0) break;                                // empty file / end of file: nothing to send
        uint32_t crc = crc32(buf, n);
        char obj[160];
        bool done = false;
        for (int attempt = 0; attempt < 3 && !done; attempt++) {
          if (viaStorage) {
            snprintf(obj, sizeof obj, "raw/%s/%s/%s.p%03d", sid.c_str(), role.c_str(), names[i].c_str(), part);
            MD5Builder md5; md5.begin(); md5.add(buf, n); md5.calculate();
            uint8_t raw[16]; md5.getBytes(raw);
            String want = base64::encode(raw, 16), got;
            if (cloud.storageUpload(obj, buf, n, got) && got == want) { done = true; break; }
            Serial.printf("[up] storage %s failed (%s): switching to the Realtime Database\n", obj, cloud.lastError.c_str());
            if (part == 0) { viaStorage = false; useStorage = false; }   // only switch before the first part of a file
          } else {
            snprintf(obj, sizeof obj, "/raw/%s/%s/%s/%d", sid.c_str(), role.c_str(), key.c_str(), part);
            if (cloud.rtdbPutBytes(obj, buf, n)) { done = true; break; }
            Serial.printf("[up] %s attempt %d failed: %s\n", obj, attempt + 1, cloud.lastError.c_str());
          }
        }
        if (!done) { ok = false; break; }
        crcs += String(part ? "," : "") + String((unsigned long)crc);
        bytes += n; part++;
        if (total) cloud.rtdbPatch("/uploads/" + sid + "/" + role, "{\"pct\":" + String((int)(100.0 * bytes / total)) + "}");
        if (n < partSize) break;
      }
      f.close();
      manifest += String(i ? "," : "") + "\"" + key + "\":{\"name\":\"" + names[i] + "\",\"bytes\":" + String((unsigned long)sizes[i]) +
                  ",\"parts\":" + String(part) + ",\"store\":\"" + (viaStorage ? "storage" : "rtdb") + "\",\"crc32\":" + crcs + "]}";
    }
    if (!ok) {
      allOk = false; Serial.printf("[up] %s failed, kept on device\n", sid.c_str());
      cloud.rtdbPatch("/uploads/" + sid + "/" + role, "{\"state\":\"failed\",\"error\":\"" + jsonEscape(cloud.lastError.substring(0, 120)) + "\"}");
      continue;
    }
    uint32_t ms = millis() - t0;
    manifest += "},\"bytes\":" + String((unsigned long)bytes) + ",\"uploadMs\":" + String((unsigned long)ms) +
                ",\"via\":\"" + String(cloud.onHotspot() ? "hotspot" : "wifi") + "\",\"state\":\"done\",\"pct\":100,\"done\":true,\"at\":{\".sv\":\"timestamp\"}}";
    if (cloud.rtdbPut("/uploads/" + sid + "/" + role, manifest)) {
      logger.removeSession(sid);
      Serial.printf("[up] %s uploaded (%u KB in %u ms) and removed\n", sid.c_str(), (unsigned)(bytes / 1024), (unsigned)ms);
    } else { allOk = false; Serial.printf("[up] manifest write failed: %s\n", cloud.lastError.c_str()); }
  }
  free(buf);
  pendingCache = logger.pendingSessions();
  setState(prev == ST_UPLOADING ? ST_IDLE : prev);
  return allOk;
}

// ======================= shin =======================
static void sendToHub(const void* d, size_t n) { radio.send(ROLE_HUB, d, n); }

// Shin: handle a packet from the hub. Beacons are logged (for clock sync) and keep the link alive; commands are
// executed and acknowledged.
static void shinHandle(const RxPacket& p) {
  if (p.len < sizeof(MsgHeader)) return;
  const MsgHeader* h = (const MsgHeader*)p.data;
  if (h->magic != MSG_MAGIC || h->ver != PROTO_VER || radio.roleOfMac(p.mac) != ROLE_HUB) return;
  lastHubMs = millis();
  linked = true;
  if (h->type == MSG_BEACON && p.len >= sizeof(MsgBeacon)) {
    const MsgBeacon* b = (const MsgBeacon*)p.data;
    beaconsRx++; lastBeaconSeq = b->seq;
    if (logger.isOpen()) {
      BeaconRec r = {}; r.localUs = p.rxUs; r.hubUs = b->hubUs; r.seq = b->seq; r.rssi = p.rssi;
      logger.push(S_BEACON, p.rxUs, &r);
    }
  } else if (h->type == MSG_CMD && p.len >= sizeof(MsgCmd)) {
    const MsgCmd* c = (const MsgCmd*)p.data;
    bool ok = true;
    if (c->cmdId != lastCmdIdSeen || c->cmdId == 0) { ok = execCmd(*c, p.rxUs); lastCmdIdSeen = c->cmdId; }
    MsgAck a = {}; radio.fillHeader(a.h, MSG_ACK); a.cmdId = c->cmdId; a.ok = ok;
    sendToHub(&a, sizeof a);
  }
}

// Shin: find the hub's Wi-Fi channel by sending HELLO on each channel until the hub answers.
static void shinScan() {
  for (uint8_t ch = 1; ch <= 13 && !linked; ch++) {
    radio.setChannel(ch);
    MsgHello m = {}; radio.fillHeader(m.h, MSG_HELLO); m.channel = ch;
    sendToHub(&m, sizeof m);
    uint32_t t0 = millis();
    RxPacket p;
    while (millis() - t0 < 120) {
      if (radio.receive(p, 20)) shinHandle(p);  // any valid hub packet means we're on its channel
      if (linked) break;
    }
  }
  if (linked) Serial.printf("[link] found hub on channel %u\n", radio.channel());
  else delay(300);
}

// Shin main loop: receive, rescan if the hub has been silent for 6 s, send status (1 s idle, 5 s running) and pose.
static void shinLoop() {
  calibrationPoll();
  if (uploadRequested) {
    uploadRequested = false;
    uploadAll(C->allowHotspotUpload);
    cloud.disconnectWifi();
    linked = false;  // the channel moved; find the hub again
  }
  if (!linked) { shinScan(); return; }
  RxPacket p;
  while (radio.receive(p, 5)) shinHandle(p);
  if (millis() - lastHubMs > 6000) { linked = false; Serial.println("[link] lost hub, rescanning"); return; }
  MsgStep m;
  while (stepQ && xQueueReceive(stepQ, &m, 0) == pdTRUE) {
    radio.fillHeader(m.h, MSG_STEP);
    m.sendUs = nowUs();
    sendToHub(&m, sizeof m);
  }
  static uint32_t lastPose = 0;
  if (poseActive() && millis() - lastPose >= 100) {
    lastPose = millis();
    MsgPose m = buildPose(); radio.fillHeader(m.h, MSG_POSE);
    sendToHub(&m, sizeof m);
  }
  static uint32_t lastStatus = 0;
  uint32_t period = state == ST_RUNNING ? 5000 : 1000;
  if (millis() - lastStatus >= period) {
    lastStatus = millis();
    MsgStatus s = {}; radio.fillHeader(s.h, MSG_STATUS); s.st = buildStatus(true);
    sendToHub(&s, sizeof s);
  }
}

// ======================= hub =======================
static void hubHandle(const RxPacket& p, CmdResult* waiting) {
  if (p.len < sizeof(MsgHeader)) return;
  const MsgHeader* h = (const MsgHeader*)p.data;
  int r = radio.roleOfMac(p.mac);
  if (h->magic != MSG_MAGIC || h->ver != PROTO_VER || r <= ROLE_HUB) return;
  if (h->type == MSG_HELLO) {
    MsgHello a = {}; radio.fillHeader(a.h, MSG_HELLO_ACK); a.channel = radio.channel();
    radio.send(r, &a, sizeof a);
  } else if (h->type == MSG_STATUS && p.len >= sizeof(MsgStatus)) {
    const MsgStatus* s = (const MsgStatus*)p.data;
    portENTER_CRITICAL(&shMux);
    shin[r].st = s->st; shin[r].seenMs = millis(); shin[r].valid = true;
    portEXIT_CRITICAL(&shMux);
  } else if (h->type == MSG_STEP && p.len >= sizeof(MsgStep)) {
    const MsgStep* m = (const MsgStep*)p.data;
    int64_t lagUs = m->sendUs - m->icUs;                 // shin-internal: contact -> radio send
    int64_t icHubUs = p.rxUs - lagUs;                    // contact on the hub clock (+ air time, ~1 ms)
    StepRow row = {}; row.role = r; row.rssi = p.rssi; row.seq = m->seq;
    if (utcValid()) {
      int64_t nowU = nowUs(), nowMs = utcMs();
      row.icUtcMs = nowMs - (nowU - icHubUs) / 1000;
      row.rxUtcMs = nowMs - (nowU - p.rxUs) / 1000;
    }
    row.lagMs = (uint16_t)min<int64_t>(lagUs / 1000, 65535);
    row.stanceMs = m->stanceMs; row.strideMs = m->strideMs; row.fsrPeak = m->fsrPeak;
    row.thrOn = m->thrOn; row.thrOff = m->thrOff; row.contacts = m->contacts;
    // STEP,leg,seq,icHubUs,rxHubUs,lagMs,stanceMs,strideMs,peak,thrOn,thrOff,contacts,rssi  (for the USB console)
    Serial.printf("STEP,%c,%lu,%lld,%lld,%u,%u,%u,%u,%u,%u,%lu,%d\n", r == ROLE_SHIN_L ? 'L' : 'R', (unsigned long)m->seq,
                  (long long)icHubUs, (long long)p.rxUs, row.lagMs, m->stanceMs, m->strideMs, m->fsrPeak, m->thrOn, m->thrOff,
                  (unsigned long)m->contacts, p.rssi);
    if (offline) return;
    portENTER_CRITICAL(&shMux);
    uint16_t nx = (stepHead + 1) % 64;
    if (nx != stepTail) { stepRing[stepHead] = row; stepHead = nx; }
    portEXIT_CRITICAL(&shMux);
  } else if (h->type == MSG_POSE && p.len >= sizeof(MsgPose)) {
    portENTER_CRITICAL(&shMux);
    poses[r].m = *(const MsgPose*)p.data; poses[r].at = millis(); poses[r].valid = true;
    portEXIT_CRITICAL(&shMux);
  } else if (h->type == MSG_ACK && p.len >= sizeof(MsgAck)) {
    const MsgAck* a = (const MsgAck*)p.data;
    if (waiting && a->cmdId == waiting->id) waiting->ok[r] = a->ok;
  }
  portENTER_CRITICAL(&shMux);
  shin[r].seenMs = millis();
  portEXIT_CRITICAL(&shMux);
}

// Hub: broadcast the 1 Hz clock beacon (sequence + hub microsecond time) and log it locally.
static void hubBeacon() {
  static uint32_t last = 0;
  if (millis() - last < 1000) return;  // always beacon: keeps shins linked; shins only log them during a session
  last = millis();
  MsgBeacon b = {}; radio.fillHeader(b.h, MSG_BEACON);
  b.seq = ++beaconSeq; b.hubUs = nowUs();
  radio.send(ROLE_SHIN_L, &b, sizeof b);
  radio.send(ROLE_SHIN_R, &b, sizeof b);
  if (logger.isOpen()) {
    BeaconRec r = {}; r.localUs = b.hubUs; r.hubUs = b.hubUs; r.seq = b.seq;
    logger.push(S_BEACON, b.hubUs, &r);
  }
}

static volatile uint32_t lastUserCmdMs = 0;
// Hub: run a command from the app (or button/serial) on itself and on both shins, retrying each shin until it
// acknowledges, and return which nodes succeeded.
static CmdResult hubExec(const CloudCmd& cc) {
  CmdResult res = {}; res.id = cc.id; res.cmd = cc.cmd;
  if (!(cc.cmd == CMD_UPLOAD && strcmp(cc.label, "auto_sync") == 0)) lastUserCmdMs = millis();
  MsgCmd m = {}; radio.fillHeader(m.h, MSG_CMD);
  m.cmdId = cc.id; m.cmd = cc.cmd;
  strncpy(m.label, cc.label, sizeof m.label - 1);
  m.hubUs = nowUs();
  if (cc.cmd == CMD_NEW_SESSION) {
    m.utcMs = utcValid() ? utcMs() : cc.tsMs;  // NTP / laptop-set clock if available, else the app's clock
    String sid;
    if (m.utcMs > 1700000000000LL) sid = sessionIdFromUtc(m.utcMs);
    else {                                      // no clock at all: unique numbered id, time aligned later from marks
      Preferences pr; pr.begin("stride", false);
      uint32_t n = pr.getUInt("ntc", 0) + 1; pr.putUInt("ntc", n); pr.end();
      char b[16]; snprintf(b, sizeof b, "nt%04lu", (unsigned long)n); sid = b;
    }
    strncpy(m.sessionId, sid.c_str(), sizeof m.sessionId - 1);
  } else if (logger.isOpen()) {
    strncpy(m.sessionId, logger.sessionId().c_str(), sizeof m.sessionId - 1);
  }
  res.tried[ROLE_HUB] = true;
  res.ok[ROLE_HUB] = execCmd(m, m.hubUs);
  if (cc.cmd == CMD_UPLOAD) { uploadRequested = false; hubUploadRequested = true; }
  strncpy(res.sessionId, m.sessionId, sizeof res.sessionId - 1);
  for (uint8_t r = ROLE_SHIN_L; r <= ROLE_SHIN_R; r++) {
    res.tried[r] = true;
    for (int attempt = 0; attempt < 8 && !res.ok[r]; attempt++) {
      radio.send(r, &m, sizeof m);
      uint32_t t0 = millis();
      RxPacket p;
      bool gotAck = false;
      while (millis() - t0 < 150) {
        if (radio.receive(p, 10)) {
          hubHandle(p, &res);
          if (res.ok[r]) { gotAck = true; break; }
        }
      }
      if (gotAck) break;
      hubBeacon();
    }
  }
  Serial.printf("[hub] cmd %u type %u -> hub %d shinL %d shinR %d\n", (unsigned)cc.id, cc.cmd, res.ok[0], res.ok[1], res.ok[2]);
  return res;
}

static volatile bool autoSyncWanted = false;   // set by cloudTask when on home Wi-Fi and something is waiting
// Hub main loop: receive, run queued commands, beacon, start auto-sync when home, and auto-stop a run after the
// pelvis has been still for 2 minutes.
static void hubLoop() {
  calibrationPoll();
  RxPacket p;
  while (radio.receive(p, 5)) hubHandle(p, nullptr);
  if (autoSyncWanted && !logger.isOpen() && state != ST_RUNNING) {     // home again: every node uploads by itself
    autoSyncWanted = false;
    CloudCmd u = {}; u.id = 3000000000u + (millis() / 1000); u.cmd = CMD_UPLOAD; strncpy(u.label, "auto_sync", sizeof u.label - 1);
    xQueueSend(cmdQ, &u, 0);
  }
  CloudCmd cc;
  if (xQueueReceive(cmdQ, &cc, 0) == pdTRUE) {
    CmdResult r = hubExec(cc);
    if (offline) Serial.printf("ACK,%lu,%u,%s,%d,%d,%d\n", (unsigned long)r.id, r.cmd, r.sessionId, r.ok[0], r.ok[1], r.ok[2]);
    else xQueueSend(resQ, &r, 0);
  }
  hubBeacon();
  // auto-stop: pelvis still (< 25 deg/s peak) for 2 minutes after the run started
  static uint32_t lastSec = 0;
  if (state == ST_RUNNING && millis() - lastSec >= 1000) {
    lastSec = millis();
    stillSeconds = gmaxSecDps < 25 ? stillSeconds + 1 : 0;
    if (stillSeconds >= 120) {
      CloudCmd s = {}; s.id = 0; s.cmd = CMD_STOP; strncpy(s.label, "auto_stop", sizeof s.label - 1);
      CmdResult r = hubExec(s);
      if (offline) Serial.printf("ACK,0,%u,%s,%d,%d,%d\n", r.cmd, r.sessionId, r.ok[0], r.ok[1], r.ok[2]);
      else xQueueSend(resQ, &r, 0);
    }
  }
}

// One node's status as JSON for /live (ageMs = how long since the hub last heard from it).
static String statusJson(const NodeStatus& s, uint32_t ageMs, int rssi) {
  String j = "{";
  j += "\"state\":\"" + String(stateName(s.state)) + "\"";
  j += ",\"ageMs\":" + String((unsigned long)ageMs);
  j += ",\"battMv\":" + String(s.battMv);
  j += ",\"flashFreeKb\":" + String((unsigned long)s.flashFreeKb) + ",\"flashTotalKb\":" + String((unsigned long)s.flashTotalKb);
  j += ",\"imuOk\":" + String(s.flags & F_IMU_OK ? "true" : "false");
  j += ",\"hasMag\":" + String(s.flags & F_HAS_MAG ? "true" : "false") + ",\"magOk\":" + String(s.flags & F_MAG_OK ? "true" : "false");
  j += ",\"hasFsr\":" + String(s.flags & F_HAS_FSR ? "true" : "false") + ",\"contact\":" + String(s.flags & F_FSR_CONTACT ? "true" : "false");
  j += ",\"flashFull\":" + String(s.flags & F_FLASH_FULL ? "true" : "false");
  j += ",\"fsrMin\":" + String(s.fsrMin) + ",\"thrOn\":" + String(s.fsrThrOn) + ",\"thrOff\":" + String(s.fsrThrOff);
  j += ",\"fsrRaw\":" + String(s.fsrRaw) + ",\"amaxMg\":" + String(s.amaxMg) + ",\"gmaxDps\":" + String(s.gmaxDps);
  j += ",\"bmagUt\":" + String(s.bmag10 / 10.0f, 1);
  j += ",\"samples\":" + String((unsigned long)s.samples) + ",\"drops\":" + String((unsigned long)s.drops);
  j += ",\"beaconsRx\":" + String((unsigned long)s.beaconsRx) + ",\"lastBeaconSeq\":" + String((unsigned long)s.lastBeaconSeq);
  j += ",\"contacts\":" + String(s.contacts) + ",\"pending\":" + String(s.pendingSessions);
  j += ",\"rssi\":" + String(rssi);
  j += ",\"tilt\":" + String(s.tiltCdeg < 0 ? -1.0f : s.tiltCdeg / 100.0f, 1) + ",\"calAgeMin\":" + String(s.calAgeMin) +
       ",\"calState\":" + String(s.calState) + ",\"calStillDps\":" + String(s.calStillDps);
  j += ",\"session\":\"" + String(s.sessionId) + "\"}";
  return j;
}

// Hub cloud task (core 0): keeps Wi-Fi, NTP time and the Firebase session up; writes /live, polls /control/cmd,
// writes acks, relays the step stream and pose, and runs auto-sync. Uses one persistent HTTPS client per host so
// requests reuse the TLS session (see SMCloud.cpp).
static void cloudTask(void*) {
  uint32_t lastTry = 0, lastPoll = 0, lastLive = 0;
  bool baseline = false;
  uint32_t lastCmdId = 0;
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(50));
    bool running = state == ST_RUNNING;
    if (!cloud.wifiUp()) {
      uint32_t gap = running ? 60000 : 15000;           // rescanning hops channels, so rarely during a run
      if (lastTry == 0 || millis() - lastTry > gap) {
        lastTry = millis();
        if (cloud.connectWifi(true, 10000)) {
          cloud.syncTime(8000); cloud.ensureSignedIn();
          // leftovers are picked up by the auto-sync check below (hub + shins together)
        }
      }
      continue;
    }
    // auto-sync: home Wi-Fi, nothing open, nobody using the app for 3 min, and at most every 15 min
    // (a sync takes the shins off ESP-NOW while they upload, so it must never interrupt setup or calibration)
    static uint32_t lastAuto = 0;
    if (!cloud.onHotspot() && !logger.isOpen() && state == ST_IDLE && millis() > 180000 &&
        millis() - lastUserCmdMs > 180000 && (lastAuto == 0 || millis() - lastAuto > 900000)) {
      bool waiting = pendingCache > 0;
      portENTER_CRITICAL(&shMux);
      for (uint8_t k = ROLE_SHIN_L; k <= ROLE_SHIN_R; k++)
        if (shin[k].valid && millis() - shin[k].seenMs < 5000 && shin[k].st.pendingSessions > 0 && shin[k].st.state == ST_IDLE) waiting = true;
      portEXIT_CRITICAL(&shMux);
      if (waiting) { lastAuto = millis(); autoSyncWanted = true; Serial.println("[sync] home Wi-Fi and sessions waiting: syncing"); }
    }
    if (hubUploadRequested && !logger.isOpen()) {
      hubUploadRequested = false;
      uploadAll(true);  // hub files are small (~2-3 MB), so the hub may upload over the hotspot
    }
    // poll for commands from the web app
    if (millis() - lastPoll >= (running ? 3000u : 1000u)) {
      lastPoll = millis();
      String js;
      if (cloud.rtdbGet("/control/cmd", js) && js != "null") {
        double id = 0, ts = 0; String type, label;
        jsonNumber(js, "id", id); jsonNumber(js, "ts", ts);
        jsonString(js, "type", type); jsonString(js, "label", label);
        uint32_t cid = (uint32_t)id;
        if (!baseline) { lastCmdId = cid; baseline = true; }   // ignore whatever was there before boot
        else if (cid != lastCmdId) {
          lastCmdId = cid;
          CloudCmd cc = {}; cc.id = cid; cc.tsMs = (int64_t)ts;
          cc.cmd = type == "new_session" ? CMD_NEW_SESSION : type == "mark" ? CMD_MARK : type == "start" ? CMD_START_RUN
                 : type == "stop" ? CMD_STOP : type == "upload" ? CMD_UPLOAD : type == "calibrate" ? CMD_CALIBRATE : type == "pose" ? CMD_POSE : CMD_NONE;
          strncpy(cc.label, label.c_str(), sizeof cc.label - 1);
          if (cc.cmd != CMD_NONE) xQueueSend(cmdQ, &cc, 0);
        }
      } else if (js == "null") baseline = true;
    }
    // command results
    CmdResult r;
    if (xQueueReceive(resQ, &r, 0) == pdTRUE) {
      String j = "{\"id\":" + String((unsigned long)r.id) + ",\"session\":\"" + String(r.sessionId) + "\"";
      for (uint8_t k = 0; k < ROLE_COUNT; k++) j += ",\"" + String(roleName(k)) + "\":" + String(r.ok[k] ? "true" : "false");
      j += ",\"at\":{\".sv\":\"timestamp\"}}";
      cloud.rtdbPut("/control/ack", j);
      if (r.cmd == CMD_NEW_SESSION && r.ok[ROLE_HUB]) {
        String e = "{";
        bool first = true;
        for (uint8_t k = 0; k < ROLE_COUNT; k++) if (r.ok[k]) { e += String(first ? "" : ",") + "\"" + roleName(k) + "\":true"; first = false; }
        e += "}";
        cloud.rtdbPut("/uploads/" + String(r.sessionId) + "/expected", e);
      }
    }
    // live step stream -> /stepstream/<utcMs>_<role>_<seq> (keys sort by time)
    static uint32_t lastSteps = 0;
    if (stepHead != stepTail && millis() - lastSteps >= (running ? 5000u : 300u)) {
      lastSteps = millis();
      String j = "{";
      bool first = true;
      int n = 0;
      while (stepHead != stepTail && n < 24) {
        StepRow w;
        portENTER_CRITICAL(&shMux);
        w = stepRing[stepTail]; stepTail = (stepTail + 1) % 64;
        portEXIT_CRITICAL(&shMux);
        char key[40];
        snprintf(key, sizeof key, "%013lld_%s_%06lu", (long long)w.rxUtcMs, roleName(w.role), (unsigned long)w.seq);
        j += String(first ? "" : ",") + "\"" + key + "\":{\"leg\":\"" + (w.role == ROLE_SHIN_L ? "L" : "R") + "\"";
        j += ",\"seq\":" + String((unsigned long)w.seq) + ",\"icUtc\":" + String((double)w.icUtcMs, 0) + ",\"rxUtc\":" + String((double)w.rxUtcMs, 0);
        j += ",\"lagMs\":" + String(w.lagMs) + ",\"stanceMs\":" + String(w.stanceMs) + ",\"strideMs\":" + String(w.strideMs);
        j += ",\"peak\":" + String(w.fsrPeak) + ",\"thrOn\":" + String(w.thrOn) + ",\"thrOff\":" + String(w.thrOff);
        j += ",\"contacts\":" + String((unsigned long)w.contacts) + ",\"rssi\":" + String(w.rssi);
        j += ",\"hubPostUtc\":" + String((double)(utcValid() ? utcMs() : 0), 0) + ",\"srv\":{\".sv\":\"timestamp\"}}";
        first = false; n++;
      }
      j += "}";
      if (!cloud.rtdbPatch("/stepstream", j)) Serial.printf("[fb] step write failed: %s\n", cloud.lastError.c_str());
    }
    // live pose for the app's stick figure (4 Hz, only while the Live view is open)
    static uint32_t lastPoseW = 0;
    if (poseActive() && millis() - lastPoseW >= 250) {
      lastPoseW = millis();
      MsgPose hp = buildPose();
      PoseRow pc[3];
      portENTER_CRITICAL(&shMux);
      memcpy(pc, poses, sizeof poses);
      portEXIT_CRITICAL(&shMux);
      auto one = [](const MsgPose& m, uint32_t ageMs) {
        char b[200];
        snprintf(b, sizeof b, "{\"g\":[%d,%d,%d],\"b\":[%d,%d,%d],\"fsr\":%u,\"bmag\":%.1f,\"gyro\":%u,\"contact\":%u,\"ageMs\":%lu}",
                 m.g[0], m.g[1], m.g[2], m.b[0], m.b[1], m.b[2], m.fsr, m.bmag10 / 10.0f, m.gyroDps, m.contact, (unsigned long)ageMs);
        return String(b);
      };
      String j = "{\"hub\":" + one(hp, 0);
      for (uint8_t k = ROLE_SHIN_L; k <= ROLE_SHIN_R; k++)
        j += ",\"" + String(roleName(k)) + "\":" + (pc[k].valid ? one(pc[k].m, millis() - pc[k].at) : String("null"));
      j += ",\"at\":{\".sv\":\"timestamp\"}}";
      if (!cloud.rtdbPut("/pose", j)) { Serial.printf("[fb] pose write failed (%s): pose stream off\n", cloud.lastError.c_str()); poseOn = false; }
    }
    // live status of all three nodes
    if (millis() - lastLive >= (running ? 10000u : 2000u)) {
      uint32_t liveGap = lastLive ? millis() - lastLive : 0;   // > 2 s idle = something blocked the cloud task
      if (liveGap > (running ? 15000u : 6000u)) Serial.printf("[fb] status write late: %.1f s since the last one\n", liveGap / 1000.0f);
      lastLive = millis();
      NodeStatus hs = buildStatus(true);
      String j = "{\"hub\":" + statusJson(hs, 0, 0);
      ShinInfo copy[ROLE_COUNT];
      portENTER_CRITICAL(&shMux);
      memcpy(copy, shin, sizeof shin);
      portEXIT_CRITICAL(&shMux);
      for (uint8_t k = ROLE_SHIN_L; k <= ROLE_SHIN_R; k++) {
        j += ",\"" + String(roleName(k)) + "\":";
        if (copy[k].valid) j += statusJson(copy[k].st, millis() - copy[k].seenMs, radio.lastRssi[k]);
        else j += "null";
      }
      j += ",\"net\":{\"ssid\":\"" + jsonEscape(cloud.ssid()) + "\",\"hotspot\":" + String(cloud.onHotspot() ? "true" : "false") +
           ",\"wifiRssi\":" + String(WiFi.RSSI()) + ",\"channel\":" + String(radio.channel()) +
           ",\"timeOk\":" + String(utcValid() ? "true" : "false") + ",\"latencyMs\":" + String((unsigned long)cloud.lastLatencyMs) +
           ",\"uptimeS\":" + String((unsigned long)(millis() / 1000)) + ",\"resetReason\":" + String((int)esp_reset_reason()) +
           ",\"liveGapMs\":" + String((unsigned long)liveGap) + "}";
      j += ",\"fw\":\"" + String(FW_VERSION) + "\",\"updatedAt\":{\".sv\":\"timestamp\"}}";
      if (!cloud.rtdbPut("/live", j)) Serial.printf("[fb] live write failed: %s\n", cloud.lastError.c_str());
    }
  }
}

// ======================= entry points =======================
void begin(const NodeConfig& cfg) {
  C = &cfg;
  isHub = cfg.role == ROLE_HUB;
  Serial.begin(115200);
  delay(1500);
  Serial.printf("\n=== Stride %s (%s) ===\n", roleName(cfg.role), FW_VERSION);
  {
    const char* why[] = {"unknown", "power-on", "external", "software", "PANIC (crash)", "interrupt watchdog", "task watchdog",
                         "other watchdog", "deep sleep", "BROWNOUT (battery/supply dip)", "SDIO", "USB", "JTAG"};
    int rr = (int)esp_reset_reason();
    Serial.printf("Reset reason: %s\n", rr >= 0 && rr < 13 ? why[rr] : "?");
    Preferences pr; pr.begin("stride", false); pr.putUChar("lastrr", (uint8_t)rr); pr.putUInt("boots", pr.getUInt("boots", 0) + 1); pr.end();
  }
  Serial.printf("Chip %s, flash %u MB, PSRAM %u KB\n", ESP.getChipModel(), (unsigned)(ESP.getFlashChipSize() >> 20),
                (unsigned)(ESP.getPsramSize() >> 10));
  analogReadResolution(12);
  Wire.begin(cfg.sdaPin, cfg.sclPin);
  Wire.setClock(400000);
  Serial.printf("IMU: %s\n", imu.begin(Wire, cfg.imuHz) ? imu.name() : "NOT FOUND");
  if (cfg.hasMag) Serial.printf("MMC5603: %s\n", mag.begin(Wire, 100) ? "ok" : "NOT FOUND");
  battMv = readBatteryMv();
  Serial.printf("Battery: %u mV\n", battMv);
  logger.begin(cfg.role);
  pendingCache = logger.pendingSessions();
  loadBase();
  Serial.printf("Base posture: %s\n", baseOk ? "stored" : "not calibrated yet");
  Serial.printf("Stored sessions waiting for upload: %d\n", pendingCache);

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(false);
  cloud.begin(cfg);
  // shins: upload leftovers if home Wi-Fi is around, unless a computer is on the USB port (USB download wins):
  // wait 3 s for a USB host to open the port, and skip the upload if one does
  uint32_t usbWait = millis();
  while (!isHub && pendingCache > 0 && !Serial && millis() - usbWait < 3000) delay(50);
  if (!isHub && pendingCache > 0 && uploadsEnabled && !Serial) {
    if (cloud.connectWifi(false, 10000)) { uploadAll(false); cloud.disconnectWifi(); }
  }
  if (isHub) {                                   // "mode offline|online" over USB overrides the compiled default
    Preferences pr; pr.begin("stride", true); uint8_t md = pr.getUChar("mode", 0); pr.end();
    if (md == 1) offline = true; else if (md == 2) offline = false;
  }
  radio.begin(cfg);
  if (!isHub && cfg.fsrPin >= 0) stepQ = xQueueCreate(16, sizeof(MsgStep));
  if (isHub) {
    radio.setChannel(cfg.defaultChannel);
    cmdQ = xQueueCreate(4, sizeof(CloudCmd));
    resQ = xQueueCreate(4, sizeof(CmdResult));
    if (!offline) xTaskCreatePinnedToCore(cloudTask, "smCloud", 12288, nullptr, 2, nullptr, 0);
    else Serial.printf("[hub] OFFLINE mode: no Wi-Fi, ESP-NOW fixed on channel %u, control over USB Serial\n", cfg.defaultChannel);
  }
  startSampling();
  setState(ST_IDLE);
}

void setOffline(bool on) { offline = on; }
void setUploads(bool on) { uploadsEnabled = on; }

// ---------------------------------------------------------------- USB data download (every node)
// "ls"            -> ROLE <role>\n then SESS <sid> <files> <bytes> <open 0|1>\n ... LS_END\n
// "dump <sid>"    -> per file: FILE <name> <size>\n <raw bytes> \nCRC <crc32 hex>\n ; then DUMP_END <sid>\n
// "rm <sid>"      -> RM_OK <sid> | ERR,...
// "time <utcMs>"  -> sets the clock (laptop time) so offline sessions get real UTC ids and timestamps
static volatile bool dumping = false;
// USB console: list stored sessions with file counts and sizes.
static void cmdLs() {
  Serial.printf("ROLE %s\n", roleName(C->role));
  std::vector<String> v; logger.listSessions(v);
  for (auto& sid : v) {
    std::vector<String> names; std::vector<size_t> sizes; logger.listFiles(sid, names, sizes);
    size_t tot = 0; for (auto z : sizes) tot += z;
    Serial.printf("SESS %s %u %u %d\n", sid.c_str(), (unsigned)names.size(), (unsigned)tot, (logger.isOpen() && logger.sessionId() == sid) ? 1 : 0);
  }
  Serial.printf("FREE %u %u\n", (unsigned)logger.freeKb(), (unsigned)logger.totalKb());
  Serial.println("LS_END");
}
// USB console: stream one session's files with sizes and CRC-32s (read by tools/usb_download.py).
static void cmdDump(const String& sid) {
  if (logger.isOpen() && logger.sessionId() == sid) { Serial.println("ERR,session still open: Stop it first"); return; }
  std::vector<String> names; std::vector<size_t> sizes; logger.listFiles(sid, names, sizes);
  if (names.empty()) { Serial.printf("ERR,no such session %s\n", sid.c_str()); return; }
  dumping = true;
  Serial.flush();
  static uint8_t buf[4096];
  for (size_t i = 0; i < names.size(); i++) {
    File f = LittleFS.open("/s/" + sid + "/" + names[i], FILE_READ);
    if (!f) { Serial.printf("ERR,open %s\n", names[i].c_str()); continue; }
    size_t size = f.size();
    Serial.printf("FILE %s %u\n", names[i].c_str(), (unsigned)size);
    uint32_t crc = 0; size_t sent = 0;
    while (sent < size) {
      size_t n = f.read(buf, min(sizeof buf, size - sent));
      if (!n) break;
      crc = crc32(buf, n, crc);
      size_t w = 0;
      while (w < n) { w += Serial.write(buf + w, n - w); if (w < n) delay(1); }
      sent += n;
    }
    f.close();
    Serial.printf("\nCRC %08lx\n", (unsigned long)crc);
  }
  Serial.printf("DUMP_END %s\n", sid.c_str());
  Serial.flush();
  dumping = false;
}
// USB console: delete a session after a verified download.
static void cmdRm(const String& sid) {
  if (logger.isOpen() && logger.sessionId() == sid) { Serial.println("ERR,session still open"); return; }
  if (logger.removeSession(sid)) Serial.printf("RM_OK %s\n", sid.c_str());
  else Serial.printf("ERR,remove failed %s\n", sid.c_str());
}
// USB console: set the clock from the laptop so offline sessions get real UTC IDs and timestamps.
static void cmdTime(const String& arg) {
  int64_t ms = (int64_t)atoll(arg.c_str());
  if (ms < 1700000000000LL) { Serial.println("ERR,time"); return; }
  struct timeval tv; tv.tv_sec = ms / 1000; tv.tv_usec = (ms % 1000) * 1000;
  settimeofday(&tv, nullptr);
  Serial.printf("TIME_OK %lld\n", (long long)ms);
}
// USB console commands shared by all roles; returns true if the verb was handled.
static bool commonCommand(const String& verb, const String& arg) {
  if (verb == "ls") { cmdLs(); return true; }
  if (verb == "dump") { cmdDump(arg); return true; }
  if (verb == "rm") { cmdRm(arg); return true; }
  if (verb == "time") { cmdTime(arg); return true; }
  if (verb == "mode" && isHub) {
    Preferences pr; pr.begin("stride", false); pr.putUChar("mode", arg == "offline" ? 1 : 2); pr.end();
    Serial.printf("MODE_OK %s (restarting)\n", arg.c_str()); Serial.flush(); delay(200); ESP.restart();
  }
  return false;
}
// Shin: read and run USB console commands.
static void shinSerialCommands() {
  static String line;
  while (Serial.available()) {
    char ch = (char)Serial.read();
    if (ch == '\r') continue;
    if (ch != '\n') { if (line.length() < 80) line += ch; continue; }
    line.trim();
    String verb = line, arg;
    int sp = line.indexOf(' ');
    if (sp > 0) { verb = line.substring(0, sp); arg = line.substring(sp + 1); arg.trim(); }
    line = "";
    if (verb.length() && !commonCommand(verb, arg)) Serial.printf("ERR,unknown command '%s'\n", verb.c_str());
  }
}

// Hub BOOT button (GPIO0): short press = start a session and run / stop it. LED (GPIO21, active low) blinks while logging.
static void hubButton() {
  static bool inited = false, last = true; static uint32_t downAt = 0, ledAt = 0, flashUntil = 0;
  if (!inited) { pinMode(0, INPUT_PULLUP); pinMode(21, OUTPUT); digitalWrite(21, HIGH); inited = true; }
  bool now = digitalRead(0);
  if (last && !now) downAt = millis();
  if (!last && now && millis() - downAt > 40 && millis() - downAt < 3000) {
    if (state == ST_IDLE) {
      CloudCmd a = {}; a.id = millis(); a.cmd = CMD_NEW_SESSION; xQueueSend(cmdQ, &a, 0);
      CloudCmd b = {}; b.id = millis() + 1; b.cmd = CMD_START_RUN; xQueueSend(cmdQ, &b, 0);
      Serial.println("[hub] button: new session + start run");
    } else if (state == ST_LOGGING || state == ST_RUNNING) {
      CloudCmd c = {}; c.id = millis(); c.cmd = CMD_STOP; xQueueSend(cmdQ, &c, 0);
      Serial.println("[hub] button: stop");
      flashUntil = millis() + 1500;
    }
  }
  last = now;
  bool on;
  if (millis() < flashUntil) on = (millis() / 100) % 2;                         // stopped: fast flashes
  else if (state == ST_RUNNING) on = (millis() % 1000) < 120;                   // running: 1 Hz blip
  else if (state == ST_LOGGING) on = (millis() % 2000) < 120;                   // logging: 0.5 Hz blip
  else on = false;
  digitalWrite(21, on ? LOW : HIGH);
}

// Hub USB-Serial commands (online or offline): "new_session <utcMs>", "mark <label>", "start", "stop", "upload"
static void hubSerialCommands() {
  static String line;
  while (Serial.available()) {
    char ch = (char)Serial.read();
    if (ch == '\r') continue;
    if (ch != '\n') { if (line.length() < 80) line += ch; continue; }
    line.trim();
    String verb = line, arg;
    int sp = line.indexOf(' ');
    if (sp > 0) { verb = line.substring(0, sp); arg = line.substring(sp + 1); arg.trim(); }
    line = "";
    if (commonCommand(verb, arg)) continue;
    CloudCmd cc = {}; cc.id = millis();
    cc.cmd = verb == "new_session" ? CMD_NEW_SESSION : verb == "mark" ? CMD_MARK : verb == "start" ? CMD_START_RUN
           : verb == "stop" ? CMD_STOP : verb == "upload" ? CMD_UPLOAD : verb == "calibrate" ? CMD_CALIBRATE : CMD_NONE;
    if (cc.cmd == CMD_NONE) { if (verb.length()) Serial.printf("ERR,unknown command '%s'\n", verb.c_str()); continue; }
    if (cc.cmd == CMD_NEW_SESSION) cc.tsMs = (int64_t)atoll(arg.c_str());
    else strncpy(cc.label, arg.c_str(), sizeof cc.label - 1);
    xQueueSend(cmdQ, &cc, 0);
  }
}

// Hub, offline mode: print all nodes' status to USB every 2 s (for the serial dashboard tools/stride_serial.html).
static void hubPrintLive() {
  static uint32_t last = 0;
  if (millis() - last < 2000) return;
  last = millis();
  NodeStatus hs = buildStatus(true);
  String j = "LIVE {\"hub\":" + statusJson(hs, 0, 0);
  ShinInfo copy[ROLE_COUNT];
  portENTER_CRITICAL(&shMux);
  memcpy(copy, shin, sizeof shin);
  portEXIT_CRITICAL(&shMux);
  for (uint8_t k = ROLE_SHIN_L; k <= ROLE_SHIN_R; k++) {
    j += ",\"" + String(roleName(k)) + "\":";
    j += copy[k].valid ? statusJson(copy[k].st, millis() - copy[k].seenMs, radio.lastRssi[k]) : String("null");
  }
  j += ",\"channel\":" + String(radio.channel()) + ",\"offline\":" + String(offline ? "true" : "false") + "}";
  Serial.println(j);
}

// Called from the sketch's loop(): role-specific loop plus USB console handling.
void loop() {
  if (isHub) { hubSerialCommands(); hubButton(); hubLoop(); if (offline) hubPrintLive(); } else { shinSerialCommands(); shinLoop(); }
  static uint32_t lastPrint = 0;
  if (!dumping && millis() - lastPrint > 5000) {
    lastPrint = millis();
    Serial.printf("[%s] %s ch%u batt %umV fsr(1s min-max) %u-%u thr %u/%u |a|pk %umg |B| %.1fuT samples %u drops %u pending %d %s\n",
                  roleName(C->role), stateName(state), radio.channel(), battMv, fsrMinShow, fsrShow, fsrThrOnG, fsrThrOffG, amaxMg, bmag10 / 10.0f,
                  (unsigned)samples, (unsigned)logger.drops(), pendingCache,
                  isHub ? (cloud.wifiUp() ? cloud.ssid().c_str() : "no wifi") : (linked ? "linked" : "searching"));
  }
}

}  // namespace sm
