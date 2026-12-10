#pragma once
// Copy this file to secrets.h (same folder) and fill it in. secrets.h is gitignored.
// Flash the LEFT shin with ROLE_SHIN_L / false / shinl@..., the RIGHT shin with ROLE_SHIN_R / true / shinr@...
#define SM_ROLE        sm::ROLE_SHIN_L
#define SM_HAS_MAG     false
#define SM_FB_EMAIL    "shinl@stride.example"
#define SM_FB_PASSWORD "YOUR_SHIN_DEVICE_PASSWORD"
// Raw uploads over the hotspot use ~6 MB of mobile data per shin per run.
#define SM_ALLOW_HOTSPOT_UPLOAD false

// ---- Wi-Fi networks, in order of preference ----
// hotspot = true marks the iPhone Personal Hotspot (turn on "Maximise Compatibility").
static const sm::WifiNet SM_NETS[] = {
  {"YOUR_HOME_WIFI", "YOUR_HOME_WIFI_PASSWORD", false},
  {"YOUR_IPHONE_HOTSPOT_NAME", "YOUR_HOTSPOT_PASSWORD", true},
};

// ---- Firebase (Project settings > General > Your apps > Web app config) ----
#define SM_FB_API_KEY  "YOUR_FIREBASE_API_KEY"
#define SM_FB_DB_URL   "https://YOUR_PROJECT-default-rtdb.europe-west1.firebasedatabase.app"
#define SM_FB_BUCKET   "YOUR_PROJECT.firebasestorage.app"

// ---- ESP-NOW: MAC addresses printed by each board at boot (also by ESPNOW_Test) ----
#define SM_MAC_HUB    {0x98, 0xC3, 0x77, 0x63, 0x3D, 0xB8}
#define SM_MAC_SHINL  {0x00, 0x00, 0x00, 0x00, 0x00, 0x00}
#define SM_MAC_SHINR  {0x00, 0x00, 0x00, 0x00, 0x00, 0x00}
// Encryption keys: exactly 16 characters each, identical on all three nodes.
#define SM_PMK "CHANGE_ME_16CHAR"
#define SM_LMK "CHANGE_ME_TOO_16"

// Battery divider scale per shin from the multimeter check: 2.0 * V_multimeter / V_reported
#define SM_VBAT_SCALE_L 2.0f
#define SM_VBAT_SCALE_R 2.0f
// Battery divider middle: 2 = D1 (GPIO2), 3 = D2 (GPIO3)
#define SM_VBAT_PIN_L 2
#define SM_VBAT_PIN_R 2
// FSR pin: XIAO D0=1, D1=2, D2=3, D3=4, D8=7, D9=8, D10=9 (GPIO numbers)
#define SM_FSR_PIN 1
