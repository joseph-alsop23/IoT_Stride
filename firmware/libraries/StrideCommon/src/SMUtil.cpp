#include "SMUtil.h"
#include <esp_timer.h>
#include <sys/time.h>
#include <time.h>

namespace sm {

uint32_t crc32(const uint8_t* data, size_t len, uint32_t prev) {
  static uint32_t table[256];
  static bool init = false;
  if (!init) {
    for (uint32_t i = 0; i < 256; i++) {
      uint32_t c = i;
      for (int k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
      table[i] = c;
    }
    init = true;
  }
  uint32_t c = prev ^ 0xFFFFFFFFu;   // chainable: crc32(b, n2, crc32(a, n1)) == crc32(a+b)
  for (size_t i = 0; i < len; i++) c = table[(c ^ data[i]) & 0xFF] ^ (c >> 8);
  return c ^ 0xFFFFFFFFu;
}

static int findKey(const String& json, const char* key) {
  String k = String("\"") + key + "\"";
  int i = json.indexOf(k);
  if (i < 0) return -1;
  i = json.indexOf(':', i + k.length());
  if (i < 0) return -1;
  i++;
  while (i < (int)json.length() && (json[i] == ' ' || json[i] == '\n' || json[i] == '\r' || json[i] == '\t')) i++;
  return i;
}

bool jsonString(const String& json, const char* key, String& out) {
  int i = findKey(json, key);
  if (i < 0 || i >= (int)json.length() || json[i] != '"') return false;
  out = "";
  for (int j = i + 1; j < (int)json.length(); j++) {
    char c = json[j];
    if (c == '\\' && j + 1 < (int)json.length()) { out += json[++j]; continue; }
    if (c == '"') return true;
    out += c;
  }
  return false;
}

bool jsonNumber(const String& json, const char* key, double& out) {
  int i = findKey(json, key);
  if (i < 0 || i >= (int)json.length()) return false;
  if (json[i] == '"') i++;  // numbers sometimes arrive quoted
  int j = i;
  while (j < (int)json.length() && (isdigit((unsigned char)json[j]) || json[j] == '-' || json[j] == '.' || json[j] == 'e' || json[j] == 'E' || json[j] == '+')) j++;
  if (j == i) return false;
  out = atof(json.substring(i, j).c_str());
  return true;
}

String jsonEscape(const String& s) {
  String o;
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '"' || c == '\\') { o += '\\'; o += c; }
    else if ((uint8_t)c < 0x20) o += ' ';
    else o += c;
  }
  return o;
}

String urlEncode(const String& s) {
  const char* hex = "0123456789ABCDEF";
  String o;
  for (size_t i = 0; i < s.length(); i++) {
    uint8_t c = s[i];
    if (isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~') o += (char)c;
    else { o += '%'; o += hex[c >> 4]; o += hex[c & 15]; }
  }
  return o;
}

String macToString(const uint8_t* m) {
  char b[18];
  snprintf(b, sizeof b, "%02X:%02X:%02X:%02X:%02X:%02X", m[0], m[1], m[2], m[3], m[4], m[5]);
  return String(b);
}

int64_t nowUs() { return esp_timer_get_time(); }

bool utcValid() {
  struct timeval tv; gettimeofday(&tv, nullptr);
  return tv.tv_sec > 1700000000;  // after Nov 2023
}

int64_t utcMs() {
  struct timeval tv; gettimeofday(&tv, nullptr);
  if (tv.tv_sec < 1700000000) return 0;
  return (int64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
}

String sessionIdFromUtc(int64_t ms) {
  time_t t = (time_t)(ms / 1000);
  struct tm g; gmtime_r(&t, &g);
  char b[24];
  snprintf(b, sizeof b, "%04d%02d%02d-%02d%02d%02d", g.tm_year + 1900, g.tm_mon + 1, g.tm_mday, g.tm_hour, g.tm_min, g.tm_sec);
  return String(b);
}

}  // namespace sm
