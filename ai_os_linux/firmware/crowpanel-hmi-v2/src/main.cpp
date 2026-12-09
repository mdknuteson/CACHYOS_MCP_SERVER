/*
 * AI_OS CrowPanel 7.0" ESP32-S3 — Thin-Client HMI Firmware v2
 *
 * Strictly a stateless display + GT911 capacitive touch interface over TCP :5001.
 * All UI rendering, AI orchestration, and state live on the Linux AI_OS host.
 *
 * Hardware (verified via Ghidra against stock CrowPanel 7.0" v2/v3 firmware):
 *   - ESP32-S3 (QFN56, 4 MB Flash, 8 MB OPI PSRAM)
 *   - 800x480 16-bit parallel RGB565 panel via LovyanGFX Bus_RGB (15 MHz PCLK)
 *   - Backlight PWM: GPIO 2 (LEDC 5 kHz, 8-bit)
 *   - Touch: Goodix GT911 (0x5D / 0x14) on I2C SDA=19, SCL=20
 *   - Touch Reset / Expander: GPIO 38 + PCA9557 at I2C 0x18
 *
 * Wire Protocol (v2, backwards-compatible with v1):
 *   Host -> Panel:
 *     0x01 + u16(rgb565)                                           fillScreen
 *     0x02 + u16(x, y, rgb565)                                     drawPixel
 *     0x03 + u16(x0, y0, x1, y1, rgb565)                           drawLine
 *     0x04 + u16(x, y, w, h, rgb565)                               fillRect
 *     0x05 + u16(x, y) + u8(scale) + u16(rgb565) + u8(len) + text  drawString
 *     0x06 + u16(x, y, r0, r1, a0, a1, rgb565)                     fillArc
 *     0x10 + u16(x, y) + u32(len) + jpeg[len]                      drawJpg (PSRAM)
 *     0x11 + u8(brightness 0..255)                                 setBacklight PWM
 *     0x12 + u16(x, y, w, h) + rgb565_le[w*h*2]                    pushImage raw tile
 *     0x13                                                         ping -> sends 0x83
 *   Panel -> Host (fixed 5-byte frames):
 *     0x80 + u16(x) + u16(y)                                       touch down
 *     0x81 + u16(0) + u16(0)                                       touch release
 *     0x82 + u8(ver=2) + u8(caps) + u16(psram_kb_div16)            HELLO v2
 *     0x83 + u8(brightness) + u8(rssi_abs) + u16(0)                PONG / telemetry
 */

#include <Arduino.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <ArduinoOTA.h>
#include <Wire.h>
#define LGFX_USE_V1
#include <LovyanGFX.hpp>
#include <lgfx/v1/platforms/esp32s3/Panel_RGB.hpp>
#include <lgfx/v1/platforms/esp32s3/Bus_RGB.hpp>

#include "wifi_secrets.h"

// ==================== HARDWARE CONSTANTS ====================

static constexpr uint16_t SCREEN_W = 800;
static constexpr uint16_t SCREEN_H = 480;

static constexpr int PIN_BL = 2;
static constexpr int PIN_TOUCH_RST = 38;
static constexpr int PIN_I2C_SDA = 19;
static constexpr int PIN_I2C_SCL = 20;
static constexpr uint8_t EXPANDER_ADDR = 0x18;

static constexpr uint8_t BL_LEDC_CH = 0;
static constexpr uint32_t BL_LEDC_FREQ = 5000;
static constexpr uint8_t BL_LEDC_BITS = 8;

static constexpr uint16_t HMI_PORT = 5001;
static constexpr const char *HMI_MDNS_HOST = "cachyos";
static constexpr const char *HMI_FALLBACK_IP = "192.168.8.222";
static constexpr const char *HMI_TAILSCALE_IP = "100.113.23.70";

// Caps bitmask in HELLO (0x82):
//   bit 0: JPEG blit (0x10)
//   bit 1: RGB565 raw blit (0x12)
//   bit 2: PWM backlight (0x11)
//   bit 3: mDNS discovery
static constexpr uint8_t HMI_CAPS = 0x0F;

static constexpr size_t RX_BUF_MAX = 384 * 1024;  // 384 KB PSRAM scratch buffer
static constexpr uint32_t IDLE_DIM_MS = 5UL * 60UL * 1000UL;
static constexpr uint8_t DIM_LEVEL = 24;

// ==================== LOVYANGFX CROWPANEL 7.0" ====================

class LGFX : public lgfx::LGFX_Device {
  lgfx::Bus_RGB _bus;
  lgfx::Panel_RGB _panel;

 public:
  LGFX() {
    {
      auto cfg = _panel.config();
      cfg.memory_width = SCREEN_W;
      cfg.memory_height = SCREEN_H;
      cfg.panel_width = SCREEN_W;
      cfg.panel_height = SCREEN_H;
      cfg.offset_x = 0;
      cfg.offset_y = 0;
      _panel.config(cfg);
    }
    {
      auto cfg = _panel.config_detail();
      cfg.use_psram = 1;
      _panel.config_detail(cfg);
    }
    {
      auto cfg = _bus.config();
      cfg.panel = &_panel;

      // Exact 16-bit RGB565 pinout verified from Ghidra (FUN_420084f8)
      cfg.pin_d0 = 15;   // B0
      cfg.pin_d1 = 7;    // B1
      cfg.pin_d2 = 6;    // B2
      cfg.pin_d3 = 5;    // B3
      cfg.pin_d4 = 4;    // B4

      cfg.pin_d5 = 9;    // G0
      cfg.pin_d6 = 46;   // G1
      cfg.pin_d7 = 3;    // G2
      cfg.pin_d8 = 8;    // G3
      cfg.pin_d9 = 16;   // G4
      cfg.pin_d10 = 1;   // G5

      cfg.pin_d11 = 14;  // R0
      cfg.pin_d12 = 21;  // R1
      cfg.pin_d13 = 47;  // R2
      cfg.pin_d14 = 48;  // R3
      cfg.pin_d15 = 45;  // R4

      cfg.pin_henable = 41;
      cfg.pin_vsync = 40;
      cfg.pin_hsync = 39;
      cfg.pin_pclk = 0;

      cfg.freq_write = 15000000;

      cfg.hsync_polarity = 0;
      cfg.hsync_front_porch = 40;
      cfg.hsync_pulse_width = 48;
      cfg.hsync_back_porch = 40;

      cfg.vsync_polarity = 0;
      cfg.vsync_front_porch = 1;
      cfg.vsync_pulse_width = 31;
      cfg.vsync_back_porch = 13;

      cfg.pclk_active_neg = 1;
      cfg.de_idle_high = 0;
      cfg.pclk_idle_high = 0;

      _bus.config(cfg);
    }
    _panel.setBus(&_bus);
    setPanel(&_panel);
  }
};

static LGFX tft;
static WiFiClient client;

static uint8_t gt911_addr = 0;
static bool was_touching = false;
static uint8_t *psram_rx = nullptr;

static uint8_t target_brightness = 240;
static uint8_t current_brightness = 240;
static bool is_dimmed = false;
static uint32_t last_activity_ms = 0;
static uint32_t last_touch_poll_ms = 0;
static uint32_t last_reconnect_ms = 0;
static bool mdns_started = false;

// ==================== BACKLIGHT PWM ====================

static void setBacklight(uint8_t level, bool update_target = true) {
  if (update_target) {
    target_brightness = level;
    is_dimmed = false;
  }
  current_brightness = level;
  ledcWrite(BL_LEDC_CH, level);
}

static void noteActivity() {
  last_activity_ms = millis();
  if (is_dimmed) {
    setBacklight(target_brightness, false);
    is_dimmed = false;
  }
}

// ==================== GT911 TOUCH ====================

static bool gt911Read(uint16_t reg, uint8_t *buf, size_t len) {
  if (gt911_addr == 0) return false;
  Wire.beginTransmission(gt911_addr);
  Wire.write((uint8_t)(reg >> 8));
  Wire.write((uint8_t)(reg & 0xFF));
  if (Wire.endTransmission(false) != 0) return false;
  size_t got = Wire.requestFrom((int)gt911_addr, (int)len);
  if (got != len) return false;
  for (size_t i = 0; i < len; ++i) {
    buf[i] = Wire.read();
  }
  return true;
}

static void gt911Write(uint16_t reg, uint8_t val) {
  if (gt911_addr == 0) return;
  Wire.beginTransmission(gt911_addr);
  Wire.write((uint8_t)(reg >> 8));
  Wire.write((uint8_t)(reg & 0xFF));
  Wire.write(val);
  Wire.endTransmission();
}

static void initTouch() {
  pinMode(PIN_TOUCH_RST, OUTPUT);
  digitalWrite(PIN_TOUCH_RST, LOW);
  delay(100);

  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL, 400000);
  delay(100);

  // CrowPanel 7.0" PCA9557/STC8G I2C expander reset sequence (from FUN_42007ac8)
  Wire.beginTransmission(EXPANDER_ADDR);
  if (Wire.endTransmission() == 0) {
    Wire.beginTransmission(EXPANDER_ADDR);
    Wire.write(0x03);
    Wire.write(0x00);
    Wire.endTransmission();

    Wire.beginTransmission(EXPANDER_ADDR);
    Wire.write(0x01);
    Wire.write(0x00);
    Wire.endTransmission();
    delay(25);

    Wire.beginTransmission(EXPANDER_ADDR);
    Wire.write(0x01);
    Wire.write(0x01);
    Wire.endTransmission();
    delay(100);

    Wire.beginTransmission(EXPANDER_ADDR);
    Wire.write(0x03);
    Wire.write(0x02);
    Wire.endTransmission();
    delay(20);
  }

  for (uint8_t addr : {(uint8_t)0x5D, (uint8_t)0x14}) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) {
      gt911_addr = addr;
      break;
    }
  }
  Serial.printf("[HMI v2] GT911 addr: 0x%02X\n", gt911_addr);
}

static void pollTouch() {
  if (gt911_addr == 0) return;
  uint8_t status = 0;
  if (!gt911Read(0x814E, &status, 1)) return;
  if ((status & 0x80) == 0) return;

  uint8_t count = status & 0x0F;
  if (count == 0) {
    if (was_touching && client.connected()) {
      uint8_t pkt[5] = {0x81, 0, 0, 0, 0};
      client.write(pkt, 5);
    }
    was_touching = false;
  } else {
    uint8_t data[6] = {0};
    if (gt911Read(0x8150, data, 6)) {
      uint16_t x = (uint16_t)data[0] | ((uint16_t)data[1] << 8);
      uint16_t y = (uint16_t)data[2] | ((uint16_t)data[3] << 8);
      noteActivity();
      if (client.connected()) {
        uint8_t pkt[5] = {
            0x80,
            (uint8_t)(x >> 8),
            (uint8_t)(x & 0xFF),
            (uint8_t)(y >> 8),
            (uint8_t)(y & 0xFF),
        };
        client.write(pkt, 5);
      }
      was_touching = true;
    }
  }
  gt911Write(0x814E, 0x00);
}

// ==================== EXACT SOCKET READ ====================

static bool readExact(uint8_t *dst, size_t len, uint32_t timeout_ms = 3000) {
  size_t got = 0;
  uint32_t t0 = millis();
  while (got < len) {
    int avail = client.available();
    if (avail > 0) {
      int n = client.read(dst + got, min((size_t)avail, len - got));
      if (n > 0) {
        got += (size_t)n;
        t0 = millis();
        continue;
      }
    }
    if (!client.connected()) return false;
    if (millis() - t0 > timeout_ms) return false;
    delay(1);
  }
  return true;
}

static inline uint16_t be16(const uint8_t *p) {
  return ((uint16_t)p[0] << 8) | p[1];
}

static inline uint32_t be32(const uint8_t *p) {
  return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

// ==================== COMMAND DISPATCH ====================

static bool processOneCommand() {
  if (!client.connected() || client.available() <= 0) return false;
  int op_i = client.read();
  if (op_i < 0) return false;
  uint8_t op = (uint8_t)op_i;
  uint8_t hdr[16];

  switch (op) {
    case 0x01: {  // fillScreen(rgb565)
      if (!readExact(hdr, 2)) return false;
      tft.fillScreen(be16(hdr));
      return true;
    }
    case 0x02: {  // drawPixel(x, y, rgb565)
      if (!readExact(hdr, 6)) return false;
      tft.drawPixel(be16(hdr), be16(hdr + 2), be16(hdr + 4));
      return true;
    }
    case 0x03: {  // drawLine(x0, y0, x1, y1, rgb565)
      if (!readExact(hdr, 10)) return false;
      tft.drawLine(be16(hdr), be16(hdr + 2), be16(hdr + 4), be16(hdr + 6), be16(hdr + 8));
      return true;
    }
    case 0x04: {  // fillRect(x, y, w, h, rgb565)
      if (!readExact(hdr, 10)) return false;
      tft.fillRect(be16(hdr), be16(hdr + 2), be16(hdr + 4), be16(hdr + 6), be16(hdr + 8));
      return true;
    }
    case 0x05: {  // drawString(x, y, scale, rgb565, len, text)
      if (!readExact(hdr, 8)) return false;
      uint16_t x = be16(hdr);
      uint16_t y = be16(hdr + 2);
      uint8_t scale = hdr[4] ? hdr[4] : 1;
      uint16_t color = be16(hdr + 5);
      uint8_t slen = hdr[7];
      char sbuf[256];
      if (!readExact((uint8_t *)sbuf, slen)) return false;
      sbuf[slen] = '\0';
      tft.setTextColor(color);
      tft.setTextSize((float)scale);
      tft.drawString(sbuf, x, y);
      return true;
    }
    case 0x06: {  // fillArc(x, y, r0, r1, a0, a1, rgb565)
      if (!readExact(hdr, 14)) return false;
      tft.fillArc(
          be16(hdr),
          be16(hdr + 2),
          be16(hdr + 4),
          be16(hdr + 6),
          (float)be16(hdr + 8),
          (float)be16(hdr + 10),
          be16(hdr + 12));
      return true;
    }
    case 0x10: {  // JPEG blit: x(2), y(2), len(4), jpg[len]
      if (!readExact(hdr, 8)) return false;
      uint16_t x = be16(hdr);
      uint16_t y = be16(hdr + 2);
      uint32_t jlen = be32(hdr + 4);
      if (jlen == 0 || jlen > RX_BUF_MAX || psram_rx == nullptr) {
        client.stop();
        return false;
      }
      if (!readExact(psram_rx, jlen, 5000)) return false;
      tft.drawJpg(psram_rx, jlen, x, y);
      return true;
    }
    case 0x11: {  // PWM backlight: level(1)
      if (!readExact(hdr, 1)) return false;
      setBacklight(hdr[0], true);
      return true;
    }
    case 0x12: {  // Raw RGB565 tile: x(2), y(2), w(2), h(2), pixels[w*h*2] (LE)
      if (!readExact(hdr, 8)) return false;
      uint16_t x = be16(hdr);
      uint16_t y = be16(hdr + 2);
      uint16_t w = be16(hdr + 4);
      uint16_t h = be16(hdr + 6);
      size_t nbytes = (size_t)w * (size_t)h * 2;
      if (nbytes == 0 || nbytes > RX_BUF_MAX || psram_rx == nullptr) {
        client.stop();
        return false;
      }
      if (!readExact(psram_rx, nbytes, 5000)) return false;
      tft.pushImage(x, y, w, h, (const lgfx::rgb565_t *)psram_rx);
      return true;
    }
    case 0x13: {  // PING -> PONG (0x83, brightness, |RSSI|, 0, 0)
      int rssi = WiFi.RSSI();
      uint8_t rssi_abs = (rssi < 0) ? (uint8_t)min(255, -rssi) : 0;
      uint8_t pkt[5] = {0x83, current_brightness, rssi_abs, 0, 0};
      client.write(pkt, 5);
      return true;
    }
    default:
      Serial.printf("[HMI v2] Unknown opcode 0x%02X; reconnecting\n", op);
      client.stop();
      return false;
  }
}

// ==================== CONNECTION ====================

static void sendHelloV2() {
  uint16_t psram_blocks = (uint16_t)min((size_t)65535, ESP.getPsramSize() / 16384);
  uint8_t pkt[5] = {
      0x82,
      2,  // protocol version 2
      HMI_CAPS,
      (uint8_t)(psram_blocks >> 8),
      (uint8_t)(psram_blocks & 0xFF),
  };
  client.write(pkt, 5);
}

static void showStatusScreen(const char *title, const char *line1, const char *line2 = "") {
  tft.fillScreen(0x0842);  // #080c14 dark navy
  tft.setTextColor(0x3DF9);  // #38bdf8 cyan
  tft.setTextSize(3);
  tft.drawString(title, 32, 48);
  tft.setTextColor(0xEF7F);  // light text
  tft.setTextSize(2);
  tft.drawString(line1, 32, 118);
  if (line2 && line2[0]) {
    tft.setTextColor(0x9D58);
    tft.drawString(line2, 32, 158);
  }
}

static bool tryConnect(const IPAddress &ip) {
  if (ip == IPAddress(0, 0, 0, 0)) return false;
  Serial.printf("[HMI v2] Connecting to %s:%u...\n", ip.toString().c_str(), HMI_PORT);
  if (!client.connect(ip, HMI_PORT, 2000)) {
    return false;
  }
  client.setNoDelay(true);
  sendHelloV2();
  noteActivity();
  Serial.printf("[HMI v2] Connected to AI_OS HMI Bridge (%s).\n", ip.toString().c_str());
  return true;
}

static bool connectHost() {
  if (mdns_started) {
    IPAddress mdns_ip = MDNS.queryHost(HMI_MDNS_HOST, 600);
    if (tryConnect(mdns_ip)) return true;
  }
  IPAddress lan_ip;
  if (lan_ip.fromString(HMI_FALLBACK_IP) && tryConnect(lan_ip)) return true;

  IPAddress ts_ip;
  if (ts_ip.fromString(HMI_TAILSCALE_IP) && tryConnect(ts_ip)) return true;

  return false;
}

// ==================== SETUP & LOOP ====================

void setup() {
  Serial.begin(115200);
  delay(80);
  Serial.println("\n[HMI v2] AI_OS CrowPanel 7.0 Thin-Client Booting...");

  ledcSetup(BL_LEDC_CH, BL_LEDC_FREQ, BL_LEDC_BITS);
  ledcAttachPin(PIN_BL, BL_LEDC_CH);
  setBacklight(240, true);

  initTouch();

  psram_rx = (uint8_t *)ps_malloc(RX_BUF_MAX);
  Serial.printf("[HMI v2] PSRAM total=%u free=%u rx_buf=%p\n",
                ESP.getPsramSize(), ESP.getFreePsram(), psram_rx);

  tft.init();
  tft.setRotation(0);
  showStatusScreen("AI_OS COCKPIT HMI v2", "Connecting to Wi-Fi...", "CrowPanel 7.0 RGB + GT911 Thin Client");

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  int tries = 0;
  while (WiFi.status() != WL_CONNECTED) {
    delay(400);
    tries++;
    Serial.printf("[HMI v2] Wi-Fi attempt %d (status=%d)\n", tries, (int)WiFi.status());
    if (tries >= 35) {
      WiFi.disconnect(true);
      delay(400);
      WiFi.begin(WIFI_SSID, WIFI_PASS);
      tries = 0;
    }
  }

  String ip_line = "Panel IP: " + WiFi.localIP().toString();
  String tgt_line = String("Target: ") + HMI_MDNS_HOST + ".local (" + HMI_FALLBACK_IP + "):5001";
  Serial.println("[HMI v2] " + ip_line);
  showStatusScreen("AI_OS COCKPIT HMI v2", ip_line.c_str(), tgt_line.c_str());

  mdns_started = MDNS.begin("aios-crowpanel");
  ArduinoOTA.setHostname("aios-crowpanel");
  ArduinoOTA.setPort(3232);
  ArduinoOTA.onStart([]() {
    client.stop();
    showStatusScreen("AI_OS OTA UPDATE", "Receiving wireless firmware...", "Do not unplug power");
  });
  ArduinoOTA.begin();
  Serial.println("[HMI v2] ArduinoOTA listening on port 3232");

  last_activity_ms = millis();
  connectHost();
}

void loop() {
  uint32_t now = millis();
  ArduinoOTA.handle();

  if (WiFi.status() != WL_CONNECTED) {
    delay(500);
    return;
  }

  if (!client.connected()) {
    if (now - last_reconnect_ms >= 2000) {
      last_reconnect_ms = now;
      connectHost();
    }
    delay(10);
    return;
  }

  // Drain command burst with zero artificial delay
  int processed = 0;
  while (client.connected() && client.available() > 0 && processed < 32) {
    if (!processOneCommand()) break;
    processed++;
  }

  // Poll GT911 every 15 ms
  if (now - last_touch_poll_ms >= 15) {
    last_touch_poll_ms = now;
    pollTouch();
  }

  // Auto-dim backlight after 5 min idle (wake instantly on touch)
  if (!is_dimmed && target_brightness > DIM_LEVEL && (now - last_activity_ms >= IDLE_DIM_MS)) {
    is_dimmed = true;
    setBacklight(DIM_LEVEL, false);
  }

  if (processed == 0) {
    delay(1);
  }
}
