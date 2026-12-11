#include "SMLink.h"
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <esp_idf_version.h>
#include "SMUtil.h"

namespace sm {

Link radio;
static QueueHandle_t rxQ = nullptr;

// Wi-Fi task context: timestamp the packet immediately (beacon receive times are the sync measurements) and queue
// it for loop(); never do work here.
static void handleRx(const uint8_t* mac, const uint8_t* data, int len, int rssi) {
  int64_t t = nowUs();
  if (!rxQ || len <= 0 || len > 250) return;
  RxPacket p;
  memcpy(p.mac, mac, 6); p.rssi = (int8_t)rssi; p.rxUs = t; p.len = (uint8_t)len;
  memcpy(p.data, data, len);
  xQueueSend(rxQ, &p, 0);
}

#if ESP_IDF_VERSION_MAJOR >= 5
// ESP-NOW receive callback (IDF 5 signature, includes RSSI).
static void onRecv(const esp_now_recv_info_t* info, const uint8_t* data, int len) {
  handleRx(info->src_addr, data, len, info->rx_ctrl ? info->rx_ctrl->rssi : 0);
}
#else
static void onRecv(const uint8_t* mac, const uint8_t* data, int len) { handleRx(mac, data, len, 0); }
#endif

// Start ESP-NOW, set the primary key (PMK) and add the other two nodes as encrypted peers with the link key (LMK).
// Packets from any other MAC address are ignored.
bool Link::begin(const NodeConfig& cfg) {
  cfg_ = &cfg;
  if (!rxQ) rxQ = xQueueCreate(24, sizeof(RxPacket));
  esp_wifi_set_ps(WIFI_PS_NONE);  // radio always on: reliable ESP-NOW reception, lower latency
  if (esp_now_init() != ESP_OK) { Serial.println("[link] esp_now_init failed"); return false; }
  esp_now_register_recv_cb(onRecv);
  esp_now_set_pmk((const uint8_t*)cfg.pmk);
  const uint8_t* macs[ROLE_COUNT] = {cfg.hubMac, cfg.shinLMac, cfg.shinRMac};
  for (uint8_t r = 0; r < ROLE_COUNT; r++) {
    if (r == cfg.role) continue;
    if (cfg.role != ROLE_HUB && r != ROLE_HUB) continue;  // shins only talk to the hub
    esp_now_peer_info_t p = {};
    memcpy(p.peer_addr, macs[r], 6);
    p.channel = 0;                 // follow the current Wi-Fi channel
    p.ifidx = WIFI_IF_STA;
    p.encrypt = true;
    memcpy(p.lmk, cfg.lmk, 16);
    if (esp_now_add_peer(&p) != ESP_OK) Serial.printf("[link] add peer %s failed\n", roleName(r));
  }
  uint8_t mac[6]; esp_wifi_get_mac(WIFI_IF_STA, mac);
  Serial.printf("[link] ESP-NOW up as %s, MAC %s, channel %u\n", roleName(cfg.role), macToString(mac).c_str(), channel());
  return true;
}

// Unicast a message to one node (by role).
bool Link::send(uint8_t role, const void* data, size_t len) {
  const uint8_t* m = macOf(role);
  if (!m) return false;
  return esp_now_send(m, (const uint8_t*)data, len) == ESP_OK;
}

// Next received packet from the queue, waiting up to waitMs.
bool Link::receive(RxPacket& p, uint32_t waitMs) {
  if (!rxQ) return false;
  if (xQueueReceive(rxQ, &p, pdMS_TO_TICKS(waitMs)) != pdTRUE) return false;
  int r = roleOfMac(p.mac);
  if (r >= 0) { rxCount[r]++; lastRssi[r] = p.rssi; }
  return true;
}

// Role of a known MAC address, or -1 for a stranger.
int Link::roleOfMac(const uint8_t* mac) const {
  if (!cfg_) return -1;
  if (!memcmp(mac, cfg_->hubMac, 6)) return ROLE_HUB;
  if (!memcmp(mac, cfg_->shinLMac, 6)) return ROLE_SHIN_L;
  if (!memcmp(mac, cfg_->shinRMac, 6)) return ROLE_SHIN_R;
  return -1;
}

// MAC address of a role from the config.
const uint8_t* Link::macOf(uint8_t role) const {
  if (!cfg_) return nullptr;
  return role == ROLE_HUB ? cfg_->hubMac : role == ROLE_SHIN_L ? cfg_->shinLMac : role == ROLE_SHIN_R ? cfg_->shinRMac : nullptr;
}

// Current Wi-Fi/ESP-NOW channel.
uint8_t Link::channel() const {
  uint8_t ch = 0; wifi_second_chan_t sc;
  esp_wifi_get_channel(&ch, &sc);
  return ch;
}

bool Link::setChannel(uint8_t ch) { return esp_wifi_set_channel(ch, WIFI_SECOND_CHAN_NONE) == ESP_OK; }

// Fill the common header: magic, protocol version, message type and sender role.
void Link::fillHeader(MsgHeader& h, uint8_t type) const {
  h.magic = MSG_MAGIC; h.ver = PROTO_VER; h.type = type; h.role = cfg_ ? cfg_->role : 0xFF;
}

}  // namespace sm
