<!-- Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team. -->
# Video plan (hard limit 4:00, aim for 3:45)

## Before you hit record (10 min; README -> "Startup checklist" first)
- [ ] iPhone hotspot on, **Maximize Compatibility** on; Mac joined to it (`./run_all.sh` warns if not).
- [ ] `./run_all.sh` -> all 3 camera cards on Home say **Live**.
- [ ] Desk camera renamed **desk** (Edit panel), each camera **calibrated** on its empty surface (no "camera moved" warning).
- [ ] Core items set (bar): wallet, keys, id card. Top bar says **Home** (press "I'm back" if it says Away).
- [ ] Phone: Focus / Do Not Disturb on, with **Telegram allowed**, so only the alerts pop up.
- [ ] Never on screen: `.env`, the bot token, `config.h` (Wi-Fi password), the live-location map (shows your home).
  Use the **I'm leaving** button in the video, and just *say* that departure normally comes from the phone's location.
- [ ] Recording: Mac screen = Cmd-Shift-5; phone screen = Control Center -> Screen Recording; the partner films the desk.

## Shot list
| Time | Show | Say (key points) |
|---|---|---|
| 0:00-0:20 | Desk with wallet + keys; you grabbing your bag | The problem: you get to class and your wallet is on your desk. "Did I Forget It?" tells you when you leave. |
| 0:20-0:50 | Close-up of the 3 ESP32-S3 cameras, then the block diagram (~10 s) | 3 camera nodes + laptop server. Cameras detect change on-device and only send a JPEG over **HTTP** when the scene changes; status and commands over **MQTT**. Server: YOLO + Claude + rules + SQLite. Out: Telegram + web dashboard. |
| 0:50-1:20 | Mac screen: Home. Put the calculator down, card updates; open **History** | The dashboard is the required web front-end: what's on each surface now, what it reminds you about, everything that came and went. |
| 1:20-2:15 | Wallet + keys on the desk -> **I'm leaving** -> phone: "You left your wallet..." with photo. Wait ~30 s (cut in editing), pick up the keys -> removal alert; wave a hand -> intrusion alert | The core feature. Wallet / keys / ID are core items, watched on every camera. One reminder per item per departure. While away: watched item taken, or motion -> alert. |
| 2:15-2:55 | Phone: type "is my calculator on the desk?" -> + photo; "did I take my wallet?" -> no, it's on desk; `/snap desk` | Ask from anywhere. Claude only parses the question; the answer comes from our log, and a "no" is double-checked with a fresh photo. |
| 2:55-3:35 | The block diagram again, or `python tools/metrics_report.py` in Terminal | Non-trivial processing: on-device state machine (~97% of frames never leave the camera), calibrated background + pixel gate before Claude, hand-over-the-desk frames ignored, a confirmation look 10 s later. Claude median ~1.7 s, alert delivered median ~1.8 s. Laptop battery = virtual sensor. |
| 3:35-4:00 | History page, then both of you | Limitations: cameras and server need the same network (hotspot), low-res camera misses thin objects, LLM cost. Names. |

## Say out loud (graders check these)
≥2 nodes (3 cameras + laptop) · real sensor data (camera) + virtual sensor (battery) · non-trivial processing ·
node-to-node communication (HTTP + MQTT) · web front-end (dashboard, not just Telegram).
