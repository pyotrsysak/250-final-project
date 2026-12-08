// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
//
// cam_node is the firmware for one camera in our "Did I Forget It?" project (ESP32-S3-CAM with an OV3660).
//
// The camera grabs a VGA JPEG about 6 or 7 times a second and shrinks each one to an 80x60 grayscale
// thumbnail. We count how many thumbnail pixels changed compared to the previous frame (is something moving
// right now?) and compared to the last settled frame (is the scene different from before?). We added the
// second check because a slow hand never counted as motion between two frames, so slowly removed items got missed.
//
// When something changes we send one "start" frame, then "during" frames at most twice a second while it keeps
// moving, then one "settled" frame after it has been quiet for about 2 s. That settled frame becomes the new
// reference. If nothing happens we still send a frame every 5 s by default so the server always has a recent picture.
// The camera only sends these frames, and the captured vs sent counters show how much bandwidth we save.
//
// Frames go to the laptop over HTTP as a raw JPEG POST to /api/frame, with the camera ID, frame kind and
// counters in X- headers. MQTT is used for a status message every 10 s and for commands from the server
// (snap, recalibrate, thresholds, ignore mask, reboot). Settings changed over MQTT are saved in flash, so they
// stay after a reboot. The camera joins home Wi-Fi or the phone hotspot and finds the laptop by its mDNS name.
//
// Arduino board settings: "ESP32S3 Dev Module", PSRAM: "OPI PSRAM", Flash Size: 16MB,
// USB CDC On Boot: Enabled, Partition: "16M Flash (3MB APP/9.9MB FATFS)".
// Libraries: PubSubClient and ArduinoJson 7, on ESP32 Arduino core 3.3.x.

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

// Defaults. Any of these can be overridden in config.h.
#ifndef MQTT_PORT
#define MQTT_PORT 1883
#endif
#ifndef PIXEL_DELTA
#define PIXEL_DELTA 25            // how much a pixel (0-255) has to change to count as changed
#endif
#ifndef CHANGE_FRAC
#define CHANGE_FRAC 0.07f         // fraction of changed pixels that counts as motion
#endif
#ifndef SETTLE_MS
#define SETTLE_MS 2000            // how long it has to stay quiet before we call it settled
#endif
#ifndef DURING_MIN_MS
#define DURING_MIN_MS 500         // at most 2 "during" frames per second
#endif
#ifndef PERIODIC_MS
#define PERIODIC_MS 5000          // when idle, send a "settled" frame this often anyway (0 turns it off)
#endif
#ifndef MIN_SEND_GAP_MS
#define MIN_SEND_GAP_MS 500       // overall rate limit for start and during frames
#endif
#ifndef CAPTURE_PERIOD_MS
#define CAPTURE_PERIOD_MS 150     // about 6-7 captures and compares per second
#endif
#ifndef STATUS_PERIOD_MS
#define STATUS_PERIOD_MS 10000
#endif

#define LOGF(fmt, ...) Serial.printf("[%8lu] " fmt "\n", millis(), ##__VA_ARGS__)

// Thumbnail buffers for change detection. VGA (640x480) decoded at 1/8 scale is 80x60.
static const int SW = 80, SH = 60, SN = SW * SH;
static uint8_t rgbBuf[SN * 2];
static uint8_t grayRaw[SN], grayCur[SN], grayPrev[SN];
static uint8_t grayRef[SN];        // scene at the last settled frame, used to catch slow changes
static uint8_t maskBits[SN];       // 1 means ignore this pixel
static bool havePrev = false;
static int byteOrder = -1;         // RGB565 byte order. -1 = not known yet, 0 = high byte first, 1 = low byte first

// Settings that can be changed over MQTT. They get saved in flash (NVS).
Preferences prefs;
int pixelDelta = PIXEL_DELTA;
float changeFrac = CHANGE_FRAC;
uint32_t settleMs = SETTLE_MS;
uint32_t periodicMs = PERIODIC_MS;

// State machine. IDLE goes to MOTION on a change, MOTION goes to SETTLING once things stop moving,
// and SETTLING goes back to IDLE after settleMs of quiet.
enum State { IDLE, MOTION, SETTLING };
const char *STATE_NAMES[] = {"IDLE", "MOTION", "SETTLING"};
State state = IDLE;
uint32_t lastChangeMs = 0, lastDuringMs = 0, lastSendMs = 0, lastPeriodicMs = 0;
float lastFrac = 0, lastFracRef = 0;

// Counters and network stuff
IPAddress serverIp;
String serverUrl;
uint32_t seqNo = 0, capturedCount = 0, sentCount = 0;
uint8_t postFailStreak = 0;
WiFiClient netClient;
PubSubClient mqtt(netClient);
String topicCmd, topicStatus;
volatile bool snapRequested = false, recalRequested = false, rebootRequested = false;
bool bootFrameSent = false;

// ---- Camera ----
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
  c.frame_size = FRAMESIZE_VGA;          // has to stay VGA because the thumbnail code assumes 640x480 / 8 = 80x60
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
  if (s->id.PID == OV3660_PID) {   // the OV3660 picture comes out flipped and oversaturated
    s->set_vflip(s, 1);
    s->set_brightness(s, 1);
    s->set_saturation(s, -2);
  }
  for (int i = 0; i < 5; i++) {    // throw away a few frames so auto exposure can settle
    camera_fb_t *fb = esp_camera_fb_get();
    if (fb) esp_camera_fb_return(fb);
    delay(100);
  }
  return true;
}

// ---- Change detection ----
static inline uint8_t lum565(uint16_t c) {
  int r = (c >> 11) & 0x1f, g = (c >> 5) & 0x3f, b = c & 0x1f;
  return (uint8_t)((r * 8 * 77 + g * 4 * 150 + b * 8 * 29) >> 8);   // standard luma weights (ITU-R 601), gives 0-255
}
static inline uint16_t px565(int i, int order) {
  return order == 0 ? (uint16_t)((rgbBuf[2 * i] << 8) | rgbBuf[2 * i + 1])
                    : (uint16_t)((rgbBuf[2 * i + 1] << 8) | rgbBuf[2 * i]);
}

// The JPEG decoder can scale down by 8 for free, so we decode straight to 80x60 RGB565,
// convert to gray and do a 3x3 box blur to cut down on noise.
bool makeThumb(camera_fb_t *fb, uint8_t *out) {
  if (!jpg2rgb565_bounded(fb->buf, fb->len, rgbBuf, sizeof(rgbBuf), JPG_SCALE_8X)) return false;

  if (byteOrder < 0) {
    // Figure out the RGB565 byte order once. The wrong order scrambles the green bits and the image
    // looks really noisy, so we pick the order that gives the smoother image.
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

// Returns the fraction of unmasked pixels that differ by more than pixelDelta between a and b.
float changedFraction(const uint8_t *a, const uint8_t *b) {
  int changed = 0, total = 0;
  for (int i = 0; i < SN; i++) {
    if (maskBits[i]) continue;
    total++;
    if (abs((int)a[i] - (int)b[i]) > pixelDelta) changed++;
  }
  return total ? (float)changed / total : 0.0f;
}

// The mask is a list of boxes like [[x,y,w,h], ...] with coordinates from 0 to 1.
// Pixels inside a box are ignored. An empty list clears the mask.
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

// ---- Network ----
// Known Wi-Fi networks in the order we try them. If WIFI2 (home Wi-Fi) is set in config.h and in range we
// use it, otherwise the phone hotspot. We go by this order instead of signal strength because the camera has
// to be on the same network as the laptop, and at home that's the home Wi-Fi.
#if defined(WIFI2_SSID) && !defined(WIFI2_SERVER_IP)
#define WIFI2_SERVER_IP SERVER_IP_FALLBACK
#endif
struct KnownNet {
  const char *ssid, *pass, *serverIp;   // serverIp is used if mDNS can't find the laptop on that network
};
const KnownNet NETS[] = {
#ifdef WIFI2_SSID
  {WIFI2_SSID, WIFI2_PASS, WIFI2_SERVER_IP},
#endif
  {WIFI_SSID, WIFI_PASS, SERVER_IP_FALLBACK},
};
const int N_NETS = sizeof(NETS) / sizeof(NETS[0]);
int netIdx = N_NETS - 1;   // index of the network we're on

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(("cam" + String(CAM_ID)).c_str());
  WiFi.setSleep(false);
  netIdx = N_NETS - 1;   // the hotspot is last in the list, use it if nothing else is found
  if (N_NETS > 1) {      // scan once (about 2 s) and pick the first known network in range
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

// Look up the laptop by mDNS name, or use the fallback IP for this network.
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
  http.addHeader("X-Sent", String(sentCount + 1));   // +1 so the count includes this frame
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

// ---- MQTT ----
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
  mqtt.publish(topicStatus.c_str(), (const uint8_t *)buf, n, true);   // retained so the dashboard gets the last status right away
}

void onMqtt(char *topic, byte *payload, unsigned int len) {
  LOGF("MQTT cmd: %.*s", len, (const char *)payload);
  JsonDocument doc;
  if (deserializeJson(doc, payload, len)) {
    LOGF("!! bad JSON in cmd");
    return;
  }
  // Only set flags here. The actual HTTP POST happens later in loop().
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
  publishStatus();   // send status right away so the server sees the new settings
}

void mqttEnsure() {
  static uint32_t lastTry = 0;
  if (mqtt.connected() || millis() - lastTry < 5000) return;
  lastTry = millis();
  String id = "cam" + String(CAM_ID);
  // Last will message, so the broker marks us offline if we drop off the network
  if (mqtt.connect(id.c_str(), nullptr, nullptr, topicStatus.c_str(), 0, true, "{\"online\":false}")) {
    mqtt.subscribe(topicCmd.c_str());
    LOGF("MQTT connected, subscribed %s", topicCmd.c_str());
    publishStatus();
  } else {
    LOGF("!! MQTT connect failed rc=%d (is Mosquitto running with server/mosquitto.conf?)", mqtt.state());
  }
}

// ---- Main ----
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
    resolveServer();   // we might be on the other network now, so look up the laptop again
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

  if (snapRequested) {          // photo asked for by Telegram /snap or the dashboard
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

  if (recalRequested) {         // reset our reference and send the server a fresh baseline frame
    recalRequested = false;
    havePrev = false;
    state = IDLE;
    LOGF("Recalibrate");
    postFrame(fb, "settled");
  }

  if (!havePrev) {               // after boot or recalibrate, the current scene becomes the reference
    memcpy(grayPrev, grayCur, SN);
    memcpy(grayRef, grayCur, SN);
    havePrev = true;
    lastPeriodicMs = millis();
    if (!bootFrameSent) {       // the first frame after boot is the server's starting baseline
      bootFrameSent = postFrame(fb, "settled") == 200;
    }
    esp_camera_fb_return(fb);
    return;
  }

  float frac = changedFraction(grayCur, grayPrev);     // compared to the previous frame, is something moving?
  float fracRef = changedFraction(grayCur, grayRef);   // compared to the last settled frame, did anything change?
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
        lastPeriodicMs = now;   // separate timer so a failed POST doesn't retry on every frame
        LOGF("IDLE periodic frame  ref=%.3f", fracRef);
        postFrame(fb, "settled");
        memcpy(grayRef, grayCur, SN);   // nothing changed, so update the reference to follow slow lighting changes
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
          postFrame(fb, "settled");   // always sent because the server compares its zones on settled frames
          memcpy(grayRef, grayCur, SN);   // the settled scene is the new reference
        }
      }
      break;
  }
  esp_camera_fb_return(fb);
}
