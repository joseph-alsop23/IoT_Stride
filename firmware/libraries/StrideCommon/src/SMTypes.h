#pragma once
// Stride shared types: roles, states, ESP-NOW protocol, log record formats.
// Everything here is packed and little-endian; tools/decode_session.py mirrors these layouts.
#include <Arduino.h>

namespace sm {

static const char* const FW_VERSION = "stride-fw 1.1.0";

// ---------- roles and states ----------
enum Role : uint8_t { ROLE_HUB = 0, ROLE_SHIN_L = 1, ROLE_SHIN_R = 2, ROLE_COUNT = 3 };
inline const char* roleName(uint8_t r) {
  switch (r) { case ROLE_HUB: return "hub"; case ROLE_SHIN_L: return "shinL"; case ROLE_SHIN_R: return "shinR"; default: return "unknown"; }
}

enum NodeState : uint8_t { ST_BOOT = 0, ST_IDLE = 1, ST_LOGGING = 2, ST_RUNNING = 3, ST_UPLOADING = 4, ST_ERROR = 5 };
inline const char* stateName(uint8_t s) {
  switch (s) { case ST_BOOT: return "boot"; case ST_IDLE: return "idle"; case ST_LOGGING: return "logging";
               case ST_RUNNING: return "running"; case ST_UPLOADING: return "uploading"; default: return "error"; }
}

enum Cmd : uint8_t { CMD_NONE = 0, CMD_NEW_SESSION = 1, CMD_MARK = 2, CMD_START_RUN = 3, CMD_STOP = 4, CMD_UPLOAD = 5, CMD_CALIBRATE = 6, CMD_POSE = 7 };

// ---------- ESP-NOW protocol ----------
static const uint16_t MSG_MAGIC = 0x534D;  // "SM"
static const uint8_t PROTO_VER = 1;
enum MsgType : uint8_t { MSG_HELLO = 1, MSG_HELLO_ACK = 2, MSG_CMD = 3, MSG_ACK = 4, MSG_BEACON = 5, MSG_STATUS = 6, MSG_STEP = 7, MSG_POSE = 8 };

struct __attribute__((packed)) MsgHeader { uint16_t magic; uint8_t ver; uint8_t type; uint8_t role; };
struct __attribute__((packed)) MsgHello { MsgHeader h; uint8_t channel; };
struct __attribute__((packed)) MsgCmd {
  MsgHeader h; uint32_t cmdId; uint8_t cmd;
  char sessionId[24];   // e.g. 20261209-101530
  int64_t utcMs;        // UTC ms at hubUs (new session only)
  int64_t hubUs;        // hub esp_timer time when the command was sent
  char label[24];       // calibration mark label
};
struct __attribute__((packed)) MsgAck { MsgHeader h; uint32_t cmdId; uint8_t ok; };
struct __attribute__((packed)) MsgBeacon { MsgHeader h; uint32_t seq; int64_t hubUs; };
// Live step event (shin -> hub), sent at every FSR initial contact. Times are the shin's esp_timer us;
// the hub converts icUs to its own clock with its receive time and (sendUs - icUs).
struct __attribute__((packed)) MsgStep {
  MsgHeader h; uint32_t seq;
  int64_t icUs;          // initial contact (first FSR sample above the on-threshold)
  int64_t sendUs;        // when the radio packet was sent
  uint16_t stanceMs;     // previous completed stance (IC -> toe-off) of this foot
  uint16_t strideMs;     // this IC - previous IC of the same foot (0 if > 3 s)
  uint16_t fsrPeak;      // peak raw FSR during the previous stance
  uint16_t thrOn, thrOff;// current adaptive thresholds (raw ADC)
  uint32_t contacts;     // total contacts since boot
};

// Live pose (shin -> hub, 10 Hz, only while the app's Live view asks for it): low-passed gravity and the stored base
struct __attribute__((packed)) MsgPose {
  MsgHeader h;
  int16_t g[3];          // low-passed accelerometer, mg (sensor frame)
  int16_t b[3];          // calibrated base gravity direction x 10000 (0,0,0 = not calibrated)
  uint16_t fsr;          // raw FSR (0 if none)
  uint16_t bmag10;       // |B| in 0.1 uT (0 if no magnetometer)
  uint16_t gyroDps;      // peak |gyro| since the last pose message
  uint8_t contact;
};

enum StatusFlags : uint16_t {
  F_IMU_OK = 1, F_MAG_OK = 2, F_HAS_MAG = 4, F_FSR_CONTACT = 8, F_FLASH_FULL = 16,
  F_WIFI = 32, F_CLOUD = 64, F_TIME = 128, F_HAS_FSR = 256, F_LINKED = 512
};
struct __attribute__((packed)) NodeStatus {
  uint8_t role; uint8_t state; uint16_t flags;
  uint16_t battMv; uint32_t flashFreeKb; uint32_t flashTotalKb;
  uint16_t fsrRaw; uint16_t amaxMg; uint16_t gmaxDps; uint16_t bmag10;  // peaks since last status; |B| in 0.1 uT
  uint32_t samples; uint32_t drops; uint32_t beaconsRx; uint32_t lastBeaconSeq;
  uint16_t contacts; uint8_t pendingSessions; int8_t rssi;
  char sessionId[24];
  uint16_t fsrMin, fsrThrOn, fsrThrOff;   // FSR: minimum over the last second + current adaptive thresholds (raw ADC)
  int16_t tiltCdeg;     // angle between the current gravity direction and the calibrated base (0.01 deg); -1 = no base
  uint16_t calAgeMin;   // minutes since the base posture was set (65535 = never)
  uint8_t calState;     // 0 none, 1 measuring, 2 ok, 3 failed (moved)
  uint8_t calStillDps;  // peak gyro during the last calibration (deg/s)
};
struct __attribute__((packed)) MsgStatus { MsgHeader h; NodeStatus st; };

// ---------- log format ----------
enum StreamId : uint8_t { S_IMU = 0, S_MAG = 1, S_EDGE = 2, S_BEACON = 3, S_MARK = 4, S_COUNT = 5 };
inline const char* streamFile(uint8_t s) {
  switch (s) { case S_IMU: return "imu.bin"; case S_MAG: return "mag.bin"; case S_EDGE: return "fsr_edges.bin";
               case S_BEACON: return "beacons.bin"; default: return "marks.bin"; }
}
static const uint32_t BLOCK_MAGIC = 0x31424D53;  // bytes "SMB1"
static const size_t BLOCK_SIZE = 4096;

// Every file is a sequence of 4096-byte blocks: header + count records (+ zero padding).
// Delta-time streams (IMU, MAG): record time = t0Us + cumulative sum of dtUs (first record dtUs = 0).
// Event streams (EDGE, BEACON, MARK): records carry their own absolute tUs.
struct __attribute__((packed)) BlockHeader {
  uint32_t magic; uint8_t stream; uint8_t role; uint16_t recSize;
  uint32_t seq; uint16_t count; uint16_t flags;
  int64_t t0Us;      // local esp_timer time of first record (delta streams)
  uint32_t crc;      // CRC-32 (IEEE, as zlib.crc32) of the whole block with this field set to 0
  uint32_t reserved;
};
static_assert(sizeof(BlockHeader) == 32, "BlockHeader must be 32 bytes");

struct __attribute__((packed)) ImuRec { uint16_t dtUs; int16_t ax, ay, az, gx, gy, gz; uint16_t fsr; };  // mg, 0.1 deg/s, raw ADC
struct __attribute__((packed)) MagRec { uint16_t dtUs; int16_t mx, my, mz; };                            // 0.1 uT
struct __attribute__((packed)) EdgeRec { int64_t tUs; uint16_t fsr; uint8_t rising; uint8_t rsv; };
struct __attribute__((packed)) BeaconRec { int64_t localUs; int64_t hubUs; uint32_t seq; int8_t rssi; uint8_t rsv[3]; };
struct __attribute__((packed)) MarkRec { int64_t tUs; char label[24]; };

}  // namespace sm
