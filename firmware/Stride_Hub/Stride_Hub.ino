// Stride pelvis hub: Seeed XIAO ESP32-S3 (same board as the shins).
// Board: "XIAO_ESP32S3" | PSRAM: OPI PSRAM | USB CDC On Boot: Enabled
// partitions.csv in this folder is used automatically. Copy secrets_example.h to secrets.h and fill it in.
#include <Stride.h>
#include "secrets.h"
#ifndef SM_VBAT_SCALE
#define SM_VBAT_SCALE 2.0f   // set per board in secrets.h after the multimeter check
#endif

static const sm::NodeConfig CFG = {
  sm::ROLE_HUB,
  5, 6,          // I2C SDA = GPIO5 (D4), SCL = GPIO6 (D5)
  -1,            // no FSR on the hub
  3, SM_VBAT_SCALE,       // battery divider midpoint on D2 = GPIO3 (2 x 220k)
  false,         // no magnetometer
  104,           // pelvis IMU rate (Hz)
  SM_NETS, sizeof(SM_NETS) / sizeof(SM_NETS[0]),
  true,          // hub may upload over the hotspot (small files)
  SM_FB_API_KEY, SM_FB_DB_URL, SM_FB_BUCKET, SM_FB_EMAIL, SM_FB_PASSWORD,
  SM_MAC_HUB, SM_MAC_SHINL, SM_MAC_SHINR,
  SM_PMK, SM_LMK,
  1              // ESP-NOW channel when the hub has no Wi-Fi
};

void setup() {
#ifdef SM_NO_UPLOAD
  sm::setUploads(false);   // sessions stay on flash for tools/usb_download.py
#endif
#ifdef SM_OFFLINE
  sm::setOffline(true);   // USB-Serial control, no Wi-Fi (tools/stride_serial.html)
#endif
  sm::begin(CFG);
}
void loop() { sm::loop(); }
