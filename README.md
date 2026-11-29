# Volleyball VAR System

A low-cost Video Assistant Referee for volleyball. ESP32 camera boards stream live
video over WiFi to a laptop app that records the last 60 seconds and gives instant
slow-motion replay, frame-by-frame stepping, zoom, IN / OUT / TOUCH / NET decisions
and automatic IN/OUT line-calling.

## What's in this folder

| Path | Contents |
|---|---|
| `software/vbcam/vbcam.ino` | Camera firmware (Arduino sketch) for the Freenove ESP32-WROVER CAM |
| `software/var_app.py` | Laptop replay and line-calling app (web dashboard) |
| `software/requirements.txt` | Python packages the app needs |
| `docs/Volleyball_VAR_Full_Report.docx` | Full technical report (5 parts, one per team member) |
| `docs/VAR_Progress_Update.docx` | Current progress, task allocation and next steps |
| `docs/VAR_Weekly_Update.docx` | Weekly presentation notes |

## Team

| Member | Area |
|---|---|
| Zenith Uprety | Hardware and camera setup |
| Name 1 | Networking and system setup |
| Name 2 | Replay software and dashboard |
| Name 3 | Automatic line-calling |
| Name 4 | Research, testing and documentation |

## Try the app without a camera

You only need Python 3.

```
cd software
python3 -m pip install -r requirements.txt
python3 var_app.py --demo 2 --port 8000
```

Open http://localhost:8000 in a browser. Two simulated cameras with a bouncing ball appear.
(On a Mac, port 5000 is used by AirPlay, so use `--port 8000` as shown.)

## Set up a real camera

1. Install the **Arduino IDE**.
2. In Settings, add this to *Additional boards manager URLs*:
   `https://espressif.github.io/arduino-esp32/package_esp32_index.json`
3. In Boards Manager, install **esp32 by Espressif Systems**.
4. Open `software/vbcam/vbcam.ino` and enter **your own** WiFi name and password
   (lines 26 to 27; 2.4 GHz WiFi only). Set `CAM_ID` (1 to 6, different on every camera).
5. Tools menu: Board **ESP32 Wrover Module**, Partition Scheme **Huge APP**,
   Upload Speed **115200**, and the board's USB port.
6. Click **Upload**. Open the Serial Monitor at **115200** baud and press **RST**:
   it prints the camera's stream address.

Blue LED: slow blink = joining WiFi, solid = ready, fast flicker = camera not detected.

## Run with a real camera

```
cd software
python3 var_app.py --cam http://vbcam1.local:81/stream --port 8000
```

More cameras: add one `--cam` per camera (`vbcam2.local`, `vbcam3.local`, ...).

## Dashboard keys

| Key | Action |
|---|---|
| R | Replay the last 12 seconds |
| Space | Play / pause |
| Left / Right | Step one frame |
| 1 2 3 4 | Speed 0.1x / 0.25x / 0.5x / 1x |
| Double-click | 3x zoom |
| S | Save clip |
| Esc | Back to live |

Automatic line-calling: click **Set court** and the 4 outer tape corners, then **Pick ball**
and click the ball.

## Rules for the shared copy

- Never commit your own WiFi password. Keep `YOUR_WIFI_NAME` / `YOUR_WIFI_PASSWORD`
  in the shared file and only change your local copy.
- `clips/` and `calibration.json` are created when you run the app and are not shared.

## Known limitation

The camera supplied with the first board is a clone without built-in JPEG, limiting it
to about 5 fps. A genuine OV2640 module (24-pin, about 68 degree lens) should give about 20 fps.
