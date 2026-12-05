// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
// Pin map for FORIOT ESP32-S3-CAM (N16R8, OV3660).
// Using CAMERA_MODEL_ESP32S3_EYE map (same as Freenove ESP32-S3-WROOM CAM) from the Arduino
// CameraWebServer example. If esp_camera_init() fails, STOP and get the real pinout from the listing.
// Free for servos (cam 1): GPIO 14 and 21 — not used below. Verify against board silkscreen.
#pragma once

#define PWDN_GPIO_NUM  -1
#define RESET_GPIO_NUM -1
#define XCLK_GPIO_NUM  15
#define SIOD_GPIO_NUM  4
#define SIOC_GPIO_NUM  5

#define Y9_GPIO_NUM    16
#define Y8_GPIO_NUM    17
#define Y7_GPIO_NUM    18
#define Y6_GPIO_NUM    12
#define Y5_GPIO_NUM    10
#define Y4_GPIO_NUM    8
#define Y3_GPIO_NUM    9
#define Y2_GPIO_NUM    11
#define VSYNC_GPIO_NUM 6
#define HREF_GPIO_NUM  7
#define PCLK_GPIO_NUM  13
