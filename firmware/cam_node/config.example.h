// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
// Copy this file to config.h (it's gitignored) and fill it in. Each board gets its own config.h, so change
// CAM_ID before flashing each one.
#pragma once

#define CAM_ID 2                       // 1 is the pan-tilt cam, 2 and 3 are fixed

// Phone hotspot. It has to be 2.4 GHz, so on an iPhone turn on "Maximize Compatibility".
// The camera always falls back to this network.
#define WIFI_SSID "YOUR_HOTSPOT_NAME"
#define WIFI_PASS "YOUR_HOTSPOT_PASSWORD"

// Optional home Wi-Fi. If it's in range the camera joins it first and only uses the hotspot when it isn't,
// so at home the laptop has to be on the home Wi-Fi too. The router needs a 2.4 GHz band (using the same name
// for 2.4 and 5 GHz is fine) and a normal password. Networks with a login page or school account like USC Wi-Fi won't work.
// #define WIFI2_SSID "YOUR_HOME_WIFI"
// #define WIFI2_PASS "YOUR_HOME_WIFI_PASSWORD"
// #define WIFI2_SERVER_IP "192.168.1.135"   // used if mDNS fails on this network. On the Mac run ipconfig getifaddr en0

// The camera looks up the laptop by mDNS name first and falls back to a fixed IP.
// To get the name run scutil --get LocalHostName on the Mac (leave off the ".local").
#define SERVER_MDNS_NAME "pete-mbp"
// To get the IP run ipconfig getifaddr en0 on the Mac. On an iPhone hotspot it's usually 172.20.10.x
#define SERVER_IP_FALLBACK "172.20.10.2"
#define SERVER_PORT 8000                // we don't use 5000 because macOS AirPlay already takes it

#define MQTT_PORT 1883                  // Mosquitto runs on the same laptop as the server

// Change detection settings. The defaults are in cam_node.ino, so uncomment a line here to override one.
// They can also be changed live over MQTT, for example {"threshold":0.05} on home/cam/{id}/cmd
// #define PIXEL_DELTA 25               // how much a pixel (0-255) has to change to count
// #define CHANGE_FRAC 0.07f            // fraction of changed pixels that counts as motion
// #define SETTLE_MS 2000               // how long it has to be quiet before sending a "settled" frame
// #define PERIODIC_MS 5000             // when idle, send a frame this often anyway (0 turns it off)

#define PATROL 0                        // patrol mode, only for cam 1. The current sketch doesn't read this yet.
