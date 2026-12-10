#pragma once
#include <Arduino.h>
#include <Wire.h>

namespace sm {

// 6-axis IMU, auto-detected: LSM6DS3/LSM6DS3TR-C (0x6A/0x6B) or MPU-6500 family (0x68/0x69).
// Range +-16 g and +-2000 deg/s on both, so a run's impacts don't clip.
class Imu {
 public:
  bool begin(TwoWire& w, uint16_t hz);
  bool read(int16_t& axMg, int16_t& ayMg, int16_t& azMg, int16_t& gx10, int16_t& gy10, int16_t& gz10);
  bool ok() const { return type_ != NONE; }
  const char* name() const { return name_; }
 private:
  enum Type { NONE, LSM6DS3, MPU6500 } type_ = NONE;
  uint8_t addr_ = 0;
  TwoWire* w_ = nullptr;
  char name_[24] = "not found";
};

// Adafruit MMC5603 (MMC56x3) magnetometer at 0x30, continuous mode.
class Mag {
 public:
  bool begin(TwoWire& w, uint16_t odrHz);
  bool read(int16_t& mx10, int16_t& my10, int16_t& mz10);  // 0.1 uT
  bool ok() const { return ok_; }
 private:
  bool ok_ = false;
  TwoWire* w_ = nullptr;
};

// I2C helpers
bool i2cWrite8(TwoWire& w, uint8_t addr, uint8_t reg, uint8_t val);
bool i2cRead(TwoWire& w, uint8_t addr, uint8_t reg, uint8_t* buf, uint8_t n);
int i2cRead8(TwoWire& w, uint8_t addr, uint8_t reg);

}  // namespace sm
