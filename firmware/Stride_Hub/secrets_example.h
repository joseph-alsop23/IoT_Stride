#pragma once
// Copy this file to secrets.h (same folder) and fill it in. secrets.h is gitignored.
// Device account created in Firebase Auth (see SETUP.md step 3).
#define SM_FB_EMAIL    "hub@stride.example"
#define SM_FB_PASSWORD "YOUR_HUB_DEVICE_PASSWORD"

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

// Battery divider scale from the multimeter check: 2.0 * V_multimeter / V_reported
#define SM_VBAT_SCALE 2.0f
