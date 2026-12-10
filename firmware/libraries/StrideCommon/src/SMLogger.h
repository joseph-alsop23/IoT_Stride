#pragma once
// Session logger: each stream fills 4 KB blocks in RAM (PSRAM if present); a writer task appends
// full blocks to /s/<session>/<stream>.bin on LittleFS, so flash latency never stalls sampling.
#include <Arduino.h>
#include <FS.h>
#include <LittleFS.h>
#include <vector>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include "SMTypes.h"

namespace sm {

class Logger {
 public:
  bool begin(uint8_t role);
  bool openSession(const String& sessionId, const String& metaJson);
  void closeSession(const String& finalMetaJson);   // flushes and closes; safe to call when not open
  bool isOpen() const { return open_; }
  const String& sessionId() const { return sid_; }

  // Single producer per stream. tUs = esp_timer time of the sample/event.
  bool push(uint8_t stream, int64_t tUs, const void* rec);

  uint32_t drops() const { return drops_; }
  bool full() const { return full_; }
  uint32_t freeKb();
  uint32_t totalKb();

  // Stored sessions (for upload)
  void listSessions(std::vector<String>& out);
  void listFiles(const String& sessionId, std::vector<String>& names, std::vector<size_t>& sizes);
  bool removeSession(const String& sessionId);
  int pendingSessions();

 private:
  struct StreamState {
    uint8_t* buf = nullptr; uint16_t count = 0; uint16_t recSize = 0; uint16_t cap = 0;
    bool delta = false; int64_t lastUs = 0; uint32_t seq = 0;
  };
  struct Item { uint8_t stream; uint8_t* buf; };

  uint8_t* takeBuffer();
  void startBlock(uint8_t s, int64_t tUs);
  void finishBlock(uint8_t s);
  static void writerTask(void* arg);
  void writerLoop();

  uint8_t role_ = 0;
  bool open_ = false, accepting_ = false, full_ = false;
  String sid_;
  StreamState st_[S_COUNT];
  File files_[S_COUNT];
  QueueHandle_t freeQ_ = nullptr, fullQ_ = nullptr;
  SemaphoreHandle_t idle_ = nullptr;
  volatile uint32_t drops_ = 0;
  volatile uint32_t pendingWrites_ = 0;
  uint64_t bytesWritten_ = 0, budget_ = 0;
};

}  // namespace sm
