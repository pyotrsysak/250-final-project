// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
// Copy this file to config.h (gitignored) and fill in. One config.h per board: change CAM_ID before flashing each.
#pragma once

#define CAM_ID 2                       // 1 = pan-tilt patrol cam, 2 and 3 = fixed

// Phone hotspot, 2.4 GHz (iPhone: turn ON "Maximize Compatibility")
#define WIFI_SSID "YOUR_HOTSPOT_NAME"
#define WIFI_PASS "YOUR_HOTSPOT_PASSWORD"

// Server discovery: try mDNS first, fall back to fixed IP.
// On the Mac:  scutil --get LocalHostName   -> e.g. "pete-mbp"  (no ".local")
#define SERVER_MDNS_NAME "pete-mbp"
// On the Mac:  ipconfig getifaddr en0      -> iPhone hotspot is usually 172.20.10.x
#define SERVER_IP_FALLBACK "172.20.10.2"
#define SERVER_PORT 8000                // NOT 5000 (macOS AirPlay uses it)

// M1: periodic upload interval
#define POST_INTERVAL_MS 2000

#define PATROL 0                        // 1 only on cam 1 (M7)
