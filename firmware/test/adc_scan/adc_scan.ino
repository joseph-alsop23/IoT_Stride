// ADC pin finder: prints the voltage (mV) on every ADC1-capable GPIO 1-10 once a second.
// XIAO ESP32-S3: D0=GPIO1 D1=2 D2=3 D3=4 D4=5(SDA) D5=6(SCL) D8=7 D9=8 D10=9.
// Battery divider middle shows ~half the battery voltage; an FSR pin jumps when you press it.
// Board: XIAO_ESP32S3, OPI PSRAM, USB CDC On Boot Enabled.
void setup() {
  Serial.begin(115200);
  delay(1500);
  analogReadResolution(12);
}
void loop() {
  for (int p = 1; p <= 10; p++) {
    uint32_t s = 0;
    for (int i = 0; i < 8; i++) s += analogReadMilliVolts(p);
    Serial.printf("GPIO%d=%4lu  ", p, (unsigned long)(s / 8));
  }
  Serial.println();
  delay(1000);
}
