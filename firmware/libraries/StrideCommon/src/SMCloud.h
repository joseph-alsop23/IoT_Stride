#pragma once
// Wi-Fi, NTP time and Firebase REST (Auth, Realtime Database, Cloud Storage) over TLS.
#include <Arduino.h>
#include <NetworkClientSecure.h>
#include <HTTPClient.h>
#include "SMConfig.h"

namespace sm {

class Cloud {
 public:
  void begin(const NodeConfig& cfg);

  // Wi-Fi: scans, then joins the first known network that is visible and allowed.
  bool connectWifi(bool allowHotspot, uint32_t timeoutMs);
  bool wifiUp() const;
  bool onHotspot() const { return wifiUp() && hotspot_; }
  String ssid() const;
  void disconnectWifi();
  bool syncTime(uint32_t timeoutMs);

  // Firebase
  bool ensureSignedIn();
  bool signedIn() const { return idToken_.length() > 0; }
  bool rtdbGet(const String& path, String& out);
  bool rtdbPut(const String& path, const String& json);
  bool rtdbPatch(const String& path, const String& json);
  bool storageUpload(const String& object, const uint8_t* data, size_t len, String& md5b64);
  // Raw bytes -> Realtime Database as one base64 JSON string (Cloud Storage is not available on this project)
  bool rtdbPutBytes(const String& path, const uint8_t* data, size_t len);

  String lastError;
  uint32_t lastLatencyMs = 0;

 private:
  bool request(NetworkClientSecure& cli, const String& url, const char* method, const uint8_t* body, size_t len,
               const char* contentType, const String& auth, String& resp, int& code);
  bool signIn();
  const NodeConfig* cfg_ = nullptr;
  NetworkClientSecure dbCli_, authCli_, stCli_;
  // one long-lived HTTPClient per connection: a stack HTTPClient closes its socket in its destructor, which forced a
  // full TLS handshake (~2 s) on every request; kept here, keep-alive reuses the connection (~0.2 s per request)
  HTTPClient dbHttp_, authHttp_, stHttp_;
  String idToken_;
  uint32_t tokenAt_ = 0, tokenTtlS_ = 0;
  bool hotspot_ = false;
  int netIndex_ = -1;
};

extern Cloud cloud;

}  // namespace sm
