#pragma once
// Stride node runtime. Sketches call sm::begin(cfg) in setup() and sm::loop() in loop().
#include <Arduino.h>
#include "SMConfig.h"
#include "SMTypes.h"

namespace sm {
// Hub only: offline mode = no Wi-Fi/cloud at all (fixed ESP-NOW channel, no channel-hopping scans).
// Commands come over USB Serial and steps/status are printed there (tools/stride_serial.html).
void setOffline(bool on);
// Cloud uploads of stored sessions (default on). Off = sessions stay on flash until downloaded over USB.
void setUploads(bool on);
void begin(const NodeConfig& cfg);
void loop();
}  // namespace sm
