#pragma once
// Per-node configuration, filled in by each sketch from its secrets.h.
#include <Arduino.h>

namespace sm {

struct WifiNet {
  const char* ssid;
  const char* pass;
  bool hotspot;  // true for the iPhone Personal Hotspot (mobile data)
};

struct NodeConfig {
  uint8_t role;              // ROLE_HUB / ROLE_SHIN_L / ROLE_SHIN_R
  int sdaPin, sclPin;        // I2C (IMU + magnetometer)
  int fsrPin;                // -1 if none
  int vbatPin;               // -1 if none; midpoint of 2 x 220k divider
  float vbatScale;           // 2.0 for a 1:1 divider
  bool hasMag;               // MMC5603 fitted
  uint16_t imuHz;            // 208 (shins) or 104 (hub)
  const WifiNet* nets;       // known networks, in order of preference
  uint8_t netCount;
  bool allowHotspotUpload;   // upload raw files over the hotspot (uses mobile data)
  // Firebase (from the web app config in the Firebase console)
  const char* fbApiKey;
  const char* fbDbUrl;       // e.g. https://stride-xxxx-default-rtdb.europe-west1.firebasedatabase.app
  const char* fbBucket;      // e.g. stride-xxxx.firebasestorage.app
  const char* fbEmail;       // this device's account, e.g. hub@stride.example
  const char* fbPassword;
  // ESP-NOW
  uint8_t hubMac[6], shinLMac[6], shinRMac[6];
  const char* pmk;           // exactly 16 characters, same on all nodes
  const char* lmk;           // exactly 16 characters, same on all nodes
  uint8_t defaultChannel;    // hub channel when it has no Wi-Fi
};

}  // namespace sm
