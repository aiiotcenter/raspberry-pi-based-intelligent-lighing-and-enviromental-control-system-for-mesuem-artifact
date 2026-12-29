# Smart Museum · Admin Panel

An admin panel for a smart museum showcase model. An ESP32 reads **real** sensors (temperature, humidity, light, motion) and drives the showcase lamp. Once per second it sends a JSON line to the computer, over **USB** and/or **Wi-Fi**. `panel.py` stores the readings, raises alarms when values leave the safe range, and serves an admin panel in the browser.

```
Sensors ──> ESP32 ──USB / Wi-Fi──> Computer (panel.py) ──> Browser: http://localhost:8000
              ^                          │
              └────── lamp commands ─────┘
```

## Files

| File | Purpose |
|---|---|
| `firmware/museum_panel_esp32/museum_panel_esp32.ino` | Code to upload to the ESP32 |
| `firmware/museum_panel_esp32/secrets.example.h` | Template for your Wi-Fi name and password (copy to `secrets.h`) |
| `panel.py` | Program that runs on the computer: reads the data, stores it, raises alarms |
| `panel.html` | The panel page (must stay in the same folder as `panel.py`) |
| `settings.json` | Created automatically when you save in the panel's **Settings** tab |
| `readings.db` | SQLite database with all readings and the alarm history (created automatically) |

## Wiring

| Part | ESP32 pin | Notes |
|---|---|---|
| LED (with 220 Ω resistor) | G25 | PWM |
| PIR HC-SR501 OUT | G26 | VCC → 5V (V5), GND → ground rail |
| LDR module SIG/AO | G34 | VCC → power rail, GND → ground rail |
| DHT22 DATA | G27 | VCC → power rail, GND → ground rail |

---

## Setup (one time, about 10 minutes)

### 1. Upload the code to the ESP32

1. In `firmware/museum_panel_esp32/`, copy `secrets.example.h` to `secrets.h` and fill in your phone hotspot's name and password. `secrets.h` is in `.gitignore`, so it is never committed.
2. Plug the ESP32 into the computer with a USB cable.
3. In the Arduino IDE, open `firmware/museum_panel_esp32/museum_panel_esp32.ino` with **File → Open**.
4. Select the board **ESP32 Dev Module** (esp32 by Espressif, version 3.x) and the port **/dev/cu.usbserial-…**.
5. Install the **DHT sensor library** (Adafruit) from the Library Manager if you don't have it yet. Wi-Fi is built in.
6. Click **Upload**.
7. Optionally open the Serial Monitor (115200) to check. Every second you should see a line like:
   `{"temperature":21.2,"humidity":49.3,"dht_error":0,"ldr_raw":1789,"light":43,"pir":0,...}`
8. **Important:** then **close the Serial Monitor.** Only one program can open the port at a time. If the Serial Monitor stays open, the panel cannot connect to the ESP32 over USB.

### 2. Start the panel

1. Open **Terminal** (on macOS: ⌘ + Space, type "Terminal").
2. Run (change the path to wherever you put this folder):
   ```
   cd ~/smart-museum-admin-panel
   python3 panel.py
   ```
   If macOS asks to install the developer tools, click **Install** and run the command again when it finishes.
3. Open **http://localhost:8000** in a browser.

You should see a green **"ESP32 connected"** label in the top right. To stop, press `Ctrl + C` in Terminal.

No extra libraries are needed. If `pyserial` is installed it is used, otherwise the panel uses its own serial reader. Python 3.8 or newer.

---

## What the panel shows

**Overview**
- Six tiles: temperature, humidity, estimated lux, visitor (and today's visit count), lamp percentage, today's light dose. A green edge means normal, orange means warning, red means out of range.
- Live charts of the last 5 minutes. The green band is the safe range. On the light chart the purple line is the lamp percentage and shaded areas are moments with a visitor. Hover over a chart to see the values.
- **Lighting control:** in **Automatic** mode the ESP32 decides based on the motion sensor. Moving the slider switches the lamp to **manual** mode and it stays at the chosen percentage. Click **Automatic** to go back.

**Alarms**
- If a value stays out of range for **10 seconds**, an alarm opens. The delay stops small fluctuations from triggering false alarms.
- A red banner appears at the top of the page and a sound plays. On macOS a desktop notification also appears.
- Click **"Browser notifications"** and allow them to get notified even when the tab is in the background.
- When the value returns to normal, the alarm closes automatically as "resolved" but stays in the history.

| Alarm | When |
|---|---|
| Temperature high/low | Outside 18–24 °C (**critical** if more than 2 °C past the limit) |
| Humidity high/low | Outside 40–60% (**critical** if more than 5 points past the limit) |
| Too much light | Estimated light above 200 lux |
| Daily light dose | Today's total above 1000 lux·hours |
| DHT22 not responding | No values from the sensor (a wire may be loose) |
| No data from the ESP32 | No data for 25 seconds (USB unplugged or board off) |

All limits can be changed in the **Settings** tab.

**History:** charts for the last 1 hour, 6 hours, 24 hours, 7 days and 30 days, with minimum, maximum and average values. **Download CSV** exports the data as a file you can open in Excel. While the panel is running a record is saved every 5 seconds, and records are kept for 30 days.

**Alarms:** the full alarm history, how long each alarm lasted and a "read" mark. The red number on the tab is the number of unread alarms.

**Settings:** limits, lamp settings (% when nobody is there, % with a visitor, hold time) and optional email alerts. Lamp settings are sent to the ESP32 as soon as you save.

**Serial console:** the lines coming from the ESP32, same as the Arduino Serial Monitor. Check here first when something goes wrong.

---

## Wireless use (powerbank + phone hotspot)

The ESP32 sends its data over both USB and Wi-Fi. When the model runs on a powerbank, the data reaches the computer through the phone's hotspot. If USB is also plugged in it keeps working; when both are connected, the panel uses Wi-Fi.

```
Sensors ─> ESP32 (powerbank) ─Wi-Fi─> Phone hotspot <─Wi-Fi─ Computer (panel.py)
```

1. Upload the code to the ESP32 **once** over USB, with your hotspot name and password in `secrets.h`. If you change them, upload again.
2. Turn on the hotspot on your phone. **The ESP32 only sees 2.4 GHz networks.** On iPhone, go to Settings → Personal Hotspot and turn on **Maximize Compatibility**. On Android, set the hotspot band to **2.4 GHz**.
3. **Connect the computer to the same hotspot.** The ESP32 and the computer must be on the same network. Mobile data can be on or off: the data only passes through the phone and does not use the internet.
4. Plug the ESP32 into the powerbank and run `python3 panel.py` on the computer. The panel finds the ESP32 by itself, no IP address needed. The top right shows **"Wi-Fi 172.20.10.x"** instead of a port.
5. If the macOS firewall asks whether Python may accept incoming connections, click **Allow**. If you denied it by mistake: System Settings → Network → Firewall → Options, and allow Python.

If it doesn't connect:
- With USB plugged in, check the **Serial console** tab. `"wifi":1` means the ESP32 joined the hotspot. `"wifi":0` means you should check the name, password or the 2.4 GHz setting.
- The computer may have switched to another Wi-Fi network instead of the hotspot.
- Some powerbanks turn off when very little current is drawn. The ESP32 usually draws enough with Wi-Fi on, but if the light goes out, try another powerbank.
- To use USB only: `python3 panel.py --usb-only`

### How the Wi-Fi link works

Both sides use UDP, so neither needs to know the other's IP address (it changes on a phone hotspot):

- The panel broadcasts `PANEL` to port **4211** every 2 seconds.
- The ESP32 sends its JSON line to port **4210**: directly to the panel once it has heard from it, otherwise as a broadcast.
- Commands from the panel go to the ESP32 on port **4211**.

### Commands (USB or Wi-Fi, one per line)

| Command | Effect |
|---|---|
| `AUTO` | Automatic lamp control (motion sensor) |
| `LAMP <0-100>` | Manual lamp brightness in % |
| `SET DIM <0-100>` | Lamp % when nobody is there |
| `SET FULL <0-100>` | Lamp % when a visitor is present |
| `SET HOLD <seconds>` | How long the lamp stays up after motion |
| `SET LIMIT <0-100>` | Dim the lamp if LDR light % goes above this (100 = off) |
| `SET FILTER <ms>` | PIR must stay HIGH this long to count as motion |
| `STATUS` | Send a status line right away |

## About lux

An LDR does not measure real lux. The panel calculates an **estimated lux** from the raw LDR value. If you have a lux meter (a phone app also works), compare the two and change **Settings → Lux calibration factor**. For example, if the panel shows 40 and the meter shows 80, set the factor to 2.

## Viewing from a phone

Type the address printed in Terminal as **"From a phone on the same Wi-Fi: http://192.168.x.x:8000"** into your phone's browser. The phone and the computer must be on the same Wi-Fi. If the macOS firewall asks, click **Allow**.

## Trying it without an ESP32

```
python3 panel.py --demo
```
The panel opens with fake data and shows **DEMO** in the top right. Fake data is saved to a separate file (`readings_demo.db`), so it never mixes with real records.

## Troubleshooting

| You see | What to do |
|---|---|
| "ESP32 not found" | Check the USB cable. `python3 panel.py --list-ports` shows which ports were found. |
| "Could not open port" | The Arduino Serial Monitor is probably open. Close it and the panel reconnects by itself. |
| Connected but values are empty | Old code may be on the ESP32. Upload the code from step 1. The panel and the firmware in this repo belong together. |
| "DHT22 not responding" | Check that the DHT's DATA wire is on G27 and VCC and GND are connected. |
| Light works the wrong way (goes up in the dark) | In the `.ino` file, change `lightPercent` to `return 100 - map(...)` and upload again. |
| "Address already in use" | The panel is already running. Use another port: `python3 panel.py --web 8080` |
| Several ports and it picks the wrong one | `python3 panel.py --port /dev/cu.usbserial-0001` |

## Email alerts (optional)

With Gmail your normal password won't work. Create an **app password** in your Google account (Google Account → Security → 2-Step Verification → App passwords). Then fill in **Settings → Email alerts** and tick **Send email**. The password is only stored in `settings.json` on your own computer, which is in `.gitignore`.

## Running on a Raspberry Pi

The same folder runs on a Raspberry Pi without changes. Plug the ESP32 into the Pi's USB port and run `python3 panel.py`. The panel finds `/dev/ttyUSB0` by itself.
