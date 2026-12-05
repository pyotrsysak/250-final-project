// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
//
// cam_node — "Did I Forget It?" camera node (ESP32-S3-CAM, OV3660)
// M1: camera init + Wi-Fi + mDNS server lookup + POST a JPEG every POST_INTERVAL_MS.
// Protocol (CLAUDE.md §5): POST http://<server>:<port>/api/frame, raw JPEG body,
//   headers X-Cam-Id, X-Kind, X-Seq, X-Captured, X-Sent (X-Preset only for patrol).
//
// Arduino board settings: "ESP32S3 Dev Module", PSRAM: "OPI PSRAM", Flash Size: 16MB,
//   USB CDC On Boot: Enabled, Partition: "16M Flash (3MB APP/9.9MB FATFS)" or any with >=3MB app.

#include "esp_camera.h"
#include <WiFi.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include "config.h"
#include "camera_pins.h"

String serverUrl;           // http://a.b.c.d:port/api/frame
uint32_t seqNo = 0;         // X-Seq
uint32_t capturedCount = 0; // X-Captured: frames grabbed from sensor
uint32_t sentCount = 0;     // X-Sent: frames successfully POSTed
uint8_t postFailStreak = 0;

#define LOGF(fmt, ...) Serial.printf("[%8lu] " fmt "\n", millis(), ##__VA_ARGS__)

// ---------------------------------------------------------------- camera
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
  c.frame_size = FRAMESIZE_VGA;          // 640x480: enough for YOLO + zone crops, small enough to POST fast
  c.jpeg_quality = 12;                   // 0-63, lower = better
  c.fb_count = 2;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.grab_mode = CAMERA_GRAB_LATEST;      // always get the freshest frame, not a stale buffered one

  if (!psramFound()) {
    LOGF("!! PSRAM not found. Tools > PSRAM must be 'OPI PSRAM'. Falling back to DRAM, 1 buffer.");
    c.fb_location = CAMERA_FB_IN_DRAM;
    c.fb_count = 1;
    c.frame_size = FRAMESIZE_QVGA;
  }

  esp_err_t err = esp_camera_init(&c);
  if (err != ESP_OK) {
    LOGF("!! Camera init failed: 0x%x  (wrong pin map? -> get the pinout from the product listing)", err);
    return false;
  }
  sensor_t *s = esp_camera_sensor_get();
  LOGF("Camera OK. Sensor PID=0x%x", s->id.PID);
  if (s->id.PID == OV3660_PID) {   // OV3660 ships flipped + oversaturated (same fix as CameraWebServer)
    s->set_vflip(s, 1);
    s->set_brightness(s, 1);
    s->set_saturation(s, -2);
  }
  // Discard a few frames so auto-exposure / white balance settle
  for (int i = 0; i < 5; i++) {
    camera_fb_t *fb = esp_camera_fb_get();
    if (fb) esp_camera_fb_return(fb);
    delay(100);
  }
  return true;
}

// ---------------------------------------------------------------- network
void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(("cam" + String(CAM_ID)).c_str());
  WiFi.setSleep(false);   // modem sleep adds 100s of ms latency to uploads
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  LOGF("Wi-Fi: connecting to '%s'...", WIFI_SSID);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(250);
    Serial.print(".");
    if (millis() - t0 > 20000) {
      LOGF("\n!! Wi-Fi timeout (2.4GHz? 'Maximize Compatibility' on?). Rebooting.");
      ESP.restart();
    }
  }
  Serial.println();
  LOGF("Wi-Fi OK. IP=%s RSSI=%d dBm", WiFi.localIP().toString().c_str(), WiFi.RSSI());
}

void resolveServer() {
  IPAddress ip;
  if (MDNS.begin(("cam" + String(CAM_ID)).c_str())) {
    ip = MDNS.queryHost(SERVER_MDNS_NAME, 3000);
  }
  if (ip == IPAddress(0, 0, 0, 0)) {
    LOGF("mDNS lookup of %s.local failed -> fallback IP %s", SERVER_MDNS_NAME, SERVER_IP_FALLBACK);
    ip.fromString(SERVER_IP_FALLBACK);
  } else {
    LOGF("mDNS: %s.local = %s", SERVER_MDNS_NAME, ip.toString().c_str());
  }
  serverUrl = "http://" + ip.toString() + ":" + String(SERVER_PORT) + "/api/frame";
  LOGF("Server URL: %s", serverUrl.c_str());
}

// Returns HTTP status code (or negative HTTPClient error)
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
    LOGF("POST %-8s seq=%lu %u B in %lu ms -> 200", kind, seqNo, fb->len, dt);
  } else {
    postFailStreak++;
    LOGF("!! POST %s failed: %d (%s) after %lu ms", kind, code, http.errorToString(code).c_str(), dt);
  }
  http.end();
  return code;
}

// ---------------------------------------------------------------- main
void setup() {
  Serial.begin(115200);
  delay(1500);  // give USB CDC time to enumerate so we see the boot logs
  LOGF("=== cam_node CAM_ID=%d boot ===  PSRAM=%u bytes", CAM_ID, ESP.getPsramSize());
  if (!initCamera()) {
    delay(5000);
    ESP.restart();
  }
  connectWiFi();
  resolveServer();
}

void loop() {
  static uint32_t lastPost = 0;

  if (WiFi.status() != WL_CONNECTED) {
    LOGF("Wi-Fi lost, reconnecting");
    connectWiFi();
  }
  if (postFailStreak >= 5) {   // server moved / laptop changed IP -> look it up again
    LOGF("5 POST failures in a row, re-resolving server");
    resolveServer();
    postFailStreak = 0;
  }

  if (millis() - lastPost >= POST_INTERVAL_MS) {
    lastPost = millis();
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      LOGF("!! fb_get failed");
      return;
    }
    capturedCount++;
    postFrame(fb, "snap");
    esp_camera_fb_return(fb);
  }
  delay(10);
}
