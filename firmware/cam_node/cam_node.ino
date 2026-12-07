// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
//
// cam_node — "Did I Forget It?" camera node (ESP32-S3-CAM, OV3660)
//
// M4: on-device change detection + MQTT.
//   * Capture VGA JPEG ~6-7 fps. Decode each to an 80x60 grayscale thumbnail (JPEG 1/8 scale decode),
//     3x3 box blur. Change = fraction of (unmasked) pixels with |diff| > PIXEL_DELTA, measured two ways:
//       vs the PREVIOUS thumbnail   -> "is something moving right now?"
//       vs the REFERENCE thumbnail  -> "is the scene different from the last settled frame?"
//     The reference catches slow, smooth changes (a hand sliding an item out) that never differ much
//     between two neighbouring frames. Found live: a lighter removed slowly produced no frame at all.
//   * State machine IDLE -> MOTION -> SETTLING -> IDLE:
//       IDLE->MOTION     : big change vs previous OR vs reference -> send one "start" frame
//       during MOTION    : send "during" frames at most 2 fps (server sees people)
//       quiet SETTLE_MS  : send one "settled" frame -> IDLE, it becomes the new reference
//       IDLE, no change  : send a "settled" frame every PERIODIC_MS anyway (safety net: the server always
//                          has a picture <= 5 s old, and its own diff vs the clean baseline catches misses)
//   * Only these frames go over HTTP. X-Captured vs X-Sent counters = bandwidth saved.
//   * MQTT: status every 10 s on home/cam/{id}/status (retained, LWT = offline),
//           commands on home/cam/{id}/cmd: {"snap":true} {"recalibrate":true} {"threshold":0.07}
//           {"pixel_delta":25} {"settle_ms":2000} {"periodic_ms":5000} (0 = off)
//           {"mask":[[x,y,w,h],...]} (normalized 0-1) {"reboot":true}
//     Tunables + mask persist in NVS (Preferences), so live tuning survives reboots.
//
// Wi-Fi: home Wi-Fi (optional WIFI2 in config.h) first when in range, else the phone hotspot; the laptop is
//   found by mDNS name on either network, so nothing needs reflashing when its IP changes.
//
// Protocol (CLAUDE.md §5): POST http://<server>:<port>/api/frame, raw JPEG body,
//   headers X-Cam-Id, X-Kind, X-Seq, X-Captured, X-Sent (X-Preset only for patrol).
//
// Arduino board settings: "ESP32S3 Dev Module", PSRAM: "OPI PSRAM", Flash Size: 16MB,
//   USB CDC On Boot: Enabled, Partition: "16M Flash (3MB APP/9.9MB FATFS)".
// Libraries: PubSubClient (Nick O'Leary), ArduinoJson 7 (Benoit Blanchon). ESP32 core 3.3.x.

#include "esp_camera.h"
#include "img_converters.h"
#include <WiFi.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include "config.h"
#include "camera_pins.h"

// ---- defaults (override any of these in config.h) ----
#ifndef MQTT_PORT
#define MQTT_PORT 1883
#endif
#ifndef PIXEL_DELTA
#define PIXEL_DELTA 25            // per-pixel |diff| (0-255) that counts as "changed"
#endif
#ifndef CHANGE_FRAC
#define CHANGE_FRAC 0.07f         // fraction of changed pixels that counts as motion
#endif
#ifndef SETTLE_MS
#define SETTLE_MS 2000            // quiet this long -> "settled"
#endif
#ifndef DURING_MIN_MS
#define DURING_MIN_MS 500         // at most 2 "during" frames per second
#endif
#ifndef PERIODIC_MS
#define PERIODIC_MS 5000          // IDLE: send a "settled" frame this often even with no change (0 = off)
#endif
#ifndef MIN_SEND_GAP_MS
#define MIN_SEND_GAP_MS 500       // global rate limit for start/during frames
#endif
#ifndef CAPTURE_PERIOD_MS
#define CAPTURE_PERIOD_MS 150     // ~6-7 fps capture + compare
#endif
#ifndef STATUS_PERIOD_MS
#define STATUS_PERIOD_MS 10000
#endif

#define LOGF(fmt, ...) Serial.printf("[%8lu] " fmt "\n", millis(), ##__VA_ARGS__)

// ---- thumbnail for change detection: VGA (640x480) decoded at 1/8 = 80x60 ----
static const int SW = 80, SH = 60, SN = SW * SH;
static uint8_t rgbBuf[SN * 2];
static uint8_t grayRaw[SN], grayCur[SN], grayPrev[SN];
static uint8_t grayRef[SN];        // the scene at the last settled frame (reference for slow changes)
static uint8_t maskBits[SN];       // 1 = ignore this pixel
static bool havePrev = false;
static int byteOrder = -1;         // RGB565 byte order from decoder: -1 unknown, 0 = high byte first, 1 = low first

// ---- runtime tunables (persisted in NVS) ----
Preferences prefs;
int pixelDelta = PIXEL_DELTA;
float changeFrac = CHANGE_FRAC;
uint32_t settleMs = SETTLE_MS;
uint32_t periodicMs = PERIODIC_MS;

// ---- state machine ----
enum State { IDLE, MOTION, SETTLING };
const char *STATE_NAMES[] = {"IDLE", "MOTION", "SETTLING"};
State state = IDLE;
uint32_t lastChangeMs = 0, lastDuringMs = 0, lastSendMs = 0, lastPeriodicMs = 0;
float lastFrac = 0, lastFracRef = 0;

// ---- counters / network ----
IPAddress serverIp;
String serverUrl;
uint32_t seqNo = 0, capturedCount = 0, sentCount = 0;
uint8_t postFailStreak = 0;
WiFiClient netClient;
PubSubClient mqtt(netClient);
String topicCmd, topicStatus;
volatile bool snapRequested = false, recalRequested = false, rebootRequested = false;
bool bootFrameSent = false;

// ================================================================ camera
bool initCamera() {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM;  c.pin_d1 = Y3_GPIO_NUM;  c.pin_d2 = Y4_GPIO_NUM;  c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM;  c.pin_d5 = Y7_GPIO_NUM;  c.pin_d6 = Y8_GPIO_NUM;  c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM;
  c.pin_pclk = PCLK_GPIO_NUM;
  c.pin_vsync = VSYNC_GPIO_NUM;
  c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM;
  c.pin_sccb_scl = SIOC_GPIO_NUM;
  c.pin_pwdn = PWDN_GPIO_NUM;
  c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = 20000000;
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size = FRAMESIZE_VGA;          // must stay VGA: thumbnail math assumes 640x480 / 8 = 80x60
  c.jpeg_quality = 12;
  c.fb_count = 2;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.grab_mode = CAMERA_GRAB_LATEST;

  if (!psramFound()) {
    LOGF("!! PSRAM not found. Tools > PSRAM must be 'OPI PSRAM'.");
    return false;
  }
  esp_err_t err = esp_camera_init(&c);
  if (err != ESP_OK) {
    LOGF("!! Camera init failed: 0x%x", err);
    return false;
  }
  sensor_t *s = esp_camera_sensor_get();
  LOGF("Camera OK. Sensor PID=0x%x", s->id.PID);
  if (s->id.PID == OV3660_PID) {   // OV3660 ships flipped + oversaturated
    s->set_vflip(s, 1);
    s->set_brightness(s, 1);
    s->set_saturation(s, -2);
  }
  for (int i = 0; i < 5; i++) {    // let auto-exposure settle
    camera_fb_t *fb = esp_camera_fb_get();
    if (fb) esp_camera_fb_return(fb);
    delay(100);
  }
  return true;
}

// ================================================================ change detection
static inline uint8_t lum565(uint16_t c) {
  int r = (c >> 11) & 0x1f, g = (c >> 5) & 0x3f, b = c & 0x1f;
  return (uint8_t)((r * 8 * 77 + g * 4 * 150 + b * 8 * 29) >> 8);   // ITU-R 601 luma, 0-255
}
static inline uint16_t px565(int i, int order) {
  return order == 0 ? (uint16_t)((rgbBuf[2 * i] << 8) | rgbBuf[2 * i + 1])
                    : (uint16_t)((rgbBuf[2 * i + 1] << 8) | rgbBuf[2 * i]);
}

// JPEG -> 80x60 RGB565 (decoder does the 1/8 downscale for free) -> gray -> 3x3 box blur.
bool makeThumb(camera_fb_t *fb, uint8_t *out) {
  if (!jpg2rgb565_bounded(fb->buf, fb->len, rgbBuf, sizeof(rgbBuf), JPG_SCALE_8X)) return false;

  if (byteOrder < 0) {
    // Auto-detect RGB565 byte order once: the correct order gives a much smoother image
    // (wrong order scrambles the green bits -> huge neighbour-to-neighbour jumps).
    uint32_t rough[2] = {0, 0};
    for (int o = 0; o < 2; o++) {
      for (int i = 1; i < SN; i++)
        if (i % SW) rough[o] += abs((int)lum565(px565(i, o)) - (int)lum565(px565(i - 1, o)));
    }
    byteOrder = rough[0] <= rough[1] ? 0 : 1;
    LOGF("RGB565 byte order: %s (roughness %lu vs %lu)", byteOrder == 0 ? "hi-first" : "lo-first",
         rough[0], rough[1]);
  }

  for (int i = 0; i < SN; i++) grayRaw[i] = lum565(px565(i, byteOrder));
  for (int y = 0; y < SH; y++) {
    for (int x = 0; x < SW; x++) {
      int sum = 0, n = 0;
      for (int dy = -1; dy <= 1; dy++) {
        int yy = y + dy;
        if (yy < 0 || yy >= SH) continue;
        for (int dx = -1; dx <= 1; dx++) {
          int xx = x + dx;
          if (xx < 0 || xx >= SW) continue;
          sum += grayRaw[yy * SW + xx];
          n++;
        }
      }
      out[y * SW + x] = sum / n;
    }
  }
  return true;
}

// Fraction of unmasked thumbnail pixels that differ by more than pixelDelta between a and b.
float changedFraction(const uint8_t *a, const uint8_t *b) {
  int changed = 0, total = 0;
  for (int i = 0; i < SN; i++) {
    if (maskBits[i]) continue;
    total++;
    if (abs((int)a[i] - (int)b[i]) > pixelDelta) changed++;
  }
  return total ? (float)changed / total : 0.0f;
}

// mask JSON: [[x,y,w,h],...] normalized 0-1. Empty array clears.
void applyMask(JsonArrayConst rects) {
  memset(maskBits, 0, sizeof(maskBits));
  int n = 0;
  for (JsonArrayConst r : rects) {
    if (r.size() != 4) continue;
    int x0 = (int)(r[0].as<float>() * SW), y0 = (int)(r[1].as<float>() * SH);
    int x1 = (int)((r[0].as<float>() + r[2].as<float>()) * SW), y1 = (int)((r[1].as<float>() + r[3].as<float>()) * SH);
    for (int y = max(0, y0); y < min(SH, y1); y++)
      for (int x = max(0, x0); x < min(SW, x1); x++) maskBits[y * SW + x] = 1;
    n++;
  }
  int masked = 0;
  for (int i = 0; i < SN; i++) masked += maskBits[i];
  LOGF("Mask: %d rects, %d/%d pixels ignored", n, masked, SN);
}

void loadSettings() {
  prefs.begin("cam", false);
  pixelDelta = prefs.getInt("pd", PIXEL_DELTA);
  changeFrac = prefs.getFloat("cf", CHANGE_FRAC);
  settleMs = prefs.getUInt("st", SETTLE_MS);
  periodicMs = prefs.getUInt("pm", PERIODIC_MS);
  String m = prefs.getString("mask", "[]");
  JsonDocument doc;
  if (!deserializeJson(doc, m)) applyMask(doc.as<JsonArrayConst>());
  LOGF("Settings: pixel_delta=%d threshold=%.3f settle_ms=%lu periodic_ms=%lu", pixelDelta, changeFrac,
       settleMs, periodicMs);
}

// ================================================================ network
// Known Wi-Fi networks in PRIORITY order: the optional WIFI2 (home Wi-Fi) first when it's in range, the phone
// hotspot (WIFI_SSID) as the fallback. Priority, not signal strength: the camera must be on the same network as
// the laptop, and at home that's the home Wi-Fi. Without WIFI2 in config.h this behaves exactly as before.
#if defined(WIFI2_SSID) && !defined(WIFI2_SERVER_IP)
#define WIFI2_SERVER_IP SERVER_IP_FALLBACK
#endif
struct KnownNet {
  const char *ssid, *pass, *serverIp;   // serverIp = fallback if mDNS can't find the laptop on that network
};
const KnownNet NETS[] = {
#ifdef WIFI2_SSID
  {WIFI2_SSID, WIFI2_PASS, WIFI2_SERVER_IP},
#endif
  {WIFI_SSID, WIFI_PASS, SERVER_IP_FALLBACK},
};
const int N_NETS = sizeof(NETS) / sizeof(NETS[0]);
int netIdx = N_NETS - 1;   // the network we're on

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(("cam" + String(CAM_ID)).c_str());
  WiFi.setSleep(false);
  netIdx = N_NETS - 1;   // nothing known in range -> try the hotspot (as before)
  if (N_NETS > 1) {      // one scan (~2 s), then the first known network that is in range
    WiFi.disconnect();
    int n = WiFi.scanNetworks();
    bool found = false;
    for (int k = 0; k < N_NETS && !found; k++) {
      for (int i = 0; i < n; i++) {
        if (WiFi.SSID(i) == NETS[k].ssid) {
          netIdx = k;
          found = true;
          break;
        }
      }
    }
    WiFi.scanDelete();
    LOGF("Wi-Fi scan: %d networks, %s", n, found ? "a known one is in range" : "no known one, trying the hotspot");
  }
  WiFi.begin(NETS[netIdx].ssid, NETS[netIdx].pass);
  LOGF("Wi-Fi: connecting to '%s'...", NETS[netIdx].ssid);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(250);
    Serial.print(".");
    if (millis() - t0 > 20000) {
      LOGF("\n!! Wi-Fi timeout on '%s' (2.4GHz? hotspot 'Maximize Compatibility' on?). Rebooting.",
           NETS[netIdx].ssid);
      ESP.restart();
    }
  }
  Serial.println();
  LOGF("Wi-Fi OK. IP=%s RSSI=%d dBm", WiFi.localIP().toString().c_str(), WiFi.RSSI());
}

void resolveServer() {
  IPAddress ip;
  static bool mdnsStarted = false;
  if (!mdnsStarted) mdnsStarted = MDNS.begin(("cam" + String(CAM_ID)).c_str());
  if (mdnsStarted) ip = MDNS.queryHost(SERVER_MDNS_NAME, 3000);
  if (ip == IPAddress(0, 0, 0, 0)) {
    LOGF("mDNS lookup of %s.local failed -> fallback IP %s", SERVER_MDNS_NAME, NETS[netIdx].serverIp);
    ip.fromString(NETS[netIdx].serverIp);
  } else {
    LOGF("mDNS: %s.local = %s", SERVER_MDNS_NAME, ip.toString().c_str());
  }
  serverIp = ip;
  serverUrl = "http://" + ip.toString() + ":" + String(SERVER_PORT) + "/api/frame";
  mqtt.setServer(serverIp, MQTT_PORT);   // Mosquitto runs on the same laptop as Flask
  LOGF("Server URL: %s  MQTT: %s:%d", serverUrl.c_str(), ip.toString().c_str(), MQTT_PORT);
}

int postFrame(camera_fb_t *fb, const char *kind) {
  HTTPClient http;
  http.begin(serverUrl);
  http.setTimeout(5000);
  http.addHeader("Content-Type", "image/jpeg");
  http.addHeader("X-Cam-Id", String(CAM_ID));
  http.addHeader("X-Kind", kind);
  http.addHeader("X-Seq", String(++seqNo));
  http.addHeader("X-Captured", String(capturedCount));
  http.addHeader("X-Sent", String(sentCount + 1));
  uint32_t t0 = millis();
  int code = http.POST(fb->buf, fb->len);
  uint32_t dt = millis() - t0;
  if (code == 200) {
    sentCount++;
    postFailStreak = 0;
    lastSendMs = millis();
    LOGF("POST %-8s seq=%lu %u B in %lu ms -> 200  (sent %lu / captured %lu)", kind, seqNo, fb->len, dt,
         sentCount, capturedCount);
  } else {
    postFailStreak++;
    LOGF("!! POST %s failed: %d (%s) after %lu ms", kind, code, http.errorToString(code).c_str(), dt);
  }
  http.end();
  return code;
}

// ================================================================ MQTT
void publishStatus() {
  if (!mqtt.connected()) return;
  JsonDocument d;
  d["online"] = true;
  d["uptime"] = millis() / 1000;
  d["rssi"] = WiFi.RSSI();
  d["ip"] = WiFi.localIP().toString();
  d["captured"] = capturedCount;
  d["sent"] = sentCount;
  d["heap"] = ESP.getFreeHeap();
  d["psram"] = ESP.getFreePsram();
  d["state"] = STATE_NAMES[state];
  d["frac"] = lastFrac;
  d["frac_ref"] = lastFracRef;
  d["threshold"] = changeFrac;
  d["pixel_delta"] = pixelDelta;
  d["settle_ms"] = settleMs;
  d["periodic_ms"] = periodicMs;
  char buf[512];
  size_t n = serializeJson(d, buf, sizeof(buf));
  mqtt.publish(topicStatus.c_str(), (const uint8_t *)buf, n, true);   // retained: dashboard sees last status at once
}

void onMqtt(char *topic, byte *payload, unsigned int len) {
  LOGF("MQTT cmd: %.*s", len, (const char *)payload);
  JsonDocument doc;
  if (deserializeJson(doc, payload, len)) {
    LOGF("!! bad JSON in cmd");
    return;
  }
  // Heavy work (HTTP POST) happens in loop(), not inside this callback.
  if (doc["snap"] | false) snapRequested = true;
  if (doc["recalibrate"] | false) recalRequested = true;
  if (doc["reboot"] | false) rebootRequested = true;
  if (doc["threshold"].is<float>()) {
    changeFrac = doc["threshold"].as<float>();
    prefs.putFloat("cf", changeFrac);
  }
  if (doc["pixel_delta"].is<int>()) {
    pixelDelta = doc["pixel_delta"].as<int>();
    prefs.putInt("pd", pixelDelta);
  }
  if (doc["settle_ms"].is<int>()) {
    settleMs = doc["settle_ms"].as<uint32_t>();
    prefs.putUInt("st", settleMs);
  }
  if (doc["periodic_ms"].is<int>()) {
    periodicMs = doc["periodic_ms"].as<uint32_t>();
    prefs.putUInt("pm", periodicMs);
  }
  if (doc["mask"].is<JsonArray>()) {
    applyMask(doc["mask"].as<JsonArrayConst>());
    String s;
    serializeJson(doc["mask"], s);
    prefs.putString("mask", s);
  }
  publishStatus();   // immediate ack with new settings
}

void mqttEnsure() {
  static uint32_t lastTry = 0;
  if (mqtt.connected() || millis() - lastTry < 5000) return;
  lastTry = millis();
  String id = "cam" + String(CAM_ID);
  // Last Will: broker publishes "offline" for us if we drop off the network
  if (mqtt.connect(id.c_str(), nullptr, nullptr, topicStatus.c_str(), 0, true, "{\"online\":false}")) {
    mqtt.subscribe(topicCmd.c_str());
    LOGF("MQTT connected, subscribed %s", topicCmd.c_str());
    publishStatus();
  } else {
    LOGF("!! MQTT connect failed rc=%d (is Mosquitto running with server/mosquitto.conf?)", mqtt.state());
  }
}

// ================================================================ main
void setup() {
  Serial.begin(115200);
  delay(1500);
  LOGF("=== cam_node CAM_ID=%d boot (M4 change detection) ===  PSRAM=%u bytes", CAM_ID, ESP.getPsramSize());
  if (!initCamera()) {
    delay(5000);
    ESP.restart();
  }
  loadSettings();
  topicCmd = "home/cam/" + String(CAM_ID) + "/cmd";
  topicStatus = "home/cam/" + String(CAM_ID) + "/status";
  mqtt.setBufferSize(1024);
  mqtt.setCallback(onMqtt);
  connectWiFi();
  resolveServer();
}

void loop() {
  static uint32_t lastCapture = 0, lastStatus = 0;

  if (WiFi.status() != WL_CONNECTED) {
    LOGF("Wi-Fi lost, reconnecting");
    connectWiFi();
    resolveServer();   // may be a different network now (home Wi-Fi <-> hotspot): find the laptop again
  }
  if (postFailStreak >= 5) {
    LOGF("5 POST failures in a row, re-resolving server");
    resolveServer();
    postFailStreak = 0;
  }
  mqttEnsure();
  mqtt.loop();
  if (rebootRequested) ESP.restart();
  if (millis() - lastStatus >= STATUS_PERIOD_MS) {
    lastStatus = millis();
    publishStatus();
  }

  if (millis() - lastCapture < CAPTURE_PERIOD_MS) {
    delay(5);
    return;
  }
  lastCapture = millis();

  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    LOGF("!! fb_get failed");
    return;
  }
  capturedCount++;

  if (snapRequested) {          // on-demand photo (Telegram /snap, dashboard)
    snapRequested = false;
    postFrame(fb, "snap");
  }

  uint32_t t0 = micros();
  if (!makeThumb(fb, grayCur)) {
    LOGF("!! thumbnail decode failed");
    esp_camera_fb_return(fb);
    return;
  }
  uint32_t thumbUs = micros() - t0;

  if (recalRequested) {         // new reference: forget previous thumb, give server a fresh baseline frame
    recalRequested = false;
    havePrev = false;
    state = IDLE;
    LOGF("Recalibrate");
    postFrame(fb, "settled");
  }

  if (!havePrev) {               // boot or recalibrate: this scene is the reference
    memcpy(grayPrev, grayCur, SN);
    memcpy(grayRef, grayCur, SN);
    havePrev = true;
    lastPeriodicMs = millis();
    if (!bootFrameSent) {       // first frame after boot = initial baseline for the server
      bootFrameSent = postFrame(fb, "settled") == 200;
    }
    esp_camera_fb_return(fb);
    return;
  }

  float frac = changedFraction(grayCur, grayPrev);     // vs previous frame: moving right now?
  float fracRef = changedFraction(grayCur, grayRef);   // vs last settled scene: changed at all?
  lastFrac = frac;
  lastFracRef = fracRef;
  memcpy(grayPrev, grayCur, SN);
  bool moving = frac > changeFrac;
  uint32_t now = millis();

  switch (state) {
    case IDLE:
      if (moving || fracRef > changeFrac) {
        state = MOTION;
        lastChangeMs = lastDuringMs = now;
        LOGF("IDLE -> MOTION  frac=%.3f ref=%.3f (thumb %lu us)", frac, fracRef, thumbUs);
        if (now - lastSendMs >= MIN_SEND_GAP_MS) postFrame(fb, "start");
      } else if (periodicMs > 0 && now - lastSendMs >= periodicMs && now - lastPeriodicMs >= periodicMs) {
        lastPeriodicMs = now;   // own timer, so a failed POST doesn't retry on every frame
        LOGF("IDLE periodic frame  ref=%.3f", fracRef);
        postFrame(fb, "settled");
        memcpy(grayRef, grayCur, SN);   // scene unchanged: follow slow lighting drift
      }
      break;
    case MOTION:
    case SETTLING:
      if (moving) {
        if (state == SETTLING) LOGF("SETTLING -> MOTION  frac=%.3f", frac);
        state = MOTION;
        lastChangeMs = now;
        if (now - lastDuringMs >= DURING_MIN_MS && now - lastSendMs >= MIN_SEND_GAP_MS) {
          lastDuringMs = now;
          postFrame(fb, "during");
        }
      } else {
        if (state == MOTION) LOGF("MOTION -> SETTLING  frac=%.3f", frac);
        state = SETTLING;
        if (now - lastChangeMs >= settleMs) {
          state = IDLE;
          LOGF("SETTLING -> IDLE (settled)");
          postFrame(fb, "settled");   // always sent: this is the frame the server diffs zones on
          memcpy(grayRef, grayCur, SN);   // the settled scene is the new reference
        }
      }
      break;
  }
  esp_camera_fb_return(fb);
}
