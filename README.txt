Did I Forget It? (EE 250 Final Project)

Team: Ryan Khalili and Pyotr Sysak

Three ESP32-S3 cameras watch the spots where you usually leave your stuff. If you leave home and forgot
something like your keys or wallet, a Telegram bot sends you a photo of where you left it. A laptop runs the
server, and there's a web dashboard to see the cameras and the history.


What you need:
- 3 ESP32-S3-CAM boards
- A Mac to run the server
- A 2.4 GHz Wi-Fi network (home Wi-Fi, or an iPhone hotspot with Maximize Compatibility on)
- A Telegram bot token (from @BotFather) and an Anthropic API key


Setting up the cameras:
1. Install the Arduino IDE, the ESP32 boards package (esp32 by Espressif, 3.3.x), and the PubSubClient and
   ArduinoJson libraries.
2. Board settings: ESP32S3 Dev Module, OPI PSRAM, 16MB flash, USB CDC On Boot enabled, partition scheme
   16M Flash (3MB APP/9.9MB FATFS).
3. Copy firmware/cam_node/config.example.h to config.h and fill in the camera ID, your Wi-Fi name
   and password, and your Mac's hostname (run scutil --get LocalHostName).
4. Upload firmware/cam_node/cam_node.ino to each board.


Setting up the server:

    python3 -m venv venv
    source venv/bin/activate
    pip install -r requirements.txt
    brew install mosquitto
    cp .env.example .env

Then put your Telegram bot token, your Telegram user ID, and your Anthropic API key in .env. To find your
user ID, message the bot once and it shows up in the server log.


Running it:

    ./run_all.sh

This starts the MQTT broker and the server. Plug in the cameras and open http://localhost:8000. On the
dashboard, calibrate each camera while its surface is empty. In Telegram, send /sethome from home and share
your live location, or use /away and /home to test it. If you don't have the cameras,
python tools/fake_cam.py --cam 3 uses your laptop webcam as a camera instead.


Libraries:
- Python: flask, requests, python-dotenv, paho-mqtt, numpy, opencv-python, pillow, ultralytics (YOLOv8n),
  python-telegram-bot, psutil, anthropic, openai, python-kasa
- Arduino: ESP32 Arduino core (esp_camera, WiFi, ESPmDNS, HTTPClient), PubSubClient, ArduinoJson
- Other: Mosquitto, SQLite, Telegram Bot API, Anthropic API


AI use: We used Claude to help write parts of the code and docs. Every source file has a comment saying so,
and we reviewed and tested everything ourselves.
