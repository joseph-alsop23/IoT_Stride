// Stride shin node (left or right): Seeed XIAO ESP32-S3.
// Board: "XIAO_ESP32S3" | PSRAM: OPI PSRAM | USB CDC On Boot: Enabled
// partitions.csv in this folder is used automatically. Copy secrets_example.h to secrets.h,
// set SM_ROLE / SM_HAS_MAG / SM_FB_EMAIL for the board you're flashing.
#include <Stride.h>
#include "secrets.h"
#ifndef SM_FSR_PIN
#define SM_FSR_PIN 1         // GPIO1 = D0; override in secrets.h
#endif
// Battery divider pin per shin: 2 = D1 (GPIO2), 3 = D2 (GPIO3).
#ifndef SM_VBAT_PIN_L
#define SM_VBAT_PIN_L 2
#endif
#ifndef SM_VBAT_PIN_R
#define SM_VBAT_PIN_R 2
#endif
#define SM_VBAT_PIN ((SM_ROLE) == sm::ROLE_SHIN_L ? SM_VBAT_PIN_L : SM_VBAT_PIN_R)
// Per-board battery scale (2.0 x V_multimeter / V_reported), chosen by role so one secrets.h serves both shins.
#ifndef SM_VBAT_SCALE_L
#define SM_VBAT_SCALE_L 2.0f
#endif
#ifndef SM_VBAT_SCALE_R
#define SM_VBAT_SCALE_R 2.0f
#endif
#define SM_VBAT_SCALE ((SM_ROLE) == sm::ROLE_SHIN_L ? SM_VBAT_SCALE_L : SM_VBAT_SCALE_R)

static const sm::NodeConfig CFG = {
  SM_ROLE,
  5, 6,          // I2C SDA = GPIO5 (D4), SCL = GPIO6 (D5)
  SM_FSR_PIN,    // FSR divider: FSR from 3V3 to the pin, 10k from the pin to GND
  SM_VBAT_PIN, SM_VBAT_SCALE,   // battery divider midpoint (D1 = GPIO2, D2 = GPIO3), 2 x 220k
  SM_HAS_MAG,    // MMC5603 on the right shin
  208,           // shin IMU rate (Hz)
  SM_NETS, sizeof(SM_NETS) / sizeof(SM_NETS[0]),
  SM_ALLOW_HOTSPOT_UPLOAD,
  SM_FB_API_KEY, SM_FB_DB_URL, SM_FB_BUCKET, SM_FB_EMAIL, SM_FB_PASSWORD,
  SM_MAC_HUB, SM_MAC_SHINL, SM_MAC_SHINR,
  SM_PMK, SM_LMK,
  1
};

void setup() {
#ifdef SM_NO_UPLOAD
  sm::setUploads(false);   // sessions stay on flash for tools/usb_download.py
#endif
  sm::begin(CFG);
}
void loop() { sm::loop(); }
