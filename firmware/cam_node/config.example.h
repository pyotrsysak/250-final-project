// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
// Copy this file to config.h (gitignored) and fill in. One config.h per board: change CAM_ID before flashing each.
#pragma once

#define CAM_ID 2                       // 1 = pan-tilt patrol cam, 2 and 3 = fixed

// Phone hotspot, 2.4 GHz (iPhone: turn ON "Maximize Compatibility"). Always the fallback network.
#define WIFI_SSID "YOUR_HOTSPOT_NAME"
#define WIFI_PASS "YOUR_HOTSPOT_PASSWORD"

// Optional: home Wi-Fi. When it's in range the camera joins it FIRST (hotspot only if it's not there), so at
// home the laptop must be on the home Wi-Fi too. Needs a 2.4 GHz band (most routers: same name for 2.4 and
// 5 GHz is fine) and a plain password: no login page, no school/work account (USC Wi-Fi won't work).
// #define WIFI2_SSID "YOUR_HOME_WIFI"
// #define WIFI2_PASS "YOUR_HOME_WIFI_PASSWORD"
// #define WIFI2_SERVER_IP "192.168.1.135"   // optional fallback if mDNS fails there (Mac on home Wi-Fi: ipconfig getifaddr en0)

// Server discovery: try mDNS first, fall back to fixed IP.
// On the Mac:  scutil --get LocalHostName   -> e.g. "pete-mbp"  (no ".local")
#define SERVER_MDNS_NAME "pete-mbp"
// On the Mac:  ipconfig getifaddr en0      -> iPhone hotspot is usually 172.20.10.x
#define SERVER_IP_FALLBACK "172.20.10.2"
#define SERVER_PORT 8000                // NOT 5000 (macOS AirPlay uses it)

#define MQTT_PORT 1883                  // Mosquitto on the same laptop as the server

// Change detection (defaults live in cam_node.ino; uncomment to override at compile time).
// These can also be changed live over MQTT: home/cam/{id}/cmd {"threshold":0.05}
// #define PIXEL_DELTA 25               // per-pixel |diff| 0-255 counted as changed
// #define CHANGE_FRAC 0.07f            // fraction of changed pixels = motion
// #define SETTLE_MS 2000               // quiet this long -> "settled" frame
// #define PERIODIC_MS 5000             // idle: send a frame this often anyway (0 = off)

#define PATROL 0                        // 1 only on cam 1 (M7)
