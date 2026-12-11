#include "SMSensors.h"
#include <math.h>

namespace sm {

// Write one register over I2C; true on ACK.
bool i2cWrite8(TwoWire& w, uint8_t addr, uint8_t reg, uint8_t val) {
  w.beginTransmission(addr); w.write(reg); w.write(val);
  return w.endTransmission() == 0;
}

// Burst-read n registers starting at reg (repeated start).
bool i2cRead(TwoWire& w, uint8_t addr, uint8_t reg, uint8_t* buf, uint8_t n) {
  w.beginTransmission(addr); w.write(reg);
  if (w.endTransmission(false) != 0) return false;
  if (w.requestFrom((int)addr, (int)n) != n) return false;
  for (uint8_t i = 0; i < n; i++) buf[i] = w.read();
  return true;
}

// Read one register, or -1 if the device does not answer.
int i2cRead8(TwoWire& w, uint8_t addr, uint8_t reg) {
  uint8_t v;
  return i2cRead(w, addr, reg, &v, 1) ? v : -1;
}

// Round and saturate to int16 for the packed log records.
static int16_t clamp16(float v) {
  if (v > 32767) return 32767;
  if (v < -32768) return -32768;
  return (int16_t)lroundf(v);
}

// ---------- IMU ----------
bool Imu::begin(TwoWire& w, uint16_t hz) {
  w_ = &w; type_ = NONE;
  const uint8_t lsm[] = {0x6A, 0x6B}, mpu[] = {0x68, 0x69};
  for (uint8_t a : lsm) {
    int who = i2cRead8(w, a, 0x0F);
    if (who == 0x69 || who == 0x6A) { type_ = LSM6DS3; addr_ = a; break; }
  }
  if (type_ == NONE) for (uint8_t a : mpu) {
    int who = i2cRead8(w, a, 0x75);
    if (who == 0x70 || who == 0x71 || who == 0x73 || who == 0x68) { type_ = MPU6500; addr_ = a; break; }
  }
  if (type_ == LSM6DS3) {
    uint8_t odr = hz > 150 ? 0x50 : 0x40;           // 208 Hz or 104 Hz
    i2cWrite8(w, addr_, 0x12, 0x44);                 // CTRL3_C: BDU + auto-increment
    i2cWrite8(w, addr_, 0x10, odr | 0x04);           // CTRL1_XL: ODR, +-16 g
    i2cWrite8(w, addr_, 0x11, odr | 0x0C);           // CTRL2_G: ODR, 2000 dps
    snprintf(name_, sizeof name_, "LSM6DS3@0x%02X", addr_);
  } else if (type_ == MPU6500) {
    i2cWrite8(w, addr_, 0x6B, 0x80); delay(100);     // reset
    i2cWrite8(w, addr_, 0x6B, 0x01);                 // wake, PLL clock
    i2cWrite8(w, addr_, 0x1A, 0x01);                 // gyro DLPF 184 Hz (1 kHz internal)
    i2cWrite8(w, addr_, 0x19, (uint8_t)(1000 / hz - 1));  // sample-rate divider
    i2cWrite8(w, addr_, 0x1B, 0x18);                 // 2000 dps
    i2cWrite8(w, addr_, 0x1C, 0x18);                 // +-16 g
    i2cWrite8(w, addr_, 0x1D, 0x01);                 // accel DLPF 218 Hz
    snprintf(name_, sizeof name_, "MPU-6500@0x%02X", addr_);
  }
  return type_ != NONE;
}

// Read one accel+gyro sample in a single burst and convert to mg and 0.1 deg/s (the log units).
bool Imu::read(int16_t& ax, int16_t& ay, int16_t& az, int16_t& gx, int16_t& gy, int16_t& gz) {
  uint8_t b[14];
  if (type_ == LSM6DS3) {
    if (!i2cRead(*w_, addr_, 0x22, b, 12)) return false;
    int16_t g[3], a[3];
    for (int i = 0; i < 3; i++) {
      g[i] = (int16_t)(b[2 * i] | (b[2 * i + 1] << 8));
      a[i] = (int16_t)(b[6 + 2 * i] | (b[7 + 2 * i] << 8));
    }
    ax = clamp16(a[0] * 0.488f); ay = clamp16(a[1] * 0.488f); az = clamp16(a[2] * 0.488f);  // 0.488 mg/LSB
    gx = clamp16(g[0] * 0.70f);  gy = clamp16(g[1] * 0.70f);  gz = clamp16(g[2] * 0.70f);   // 70 mdps/LSB -> 0.1 dps
    return true;
  }
  if (type_ == MPU6500) {
    if (!i2cRead(*w_, addr_, 0x3B, b, 14)) return false;
    int16_t a[3], g[3];
    for (int i = 0; i < 3; i++) {
      a[i] = (int16_t)((b[2 * i] << 8) | b[2 * i + 1]);
      g[i] = (int16_t)((b[8 + 2 * i] << 8) | b[9 + 2 * i]);
    }
    ax = clamp16(a[0] / 2.048f); ay = clamp16(a[1] / 2.048f); az = clamp16(a[2] / 2.048f);     // 2048 LSB/g
    gx = clamp16(g[0] * 10.0f / 16.4f); gy = clamp16(g[1] * 10.0f / 16.4f); gz = clamp16(g[2] * 10.0f / 16.4f);
    return true;
  }
  return false;
}

// ---------- MMC5603 ----------
static const uint8_t MMC = 0x30;

// MMC5603 in continuous mode at odrHz with automatic set/reset (removes the sensor's offset drift).
bool Mag::begin(TwoWire& w, uint16_t odrHz) {
  w_ = &w; ok_ = false;
  int id = i2cRead8(w, MMC, 0x39);
  if (id < 0) return false;
  i2cWrite8(w, MMC, 0x1C, 0x80); delay(20);           // software reset
  i2cWrite8(w, MMC, 0x1B, 0x08); delay(1);            // SET
  i2cWrite8(w, MMC, 0x1B, 0x10); delay(1);            // RESET
  i2cWrite8(w, MMC, 0x1A, (uint8_t)min<uint16_t>(odrHz, 255));  // ODR
  i2cWrite8(w, MMC, 0x1B, 0xA0);                      // cmm_freq_en + auto set/reset
  i2cWrite8(w, MMC, 0x1D, 0x10);                      // continuous mode
  ok_ = (id == 0x10);
  return ok_;
}

// Read one magnetometer sample (20-bit) and convert to 0.1 uT.
bool Mag::read(int16_t& mx, int16_t& my, int16_t& mz) {
  uint8_t b[9];
  if (!ok_ || !i2cRead(*w_, MMC, 0x00, b, 9)) return false;
  int32_t x = (int32_t)(((uint32_t)b[0] << 12) | ((uint32_t)b[1] << 4) | (b[6] >> 4)) - 524288;
  int32_t y = (int32_t)(((uint32_t)b[2] << 12) | ((uint32_t)b[3] << 4) | (b[7] >> 4)) - 524288;
  int32_t z = (int32_t)(((uint32_t)b[4] << 12) | ((uint32_t)b[5] << 4) | (b[8] >> 4)) - 524288;
  mx = clamp16(x * 0.0625f); my = clamp16(y * 0.0625f); mz = clamp16(z * 0.0625f);  // 0.00625 uT/LSB -> 0.1 uT
  return true;
}

}  // namespace sm
