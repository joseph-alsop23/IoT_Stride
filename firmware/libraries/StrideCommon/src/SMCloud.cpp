#include "SMCloud.h"
#include <WiFi.h>
#include <HTTPClient.h>
#include <esp_wifi.h>
#include <time.h>
#include "SMCerts.h"
#include "SMUtil.h"
#include "mbedtls/base64.h"
#include <esp_heap_caps.h>

namespace sm {

Cloud cloud;

// Store the config and pin Google's root CAs on every TLS client, so the server certificate is verified.
void Cloud::begin(const NodeConfig& cfg) {
  cfg_ = &cfg;
  dbCli_.setCACert(SM_ROOT_CA);
  authCli_.setCACert(SM_ROOT_CA);
  stCli_.setCACert(SM_ROOT_CA);
  dbCli_.setTimeout(15);
  stCli_.setTimeout(30);
}

bool Cloud::wifiUp() const { return WiFi.status() == WL_CONNECTED; }
String Cloud::ssid() const { return wifiUp() ? WiFi.SSID() : String(""); }

// Scan, then join the first configured network that is visible (the phone hotspot only if allowed).
bool Cloud::connectWifi(bool allowHotspot, uint32_t timeoutMs) {
  if (wifiUp()) return true;
  int n = WiFi.scanNetworks(false, false);
  for (uint8_t i = 0; i < cfg_->netCount; i++) {
    const WifiNet& net = cfg_->nets[i];
    if (net.hotspot && !allowHotspot) continue;
    bool seen = false;
    for (int k = 0; k < n; k++) if (WiFi.SSID(k) == net.ssid) { seen = true; break; }
    if (!seen) continue;
    Serial.printf("[wifi] joining %s\n", net.ssid);
    WiFi.begin(net.ssid, net.pass);
    uint32_t t0 = millis();
    while (!wifiUp() && millis() - t0 < timeoutMs) delay(100);
    if (wifiUp()) {
      esp_wifi_set_ps(WIFI_PS_NONE);
      hotspot_ = net.hotspot; netIndex_ = i;
      Serial.printf("[wifi] connected to %s, channel %d, RSSI %d dBm, IP %s\n", net.ssid, WiFi.channel(), WiFi.RSSI(),
                    WiFi.localIP().toString().c_str());
      WiFi.scanDelete();
      return true;
    }
    WiFi.disconnect(false, false);
  }
  WiFi.scanDelete();
  return false;
}

// Drop Wi-Fi (shins after an upload), returning the radio to ESP-NOW on the hub's channel.
void Cloud::disconnectWifi() {
  WiFi.disconnect(false, false);
  idToken_ = "";
  dbCli_.stop(); authCli_.stop(); stCli_.stop();
}

// Set UTC from NTP (time.google.com, pool.ntp.org); session IDs and the UTC/hub clock pair depend on it.
bool Cloud::syncTime(uint32_t timeoutMs) {
  if (!wifiUp()) return utcValid();
  configTime(0, 0, "time.google.com", "pool.ntp.org");
  uint32_t t0 = millis();
  while (!utcValid() && millis() - t0 < timeoutMs) delay(100);
  if (utcValid()) Serial.printf("[time] UTC %s\n", sessionIdFromUtc(utcMs()).c_str());
  return utcValid();
}

bool Cloud::request(NetworkClientSecure& cli, const String& url, const char* method, const uint8_t* body, size_t len,
                    const char* contentType, const String& auth, String& resp, int& code) {
  if (!wifiUp()) { lastError = "no wifi"; return false; }
  HTTPClient& http = (&cli == &dbCli_) ? dbHttp_ : (&cli == &authCli_) ? authHttp_ : stHttp_;
  http.setReuse(true);
  http.setTimeout(len > 20000 ? 20000 : 6000);   // small writes/polls: fail fast instead of hanging the cloud task
  http.setConnectTimeout(6000);
  if (!http.begin(cli, url)) { lastError = "begin failed"; cli.stop(); return false; }
  if (contentType) http.addHeader("Content-Type", contentType);
  if (auth.length()) http.addHeader("Authorization", auth);
  uint32_t t0 = millis();
  code = http.sendRequest(method, (uint8_t*)body, len);
  // A 204 (print=silent writes) has no body and no Content-Length: getString() would wait for the socket to close,
  // i.e. the full read timeout, on every write. That was the 7 s (and earlier 20 s) stall per status write.
  resp = (code > 0 && code != 204 && http.getSize() != 0) ? http.getString() : String("");
  lastLatencyMs = millis() - t0;
  http.end();
  if (lastLatencyMs > 2500) {
    String path = url.substring(0, url.indexOf('?')); path = path.substring(path.indexOf('/', 8));
    Serial.printf("[fb] slow %s %s: %u ms (code %d)\n", method, path.c_str(), (unsigned)lastLatencyMs, code);
  }
  if (code < 200 || code >= 300) {
    lastError = String(method) + " " + code + " " + resp.substring(0, 160);
    // a kept-alive socket the server already closed looks "connected" and then hangs every later request:
    // drop it so the next request opens a fresh TLS connection
    cli.stop();
    return false;
  }
  return true;
}

// Firebase Auth REST sign-in with this device's email/password; keeps the ID token and its lifetime (1 h).
bool Cloud::signIn() {
  String url = String("https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=") + cfg_->fbApiKey;
  String body = String("{\"email\":\"") + cfg_->fbEmail + "\",\"password\":\"" + jsonEscape(cfg_->fbPassword) +
                "\",\"returnSecureToken\":true}";
  String resp; int code;
  if (!request(authCli_, url, "POST", (const uint8_t*)body.c_str(), body.length(), "application/json", "", resp, code)) {
    Serial.printf("[fb] sign-in failed: %s\n", lastError.c_str());
    idToken_ = "";
    return false;
  }
  String tok; double ttl = 3600;
  if (!jsonString(resp, "idToken", tok)) { lastError = "no idToken"; return false; }
  jsonNumber(resp, "expiresIn", ttl);
  idToken_ = tok; tokenAt_ = millis(); tokenTtlS_ = (uint32_t)ttl;
  Serial.printf("[fb] signed in as %s\n", cfg_->fbEmail);
  return true;
}

// Re-sign-in 5 minutes before the ID token expires, so a long upload never fails on an expired token.
bool Cloud::ensureSignedIn() {
  if (!wifiUp()) return false;
  if (idToken_.length() && millis() - tokenAt_ < (tokenTtlS_ - 300) * 1000UL) return true;
  return signIn();
}

// Realtime Database REST GET of one path (JSON), authenticated with the ID token.
bool Cloud::rtdbGet(const String& path, String& out) {
  if (!ensureSignedIn()) return false;
  int code;
  return request(dbCli_, String(cfg_->fbDbUrl) + path + ".json?auth=" + idToken_, "GET", nullptr, 0, nullptr, "", out, code);
}

// Realtime Database REST PUT (replace) with print=silent, so the server answers 204 with no body.
bool Cloud::rtdbPut(const String& path, const String& json) {
  if (!ensureSignedIn()) return false;
  String resp; int code;
  return request(dbCli_, String(cfg_->fbDbUrl) + path + ".json?print=silent&auth=" + idToken_, "PUT",
                 (const uint8_t*)json.c_str(), json.length(), "application/json", "", resp, code);
}

// Realtime Database REST PATCH (merge children) with print=silent.
bool Cloud::rtdbPatch(const String& path, const String& json) {
  if (!ensureSignedIn()) return false;
  String resp; int code;
  return request(dbCli_, String(cfg_->fbDbUrl) + path + ".json?print=silent&auth=" + idToken_, "PATCH",
                 (const uint8_t*)json.c_str(), json.length(), "application/json", "", resp, code);
}

// Fallback upload path: write raw bytes as one base64 JSON string (PSRAM buffer) when Cloud Storage refuses.
bool Cloud::rtdbPutBytes(const String& path, const uint8_t* data, size_t len) {
  if (!ensureSignedIn()) return false;
  size_t cap = 4 * ((len + 2) / 3) + 3;
  uint8_t* b = (uint8_t*)heap_caps_malloc(cap, MALLOC_CAP_SPIRAM);
  if (!b) b = (uint8_t*)malloc(cap);
  if (!b) { lastError = "no memory for base64"; return false; }
  size_t olen = 0;
  b[0] = '"';
  if (mbedtls_base64_encode(b + 1, cap - 2, &olen, data, len) != 0) { free(b); lastError = "base64 failed"; return false; }
  b[1 + olen] = '"';
  String resp; int code;
  bool ok = request(dbCli_, String(cfg_->fbDbUrl) + path + ".json?print=silent&auth=" + idToken_, "PUT", b, olen + 2,
                    "application/json", "", resp, code);
  free(b);
  return ok;
}

// Cloud Storage upload of one part through the Firebase Storage REST API; returns the server's MD5 so the caller
// can compare it with its own.
bool Cloud::storageUpload(const String& object, const uint8_t* data, size_t len, String& md5b64) {
  if (!ensureSignedIn()) return false;
  String url = String("https://firebasestorage.googleapis.com/v0/b/") + cfg_->fbBucket + "/o?name=" + urlEncode(object);
  String resp; int code;
  if (!request(stCli_, url, "POST", data, len, "application/octet-stream", String("Firebase ") + idToken_, resp, code)) return false;
  return jsonString(resp, "md5Hash", md5b64);
}

}  // namespace sm
