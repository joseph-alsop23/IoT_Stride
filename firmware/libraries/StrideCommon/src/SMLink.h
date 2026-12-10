#pragma once
// ESP-NOW link: encrypted unicast between the three known nodes.
#include <Arduino.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include "SMConfig.h"
#include "SMTypes.h"

namespace sm {

struct RxPacket {
  uint8_t mac[6];
  int8_t rssi;
  int64_t rxUs;      // esp_timer time captured in the receive callback
  uint8_t len;
  uint8_t data[250];
};

class Link {
 public:
  bool begin(const NodeConfig& cfg);           // Wi-Fi must already be in STA mode
  bool send(uint8_t role, const void* data, size_t len);
  bool receive(RxPacket& p, uint32_t waitMs);  // next packet from the queue
  int roleOfMac(const uint8_t* mac) const;
  const uint8_t* macOf(uint8_t role) const;
  uint8_t channel() const;
  bool setChannel(uint8_t ch);                 // shins only, when not connected to Wi-Fi
  void fillHeader(MsgHeader& h, uint8_t type) const;
  uint32_t rxCount[ROLE_COUNT] = {0, 0, 0};
  int8_t lastRssi[ROLE_COUNT] = {0, 0, 0};
 private:
  const NodeConfig* cfg_ = nullptr;
};

extern Link radio;

}  // namespace sm
