#include "SMLogger.h"
#include "SMUtil.h"
#include <esp_heap_caps.h>

namespace sm {

static const size_t FLASH_RESERVE = 160 * 1024;  // keep free for metadata/filesystem overhead
static portMUX_TYPE logMux = portMUX_INITIALIZER_UNLOCKED;

// Record size in bytes for each stream (must match tools/decode_session.py).
static uint16_t recSizeOf(uint8_t s) {
  switch (s) {
    case S_IMU: return sizeof(ImuRec);
    case S_MAG: return sizeof(MagRec);
    case S_EDGE: return sizeof(EdgeRec);
    case S_BEACON: return sizeof(BeaconRec);
    default: return sizeof(MarkRec);
  }
}

// Mount LittleFS (formatting on first use), allocate the block buffers in PSRAM and start the writer task.
bool Logger::begin(uint8_t role) {
  role_ = role;
  if (!LittleFS.begin(true, "/littlefs", 10, "spiffs")) {
    Serial.println("[log] LittleFS mount failed (check partition scheme / partitions.csv)");
    return false;
  }
  if (!LittleFS.exists("/s")) LittleFS.mkdir("/s");

  // Block pool: PSRAM if available, else a smaller internal pool.
  int n = 32;
  bool psram = psramFound();
  if (!psram) n = 8;
  freeQ_ = xQueueCreate(n, sizeof(uint8_t*));
  fullQ_ = xQueueCreate(n, sizeof(Item));
  int got = 0;
  for (int i = 0; i < n; i++) {
    uint8_t* p = psram ? (uint8_t*)heap_caps_malloc(BLOCK_SIZE, MALLOC_CAP_SPIRAM) : (uint8_t*)malloc(BLOCK_SIZE);
    if (!p) break;
    xQueueSend(freeQ_, &p, 0);
    got++;
  }
  for (uint8_t s = 0; s < S_COUNT; s++) {
    st_[s].recSize = recSizeOf(s);
    st_[s].cap = (BLOCK_SIZE - sizeof(BlockHeader)) / st_[s].recSize;
    st_[s].delta = (s == S_IMU || s == S_MAG);
  }
  xTaskCreatePinnedToCore(writerTask, "smWriter", 4096, this, 3, nullptr, 0);
  Serial.printf("[log] LittleFS %u/%u KB used, %d blocks in %s\n", (unsigned)(LittleFS.usedBytes() / 1024),
                (unsigned)(LittleFS.totalBytes() / 1024), got, psram ? "PSRAM" : "RAM");
  return got > 0;
}

// Take a free 4 KB buffer from the pool (non-blocking: if none is free the record is counted as dropped).
uint8_t* Logger::takeBuffer() {
  uint8_t* p = nullptr;
  if (xQueueReceive(freeQ_, &p, 0) != pdTRUE) return nullptr;
  return p;
}

// Begin a new block for stream s: reserve the header and remember the first record's time.
void Logger::startBlock(uint8_t s, int64_t tUs) {
  StreamState& S = st_[s];
  S.buf = takeBuffer();
  if (!S.buf) return;
  memset(S.buf, 0, BLOCK_SIZE);
  BlockHeader* h = (BlockHeader*)S.buf;
  h->magic = BLOCK_MAGIC; h->stream = s; h->role = role_; h->recSize = S.recSize;
  h->seq = S.seq++; h->t0Us = tUs;
  S.count = 0;
}

// Complete a block: fill the header (sequence, count, t0), compute the CRC-32 with the CRC field zeroed, and hand
// the buffer to the writer task.
void Logger::finishBlock(uint8_t s) {
  StreamState& S = st_[s];
  if (!S.buf) return;
  if (S.count == 0) { xQueueSend(freeQ_, &S.buf, 0); S.buf = nullptr; return; }
  bool over;
  portENTER_CRITICAL(&logMux);
  over = bytesWritten_ + BLOCK_SIZE > budget_;
  if (!over) { bytesWritten_ += BLOCK_SIZE; pendingWrites_++; }
  portEXIT_CRITICAL(&logMux);
  if (over) {
    full_ = true; accepting_ = false; drops_ += S.count;
    xQueueSend(freeQ_, &S.buf, 0); S.buf = nullptr;
    return;
  }
  BlockHeader* h = (BlockHeader*)S.buf;
  h->count = S.count; h->crc = 0;
  h->crc = crc32(S.buf, BLOCK_SIZE);
  Item it{s, S.buf};
  xQueueSend(fullQ_, &it, portMAX_DELAY);
  S.buf = nullptr;
}

// Append one record (called from the sampling tasks). Delta streams store the time since the previous record in a
// uint16, so a block is also closed early if that gap would overflow.
bool Logger::push(uint8_t s, int64_t tUs, const void* rec) {
  if (!accepting_ || s >= S_COUNT) return false;
  StreamState& S = st_[s];
  uint16_t dt = 0;
  if (S.buf && S.delta && S.count > 0) {
    int64_t d = tUs - S.lastUs;
    if (d < 0 || d > 65535) finishBlock(s);  // gap too long for a 16-bit delta: start a new block
    else dt = (uint16_t)d;
  }
  if (!S.buf) {
    startBlock(s, tUs);
    if (!S.buf) { drops_++; return false; }
    dt = 0;
  }
  uint8_t* dst = S.buf + sizeof(BlockHeader) + (size_t)S.count * S.recSize;
  memcpy(dst, rec, S.recSize);
  if (S.delta) memcpy(dst, &dt, 2);  // first field of ImuRec/MagRec is dtUs
  S.lastUs = tUs;
  if (++S.count >= S.cap) finishBlock(s);
  return true;
}

void Logger::writerTask(void* arg) { ((Logger*)arg)->writerLoop(); }

// Writer task: append full blocks to their files and return the buffers to the pool; stops at the flash budget.
void Logger::writerLoop() {
  uint32_t n = 0;
  for (;;) {
    Item it;
    if (xQueueReceive(fullQ_, &it, portMAX_DELAY) != pdTRUE) continue;
    if (files_[it.stream]) {
      size_t w = files_[it.stream].write(it.buf, BLOCK_SIZE);
      if (w != BLOCK_SIZE) { full_ = true; accepting_ = false; }
      if ((++n & 7) == 0) files_[it.stream].flush();  // commit regularly so a power cut loses little
    }
    xQueueSend(freeQ_, &it.buf, 0);
    portENTER_CRITICAL(&logMux);
    pendingWrites_--;
    portEXIT_CRITICAL(&logMux);
  }
}

// Create /s/<sid>/, write meta.json and open one file per stream.
bool Logger::openSession(const String& sid, const String& meta) {
  if (open_) closeSession("");
  String dir = "/s/" + sid;
  if (!LittleFS.exists(dir) && !LittleFS.mkdir(dir)) { Serial.println("[log] mkdir failed"); return false; }
  for (uint8_t s = 0; s < S_COUNT; s++) {
    files_[s] = LittleFS.open(dir + "/" + streamFile(s), FILE_WRITE);
    st_[s].buf = nullptr; st_[s].count = 0; st_[s].seq = 0; st_[s].lastUs = 0;
  }
  File m = LittleFS.open(dir + "/meta.json", FILE_WRITE);
  if (m) { m.print(meta); m.close(); }
  uint64_t freeB = LittleFS.totalBytes() - LittleFS.usedBytes();
  budget_ = freeB > FLASH_RESERVE ? freeB - FLASH_RESERVE : 0;
  bytesWritten_ = 0; drops_ = 0; full_ = false;
  sid_ = sid; open_ = true; accepting_ = true;
  Serial.printf("[log] session %s open, budget %u KB\n", sid.c_str(), (unsigned)(budget_ / 1024));
  return true;
}

// Flush partial blocks, wait for the writer, close the files and rewrite meta.json with final counts.
void Logger::closeSession(const String& finalMeta) {
  if (!open_) return;
  accepting_ = false;
  vTaskDelay(pdMS_TO_TICKS(30));  // let producers finish their current push
  for (uint8_t s = 0; s < S_COUNT; s++) finishBlock(s);
  uint32_t t0 = millis();
  while (pendingWrites_ > 0 && millis() - t0 < 8000) vTaskDelay(pdMS_TO_TICKS(10));
  for (uint8_t s = 0; s < S_COUNT; s++) if (files_[s]) files_[s].close();
  if (finalMeta.length()) {
    File m = LittleFS.open("/s/" + sid_ + "/meta.json", FILE_WRITE);
    if (m) { m.print(finalMeta); m.close(); }
  }
  open_ = false;
  Serial.printf("[log] session %s closed, %u KB, drops %u\n", sid_.c_str(), (unsigned)(bytesWritten_ / 1024), (unsigned)drops_);
}

// Free space on the log partition (kB).
uint32_t Logger::freeKb() {
  if (open_) return (uint32_t)((budget_ + FLASH_RESERVE - bytesWritten_) / 1024);
  static uint32_t cached = 0, at = 0;
  if (cached == 0 || millis() - at > 10000) { cached = (LittleFS.totalBytes() - LittleFS.usedBytes()) / 1024; at = millis(); }
  return cached;
}

uint32_t Logger::totalKb() { return LittleFS.totalBytes() / 1024; }

// Session folders stored on flash, never including the one currently being written.
void Logger::listSessions(std::vector<String>& out) {
  out.clear();
  File root = LittleFS.open("/s");
  if (!root || !root.isDirectory()) return;
  for (File f = root.openNextFile(); f; f = root.openNextFile()) {
    if (f.isDirectory()) {
      String n = f.name();
      int slash = n.lastIndexOf('/');
      if (slash >= 0) n = n.substring(slash + 1);
      if (!(open_ && n == sid_)) out.push_back(n);  // never list the session being written
    }
  }
}

// Files and sizes of one stored session.
void Logger::listFiles(const String& sid, std::vector<String>& names, std::vector<size_t>& sizes) {
  names.clear(); sizes.clear();
  File d = LittleFS.open("/s/" + sid);
  if (!d || !d.isDirectory()) return;
  for (File f = d.openNextFile(); f; f = d.openNextFile()) {
    if (f.isDirectory()) continue;
    String n = f.name();
    int slash = n.lastIndexOf('/');
    if (slash >= 0) n = n.substring(slash + 1);
    names.push_back(n); sizes.push_back(f.size());
  }
}

// Delete a session folder (only after a confirmed upload or a verified USB download).
bool Logger::removeSession(const String& sid) {
  std::vector<String> names; std::vector<size_t> sizes;
  listFiles(sid, names, sizes);
  for (auto& n : names) LittleFS.remove("/s/" + sid + "/" + n);
  return LittleFS.rmdir("/s/" + sid);
}

// Number of sessions waiting to be uploaded (excluding the one currently open).
int Logger::pendingSessions() {
  std::vector<String> v; listSessions(v);
  return (int)v.size();
}

}  // namespace sm
