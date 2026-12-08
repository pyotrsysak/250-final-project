// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
// Camera pin map for the FORIOT ESP32-S3-CAM (N16R8, OV3660).
// This is the CAMERA_MODEL_ESP32S3_EYE map from the Arduino CameraWebServer example, which the Freenove
// ESP32-S3-WROOM CAM also uses. If esp_camera_init() fails, get the real pinout from the product listing
// instead of guessing. GPIO 14 and 21 aren't used here, so they're free for the servos on cam 1.
// Check the board silkscreen before wiring.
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
