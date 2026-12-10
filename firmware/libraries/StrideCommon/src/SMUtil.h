#pragma once
#include <Arduino.h>

namespace sm {

uint32_t crc32(const uint8_t* data, size_t len, uint32_t prev = 0);  // IEEE CRC-32, same as Python zlib.crc32(data, prev)

// Minimal JSON field extraction for flat Firebase responses (no nesting needed).
bool jsonString(const String& json, const char* key, String& out);
bool jsonNumber(const String& json, const char* key, double& out);
String jsonEscape(const String& s);

String urlEncode(const String& s);
String macToString(const uint8_t* mac);

int64_t nowUs();             // esp_timer microseconds since boot
bool utcValid();             // true once NTP has set the clock
int64_t utcMs();             // current UTC in ms (0 if not valid)
String sessionIdFromUtc(int64_t utcMs);  // "YYYYMMDD-HHMMSS"

}  // namespace sm
